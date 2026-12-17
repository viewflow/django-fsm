"""PYTHONPATH=. python -S examples/multistep_payment.py

Use the payment repository from durable_payment.py. The only extra stored data
is in StateData. Keep checkpoint results small and JSON-compatible. Wrap each
external call in step() and keep other code safe to repeat. Bump revision for
a change of effect semantics, provider or result schema, even with the same names.

A process can die before the receipt is saved. Both demo providers deduplicate
concurrent calls by key and return the original result. If this guarantee expires,
look up the outstanding reference in payment.record.step_log[name]["key"].
After verifying the effect and its inputs, call
payment.charge.reconcile_step(payment.record.key, name, verified_result).
Leave uncertain outcomes pending. Never infer failure from a missing response.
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

from django_fsm import StateData
from examples.durable_payment import Payment as StoredPayment


class Payment(StoredPayment):
    @StoredPayment.state.transition(
        source="pending",
        target="paid",
        payload=("amount",),
        result="receipt",
        steps=("charge", "notify"),
        revision=1,
    )
    def charge(self, provider, notify):
        receipt = self.charge.step("charge", provider, self.charge.payload["amount"])
        self.charge.step("notify", notify, receipt)
        return receipt


def load(db):
    row = db.execute("SELECT id, record, amount, receipt FROM payments").fetchone()
    return Payment(db, *row)


def worker(payment, provider, notify):
    """The application authorizes retry here because both receivers deduplicate."""
    if payment.state == "pending":
        if payment.record.key:
            return payment.charge.retry(payment.record.key, provider, notify)
        return payment.charge(provider, notify)


def attempt(directory, phase):
    with (
        closing(sqlite3.connect(directory / "app")) as db,
        closing(sqlite3.connect(directory / "remote")) as remote,
    ):

        def effect(name, value, key):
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

        def provider(amount, idempotency_key):
            effect("charge", amount, idempotency_key)
            if phase == "before":
                os._exit(17)
            return "receipt-1"

        def notify(receipt, idempotency_key):
            effect("notify", receipt, idempotency_key)

        payment = load(db)
        if phase == "after":
            # Run this in a separate process. The hook exits only after SQLite
            # commits the receipt and before the next effect is attempted.
            @Payment.state.persist()
            def stop_after_receipt(obj):
                obj.save()
                if "charge" in obj.record.checkpoints:
                    os._exit(17)

        worker(payment, provider, notify)


def demo(directory, phase):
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
                (json.dumps(asdict(StateData("new"))),),
            )
        remote.executescript("""CREATE TABLE calls(name, value, key);
                                CREATE TABLE effects(name, value, key PRIMARY KEY);""")
        load(db).request(1250)
        for mode, expected in [(phase, 17), ("resume", 0), ("completed", 0)]:
            proc = subprocess.run([sys.executable, "-S", __file__, directory, mode])
            assert proc.returncode == expected
            if mode == phase:
                p = load(db)
                assert p.state == "pending" and p.receipt is None
                key = p.record.key
                assert key and p.record.step_log["charge"]["key"] == key
                assert ("charge" in p.record.checkpoints) == (phase == "after")
        paid = load(db)
        assert paid.state == "paid" and paid.receipt == "receipt-1"
        assert paid.charge.retry(key, None, None) == "receipt-1"
        calls = remote.execute(
            "SELECT name,value,key FROM calls ORDER BY rowid"
        ).fetchall()
        assert calls[:-1] == [("charge", 1250, key)] * (2 if phase == "before" else 1)
        assert calls[-1][:2] == ("notify", "receipt-1") and calls[-1][2] != key
        assert remote.execute("SELECT count(*) FROM effects").fetchone() == (2,)
        print(f"{phase}: charge_calls={len(calls)-1} charges=1 deliveries=1 state=paid")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for scenario in ("before", "after"):
            with tempfile.TemporaryDirectory() as path:
                demo(Path(path), scenario)
    else:
        attempt(Path(sys.argv[1]), sys.argv[2])
