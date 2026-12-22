"""Run from the checkout with python -S -m tests.durable.durable_payment.

The pending payment is its own work record. A separate outbox is useful if
multiple messages must survive later updates to the same payment. The provider
in this demo guarantees deduplication and a stable response for the same key.
Do not replay an uncertain call without that guarantee. Reconcile it first.
Keep normal worker scans separate from recovery of interrupted operations.
Read the bound key before I/O. The application owns the request and receipt.
The conditional UPDATE freezes the amount on request and receipt on charge.
Reload after failures. Only the FSM record is restored automatically.
"""

from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from enum import Enum
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import TypeGuard

from django_fsm import State, StateData

logger = logging.getLogger(__name__)

Provider = Callable[[str, int], str | None]


class ProviderError(Exception):
    """Isolate adapter errors from storage and concurrency failures."""


class Conflict(Exception):
    """Discard the stale instance and reload before deciding what to do."""


class PaymentStatus(str, Enum):
    NEW = "new"
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    NOTIFIED = "notified"
    ARCHIVED = "archived"


def usable_receipt(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


class Payment:
    state = State(PaymentStatus, default=PaymentStatus.NEW, durable=True)

    def __init__(
        self,
        db: sqlite3.Connection,
        pk: int,
        record: str,
        amount: int | None,
        receipt: str | None,
    ) -> None:
        self.db, self.pk = db, pk
        data = json.loads(record)
        data["value"] = PaymentStatus(data["value"])
        self.record = StateData(**data)
        self.amount, self.receipt = amount, receipt

    @state.getter()
    def read(self) -> StateData:
        return self.record

    @state.setter()
    def save(self, previous: StateData, current: StateData, transition: str) -> None:
        # Only completion publishes business fields. The live self.state
        # may already be the target while current.value is still pending.
        complete = current.key is None
        # The body, retry and reconcile all complete here. Validate what this
        # write publishes, so no path commits an invalid amount or receipt.
        if (
            complete
            and transition == "request"
            and not (type(self.amount) is int and self.amount > 0)
        ):
            raise ValueError("Expected a positive amount in cents")
        if (
            complete
            and transition == "charge"
            and current.value == PaymentStatus.PAID
            and not usable_receipt(self.receipt)
        ):
            raise ValueError("A paid charge requires a receipt")
        with self.db:
            updated = self.db.execute(
                """UPDATE payments SET record=?, version=?, state=?, active_key=?,
                       amount=CASE WHEN ? THEN ? ELSE amount END,
                       receipt=CASE WHEN ? THEN ? ELSE receipt END
                   WHERE id=? AND version=? AND state=? AND active_key IS ?
                     AND (state='new' OR amount IS ?)
                     AND (receipt IS ? OR (state='pending' AND receipt IS NULL))""",
                (
                    json.dumps(asdict(current)),
                    current.version,
                    current.value,
                    current.key,
                    complete and transition == "request",
                    self.amount,
                    complete
                    and transition == "charge"
                    and current.value == PaymentStatus.PAID,
                    self.receipt,
                    self.pk,
                    previous.version,
                    previous.value,
                    previous.key,
                    self.amount,
                    # A pending row has no receipt yet. Past it, the stored
                    # receipt is frozen, even when it is missing.
                    self.receipt,
                ),
            )
            if updated.rowcount != 1:
                raise Conflict
        self.record = current

    @state.transition(source=PaymentStatus.NEW, target=PaymentStatus.PENDING)
    def request(self, amount: int) -> None:
        self.amount = amount

    @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
    def charge(self, provider: Provider) -> str:
        if self.amount is None:
            raise ValueError("A pending payment requires an amount")
        receipt = provider(self.charge.key, self.amount)
        if not usable_receipt(receipt):
            # Report an adapter error to the worker. The setter would refuse
            # the completion anyway. Reconcile once a receipt is verified.
            raise ProviderError("The provider returned no receipt")
        self.receipt = receipt
        return receipt

    @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.FAILED)
    def fail(self) -> None:
        """Record a definitive decline without contacting the provider."""


def worker(database: str | Path, provider: Provider) -> None:
    """Process only unclaimed rows. A separate recovery decision owns existing keys."""

    def send(key: str, amount: int) -> str | None:
        try:
            return provider(key, amount)
        except Exception as exc:
            raise ProviderError from exc

    db = sqlite3.connect(database)
    try:
        rows = db.execute("""SELECT id, record, amount, receipt FROM payments
               WHERE state='pending' AND active_key IS NULL""").fetchall()
        for row in rows:
            payment = Payment(db, *row)
            try:
                payment.charge(send)
            except ProviderError:
                logger.exception("Provider error for payment %s", payment.pk)
            except Conflict:
                # Another writer won. Never retry blindly inside this attempt.
                continue
    finally:
        db.close()


def fake_provider(database: str | Path, crash: bool) -> Provider:
    def charge(idempotency_key: str, amount: int) -> str:
        db = sqlite3.connect(database)
        try:
            with db:
                db.execute("INSERT INTO calls VALUES (?,?)", (idempotency_key, amount))
                db.execute(
                    "INSERT OR IGNORE INTO charges VALUES (?,?,?)",
                    (idempotency_key, amount, "receipt-" + idempotency_key),
                )
                saved, receipt = db.execute(
                    "SELECT amount,receipt FROM charges WHERE key=?", (idempotency_key,)
                ).fetchone()
                if saved != amount:
                    raise ValueError("Changed amount")
        finally:
            db.close()
        if crash:
            os._exit(17)  # provider committed, application has not saved the receipt
        return receipt

    return charge


def demo(directory: Path) -> None:
    database, remote = directory / "app.db", directory / "remote.db"
    db = sqlite3.connect(database)
    provider = sqlite3.connect(remote)
    provider.executescript("""
        CREATE TABLE calls(key, amount);
        CREATE TABLE charges(key PRIMARY KEY, amount, receipt);
    """)
    db.execute("""CREATE TABLE payments(
        id INTEGER PRIMARY KEY, record, version, state, active_key, amount, receipt)""")
    initial = json.dumps(asdict(StateData(PaymentStatus.NEW)))
    with db:
        db.execute(
            "INSERT INTO payments VALUES (1,?,0,'new',NULL,NULL,NULL)", (initial,)
        )
    Payment(db, 1, initial, None, None).request(1250)
    for mode, code in [("crash", 17), ("retry", 0), ("completed", 0)]:
        process = subprocess.run(
            [
                sys.executable,
                "-S",
                "-m",
                "tests.durable.durable_payment",
                database,
                remote,
                mode,
            ]
        )
        assert process.returncode == code
        if mode == "crash":
            state, key, receipt = db.execute(
                "SELECT state,active_key,receipt FROM payments"
            ).fetchone()
            assert state == PaymentStatus.PENDING and key and receipt is None
    assert provider.execute("SELECT * FROM calls").fetchall() == [(key, 1250)] * 2
    assert provider.execute("SELECT * FROM charges").fetchall() == [
        (key, 1250, "receipt-" + key)
    ]
    assert db.execute("SELECT state,active_key,receipt FROM payments").fetchall() == [
        (PaymentStatus.PAID, None, "receipt-" + key)
    ]
    db.close()
    provider.close()
    print("calls=2 charges=1 receipts=1")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as directory:
            demo(Path(directory))
    else:
        database, remote, mode = sys.argv[1:]
        send = fake_provider(remote, mode == "crash")
        if mode == "retry":
            # The original process exited. This receiver still deduplicates the key.
            with closing(sqlite3.connect(database)) as db:
                row = db.execute(
                    "SELECT id,record,amount,receipt FROM payments WHERE id=1"
                ).fetchone()
                payment = Payment(db, *row)
                assert payment.record.key is not None
                payment.charge.retry(payment.record.key, send)
        else:
            worker(database, send)
