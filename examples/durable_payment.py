"""Run from the checkout with PYTHONPATH=. python -S examples/durable_payment.py.

The pending payment is its own work record. A separate outbox is useful if
multiple messages must survive later updates to the same payment. The provider
in this demo guarantees deduplication and a stable response for the same key.
Do not replay an uncertain call without that guarantee. Reconcile it first.
A competing worker can still enter the provider with a newly loaded version.
Code outside steps must be deterministic and safe to replay,
including on a completed retry. The first adapter argument is the step key.
An adapter can set a request header or call client.charge(amount, request_id=key).
Only the recorded prefix can be compared. Bump revision before changing the
workflow, including pending effects that have no stored step yet. Only a
successful request writes to SQLite. Charge records its key before I/O.
"""

from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from django_fsm import State, StateData


class Conflict(Exception):
    """Discard the stale instance and reload before deciding what to do."""


class Payment:
    state = State(None, default="new")

    def __init__(self, db, pk, record, amount, receipt):
        self.db, self.pk = db, pk
        self.record = StateData(**json.loads(record))
        self.amount, self.receipt = amount, receipt

    @state.getter()
    def read(self):
        return self.record

    @state.setter()
    def write(self, record):
        self.record = record

    @state.persist()
    def save(self, write):
        # No DB transaction spans a network call. Only final writes publish
        # the business fields. The live self.state may already be the target.
        r = self.record
        complete = write.phase == "complete"
        with self.db:
            updated = self.db.execute(
                """UPDATE payments SET record=?, version=?, state=?, active_key=?,
                       amount=CASE WHEN ? THEN ? ELSE amount END,
                       receipt=CASE WHEN ? THEN ? ELSE receipt END
                   WHERE id=? AND version=? AND state=? AND active_key IS ?""",
                (
                    json.dumps(asdict(r)),
                    r.version,
                    r.value,
                    r.key,
                    complete,
                    self.amount,
                    complete,
                    self.receipt,
                    self.pk,
                    write.previous.version,
                    write.previous.value,
                    write.previous.key,
                ),
            )
            if updated.rowcount != 1:
                raise Conflict

    @state.transition(source="new", target="pending")
    def request(self, amount):
        self.amount = amount

    @state.transition(source="pending", target="paid", revision=1)
    def charge(self, provider):
        self.receipt = self.charge.step("charge", provider, self.amount)
        return self.receipt


def worker(database, provider):
    """Discover pending work on every start. The amount is immutable once pending."""
    db = sqlite3.connect(database)
    try:
        rows = db.execute(
            """SELECT id, record, amount, receipt FROM payments
               WHERE state='pending' AND COALESCE(json_extract(record, '$.requires_review'), 0)=0"""
        ).fetchall()
        for row in rows:
            payment = Payment(db, *row)
            try:
                if payment.record.key:
                    payment.charge.retry(payment.record.key, provider)
                else:
                    payment.charge(provider)
            except Conflict:
                # Another writer won. Never retry blindly inside this attempt.
                continue
    finally:
        db.close()


def fake_provider(database, crash):
    def charge(idempotency_key, amount):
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
            os._exit(17)  # provider committed, application has not checkpointed
        return receipt

    return charge


def demo(directory):
    database, remote = directory / "app.db", directory / "remote.db"
    db = sqlite3.connect(database)
    provider = sqlite3.connect(remote)
    provider.executescript("""
        CREATE TABLE calls(key, amount);
        CREATE TABLE charges(key PRIMARY KEY, amount, receipt);
    """)
    db.execute("""CREATE TABLE payments(
        id INTEGER PRIMARY KEY, record, version, state, active_key, amount, receipt)""")
    initial = json.dumps(asdict(StateData("new")))
    with db:
        db.execute(
            "INSERT INTO payments VALUES (1,?,0,'new',NULL,NULL,NULL)", (initial,)
        )
    Payment(db, 1, initial, None, None).request(1250)
    for mode, code in [("crash", 17), ("retry", 0), ("completed", 0)]:
        process = subprocess.run(
            [sys.executable, "-S", __file__, database, remote, mode]
        )
        assert process.returncode == code
        if mode == "crash":
            state, key, receipt = db.execute(
                "SELECT state,active_key,receipt FROM payments"
            ).fetchone()
            assert state == "pending" and key and receipt is None
    assert provider.execute("SELECT * FROM calls").fetchall() == [(key, 1250)] * 2
    assert provider.execute("SELECT * FROM charges").fetchall() == [
        (key, 1250, "receipt-" + key)
    ]
    assert db.execute("SELECT state,active_key,receipt FROM payments").fetchall() == [
        ("paid", None, "receipt-" + key)
    ]
    db.close()
    provider.close()
    print("calls=2 charges=1 receipts=1")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as directory:
            demo(Path(directory))
    else:
        worker(sys.argv[1], fake_provider(sys.argv[2], sys.argv[3] == "crash"))
