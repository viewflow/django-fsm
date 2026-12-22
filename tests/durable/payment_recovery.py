"""python -S -m tests.durable.payment_recovery

Reuse the SQLite persistence hooks from durable_payment. The application
verifies the provider's guarantees for this particular request. A timeout,
an expired key or an inconclusive lookup never establishes absence.

The worker skips active claims. An authorized operator can load one by ID,
verify the provider reference and amount, set payment.receipt and call charge.reconcile(key).
This records an existing fact even if permission to initiate a new charge has
expired. The application is responsible for authorizing that action.
"""

from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from django_fsm import RecoveryConflict, StateData
from tests.durable.durable_payment import (
    PaymentStatus,
    Payment,
    Provider,
    usable_receipt,
)

Confirmation = tuple[int, str, str | None]


def recover(
    payment: Payment,
    provider: Provider,
    *,
    dedup_valid: bool,
    lookup: Callable[[str], Confirmation | None],
) -> str | None:
    """Called on a freshly loaded interrupted payment, never on a stale object."""
    record = payment.record
    record.validate()
    # Another worker may have finished it, or the claim may belong to another
    # operation. Never ask the provider about a key that is not this charge.
    if (
        record.value != PaymentStatus.PENDING
        or record.transition != "charge"
        or not record.key
    ):
        raise RecoveryConflict("No interrupted charge to recover")
    key = record.key
    if dedup_valid:
        # The receiver must deduplicate even simultaneous calls and return
        # the original receipt. A version check alone cannot guarantee this.
        return payment.charge.retry(key, provider)
    confirmed = lookup(key)
    if confirmed is None:
        # Keep the claim. The application can route it to manual review.
        # Absence also requires proving no attempt can still reach the receiver.
        return None
    amount, status, receipt = confirmed
    if amount != payment.amount:
        raise ValueError("Provider amount differs from the payment")
    if status == "declined":
        payment.charge.reconcile(key, via=payment.fail)
        return None
    if status != "paid" or not usable_receipt(receipt):
        return None
    payment.receipt = receipt
    payment.charge.reconcile(key)
    return receipt


def load(db: sqlite3.Connection) -> Payment:
    row = db.execute("SELECT id, record, amount, receipt FROM payments").fetchone()
    return Payment(db, *row)


def discover(db: sqlite3.Connection) -> list[Payment]:
    """An operator can still load a claimed payment directly by ID."""
    rows = db.execute("""SELECT id, record, amount, receipt FROM payments
           WHERE state='pending' AND active_key IS NULL""")
    return [Payment(db, *row) for row in rows]


def attempt(directory: Path, mode: str, phase: str) -> None:
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "provider")) as remote,
    ):

        def provider(idempotency_key: str, amount: int) -> str:
            with remote:
                status = "declined" if mode == "declined" else "paid"
                remote.execute(
                    "INSERT INTO calls VALUES (?,?,?)",
                    (idempotency_key, amount, status),
                )
                # Only the retry scenario has receiver-side deduplication.
                if status == "paid" and (
                    mode != "retry"
                    or not remote.execute(
                        "SELECT 1 FROM charges WHERE reference=?", (idempotency_key,)
                    ).fetchone()
                ):
                    remote.execute(
                        "INSERT INTO charges VALUES (?,?,?)",
                        (idempotency_key, amount, "receipt-1"),
                    )
            if phase == "crash":
                os._exit(17)
            assert status == "paid"
            return "receipt-1"

        def lookup(key: str) -> Confirmation | None:
            if mode == "unresolved":
                return None
            return remote.execute(
                """SELECT calls.amount, calls.status, charges.receipt
                   FROM calls LEFT JOIN charges USING (reference)
                   WHERE calls.reference=?""",
                (key,),
            ).fetchone()

        if phase == "resume":
            # The parent observed this payment's worker exit. Recovery is
            # separate from scans for fresh work.
            payment = load(db)
            recover(payment, provider, dedup_valid=mode == "retry", lookup=lookup)
        else:
            for payment in discover(db):
                payment.charge(provider)


def demo(directory: Path, mode: str) -> None:
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "provider")) as remote,
    ):
        db.execute(
            """CREATE TABLE payments(
            id INTEGER PRIMARY KEY, record, version, state, active_key, amount, receipt)"""
        )
        with db:
            db.execute(
                "INSERT INTO payments VALUES (1,?,0,'new',NULL,NULL,NULL)",
                (json.dumps(asdict(StateData(PaymentStatus.NEW))),),
            )
        remote.executescript("""CREATE TABLE calls(reference, amount, status);
                                CREATE TABLE charges(reference, amount, receipt);""")
        load(db).request(1250)
        for phase, expected in [("crash", 17), ("resume", 0), ("rescan", 0)]:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    "-m",
                    "tests.durable.payment_recovery",
                    directory,
                    mode,
                    phase,
                ]
            )
            assert proc.returncode == expected
            if phase == "crash":
                key = load(db).record.key
                assert key
        p = load(db)
        calls = remote.execute("SELECT reference, amount FROM calls").fetchall()
        assert calls == [(key, 1250)] * (2 if mode == "retry" else 1)
        charges = remote.execute("SELECT * FROM charges").fetchall()
        assert charges == ([] if mode == "declined" else [(key, 1250, "receipt-1")])
        if mode == "declined":
            assert (
                p.state == PaymentStatus.FAILED
                and p.receipt is None
                and not discover(db)
            )
            assert p.record.key is None
        elif mode == "unresolved":
            assert (
                p.state == PaymentStatus.PENDING
                and p.record.key == key
                and p.receipt is None
            )
            assert not discover(db)
        else:
            assert p.state == PaymentStatus.PAID and p.receipt == "receipt-1"
            assert p.record.key is None
        print(
            f"{mode}: calls={len(calls)} charges={len(charges)} state={p.state.value}"
        )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for scenario in ("retry", "reconciled", "declined", "unresolved"):
            with tempfile.TemporaryDirectory() as path:
                demo(Path(path), scenario)
    else:
        attempt(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
