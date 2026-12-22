"""python -S -m tests.durable.payment_flow

The paid state and receipt are the checkpoint between charge and notify.
This example can retry because both receivers deduplicate concurrent requests
and return the original result. For an unknown outcome see payment_recovery.py.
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

from django_fsm import StateData
from tests.durable.durable_payment import (
    PaymentStatus,
    Payment as StoredPayment,
    Provider,
)

Delivery = Callable[[str, str], None]


class Payment(StoredPayment):
    @StoredPayment.state.transition(
        source=PaymentStatus.PAID, target=PaymentStatus.NOTIFIED
    )
    def notify(self, deliver: Delivery) -> None:
        if self.receipt is None:
            raise ValueError("Cannot notify without a receipt")
        deliver(self.notify.key, self.receipt)


def load(db: sqlite3.Connection) -> Payment:
    row = db.execute("SELECT id, record, amount, receipt FROM payments").fetchone()
    return Payment(db, *row)


def worker(payment: Payment, provider: Provider, notify: Delivery) -> None:
    """Run fresh work only. A claimed row may still have a live owner."""
    if payment.record.key:
        return
    if payment.state == PaymentStatus.PENDING:
        payment.charge(provider)
    if payment.state == PaymentStatus.PAID:
        payment.notify(notify)


def attempt(directory: Path, phase: str) -> None:
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "remote")) as remote,
    ):

        def effect(name: str, value: int | str, key: str) -> None:
            with remote:
                remote.execute("INSERT INTO calls VALUES (?, ?, ?)", (name, value, key))
                remote.execute(
                    "INSERT OR IGNORE INTO effects VALUES (?, ?, ?)", (name, value, key)
                )
                original = remote.execute(
                    "SELECT name, value FROM effects WHERE key=?", (key,)
                ).fetchone()
                if original != (name, value):
                    raise ValueError("Effect key reused with different inputs")

        def provider(idempotency_key: str, amount: int) -> str:
            effect("charge", amount, idempotency_key)
            if phase == "before":
                os._exit(17)
            return "receipt-1"

        def notify(idempotency_key: str, receipt: str) -> None:
            effect("notify", receipt, idempotency_key)

        payment = load(db)
        if phase == "after":
            # Run this in a separate process. The hook exits only after SQLite
            # commits the receipt and before the next effect is attempted.
            @Payment.state.setter()
            def stop_after_receipt(
                obj: Payment, previous: StateData, current: StateData, transition: str
            ) -> None:
                obj.save(previous, current, transition)
                if current.key is None and current.value == PaymentStatus.PAID:
                    os._exit(17)

        # The parent waited for the previous process to exit. Only this
        # explicit recovery path relies on the receiver's deduplication.
        if phase == "resume" and payment.record.key:
            if payment.record.transition == "charge":
                payment.charge.retry(payment.record.key, provider)
            elif payment.record.transition == "notify":
                payment.notify.retry(payment.record.key, notify)
        worker(payment, provider, notify)


def demo(directory: Path, phase: str) -> None:
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "remote")) as remote,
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
        remote.executescript("""CREATE TABLE calls(name, value, key);
                                CREATE TABLE effects(name, value, key PRIMARY KEY);""")
        load(db).request(1250)
        for mode, expected in [(phase, 17), ("resume", 0), ("completed", 0)]:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    "-m",
                    "tests.durable.payment_flow",
                    directory,
                    mode,
                ]
            )
            assert proc.returncode == expected
            if mode == phase:
                p = load(db)
                if phase == "before":
                    assert p.state == PaymentStatus.PENDING and p.receipt is None
                    key = p.record.key
                else:
                    assert p.state == PaymentStatus.PAID and p.receipt == "receipt-1"
                    assert p.record.key is None
                    (key,) = remote.execute(
                        "SELECT key FROM calls WHERE name='charge'"
                    ).fetchone()
                assert key
        paid = load(db)
        assert paid.state == PaymentStatus.NOTIFIED and paid.receipt == "receipt-1"
        calls = remote.execute(
            "SELECT name,value,key FROM calls ORDER BY rowid"
        ).fetchall()
        assert calls[:-1] == [("charge", 1250, key)] * (2 if phase == "before" else 1)
        assert calls[-1][:2] == ("notify", "receipt-1") and calls[-1][2] != key
        assert remote.execute("SELECT count(*) FROM effects").fetchone() == (2,)
        print(
            f"{phase}: charge_calls={len(calls)-1} charges=1 deliveries=1 state=notified"
        )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for scenario in ("before", "after"):
            with tempfile.TemporaryDirectory() as path:
                demo(Path(path), scenario)
    else:
        attempt(Path(sys.argv[1]), sys.argv[2])
