"""PYTHONPATH=. python -S examples/payment_recovery.py

Reuse the SQLite persistence hooks from durable_payment. The application
verifies the provider's guarantees for this particular request. A timeout,
an expired key or an inconclusive lookup never establishes absence.

The worker excludes deferred rows. An authorized operator can load one by ID,
verify the provider reference and amount, then call charge.reconcile(key, receipt).
This records an existing fact even if permission to initiate a new charge has
expired. The application is responsible for authorizing that action.
"""

from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from django_fsm import RecoveryRequired, StateData
from examples.durable_payment import Payment as StoredPayment


class Payment(StoredPayment):
    @StoredPayment.state.transition(
        source="pending", target="paid", payload=("amount",), result="receipt"
    )
    def charge(self, provider):
        return provider(self.charge.payload["amount"], idempotency_key=self.charge.key)


def recover(payment, provider, *, dedup_valid, lookup):
    """Called on a freshly loaded interrupted payment, never on a stale object."""
    key = payment.record.key
    if dedup_valid:
        # The receiver must deduplicate even simultaneous calls and return
        # the original receipt. A version check alone cannot guarantee this.
        return payment.charge.retry(key, provider)
    confirmed = lookup(key)
    if confirmed is None:
        # Exclude the row from automatic discovery. Retry only after proving
        # absence AND that no attempt can still reach the receiver.
        payment.charge.defer(key)
        return None
    amount, receipt = confirmed
    if amount != payment.amount:
        raise ValueError("Provider amount differs from the payment")
    return payment.charge.reconcile(key, receipt)


def load(db):
    row = db.execute("SELECT id, record, amount, receipt FROM payments").fetchone()
    return Payment(db, *row)


def discover(db):
    """An operator can still load a deferred payment directly by ID."""
    rows = db.execute(
        """SELECT id, record, amount, receipt FROM payments
           WHERE state='pending' AND COALESCE(json_extract(record, '$.requires_review'), 0)=0"""
    )
    return [Payment(db, *row) for row in rows]


def attempt(directory, mode, crash):
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "provider")) as remote,
    ):

        def provider(amount, idempotency_key):
            with remote:
                remote.execute(
                    "INSERT INTO calls VALUES (?,?)", (idempotency_key, amount)
                )
                # Only the retry scenario has receiver-side deduplication.
                if (
                    mode != "retry"
                    or not remote.execute(
                        "SELECT 1 FROM charges WHERE reference=?", (idempotency_key,)
                    ).fetchone()
                ):
                    remote.execute(
                        "INSERT INTO charges VALUES (?,?,?)",
                        (idempotency_key, amount, "receipt-1"),
                    )
            if crash:
                os._exit(17)
            return "receipt-1"

        def lookup(key):
            if mode == "unresolved":
                return None
            return remote.execute(
                "SELECT amount,receipt FROM charges WHERE reference=?", (key,)
            ).fetchone()

        for payment in discover(db):
            try:
                payment.charge(provider)
            except RecoveryRequired:
                recover(payment, provider, dedup_valid=mode == "retry", lookup=lookup)


def demo(directory, mode):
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
                (json.dumps(asdict(StateData("new"))),),
            )
        remote.executescript("""CREATE TABLE calls(reference, amount);
                                CREATE TABLE charges(reference, amount, receipt);""")
        load(db).request(1250)
        for phase, expected in [("crash", 17), ("resume", 0), ("rescan", 0)]:
            proc = subprocess.run(
                [sys.executable, "-S", __file__, directory, mode, phase]
            )
            assert proc.returncode == expected
            if phase == "crash":
                key = load(db).record.key
                assert key
        p = load(db)
        calls = remote.execute("SELECT * FROM calls").fetchall()
        assert calls == [(key, 1250)] * (2 if mode == "retry" else 1)
        assert remote.execute("SELECT * FROM charges").fetchall() == [
            (key, 1250, "receipt-1")
        ]
        if mode == "unresolved":
            assert p.state == "pending" and p.record.key == key and p.receipt is None
            assert p.record.requires_review and not discover(db)
        else:
            assert p.state == "paid" and p.receipt == "receipt-1"
            assert p.charge.retry(key, None) == p.receipt
        print(f"{mode}: calls={len(calls)} charges=1 state={p.state}")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for scenario in ("retry", "reconciled", "unresolved"):
            with tempfile.TemporaryDirectory() as path:
                demo(Path(path), scenario)
    else:
        attempt(Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "crash")
