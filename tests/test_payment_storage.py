"""Integration tests for the example's conditional SQLite writes."""

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from tests.test_minimal import checkpoints

from django_fsm import StateData
from examples.durable_payment import Conflict, Payment, worker


class SQLiteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE payments(id PRIMARY KEY, record, version, state, active_key, amount, receipt)"
        )
        with self.db:
            self.db.execute(
                "INSERT INTO payments VALUES (1,?,0,'new',NULL,NULL,NULL)",
                (json.dumps(asdict(StateData("new"))),),
            )

    def load(self):
        return Payment(
            self.db,
            *self.db.execute(
                "SELECT id, record, amount, receipt FROM payments"
            ).fetchone(),
        )

    def test_request_rollback(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='pending' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.load().request(1250)
        self.assertEqual(self.load().state, "new")
        self.assertIsNone(self.load().amount)
        worker(self.path, self.fail)

    def test_stale_claim_and_completed_scan(self):
        self.load().request(1250)
        stale = self.load()
        worker(self.path, lambda *a, **kw: "r1")
        with self.assertRaises(Conflict):
            stale.charge(lambda *args: self.fail())
        worker(self.path, self.fail)
        self.assertEqual(self.load().receipt, "r1")

    def test_competing_update_during_charge(self):
        self.load().request(1250)

        def provider(idempotency_key, amount):
            current = self.load()
            self.assertEqual(current.state, "pending")
            self.assertEqual(current.record.key, idempotency_key)
            winner = StateData("paid", current.record.version + 1)
            with self.db:
                self.db.execute(
                    """UPDATE payments SET state='paid', active_key=NULL,
                    receipt='winner', version=?, record=?""",
                    (winner.version, json.dumps(asdict(winner))),
                )
            return "stale"

        worker(self.path, provider)
        self.assertEqual(self.load().receipt, "winner")

    def test_failed_completion_keeps_checkpoint(self):
        self.load().request(1250)
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='paid' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            worker(self.path, lambda *a, **kw: "r1")
        pending = self.load()
        self.assertEqual(pending.state, "pending")
        self.assertIsNone(pending.receipt)
        self.assertEqual(checkpoints(pending.record), {"charge": "r1"})
        self.db.execute("DROP TRIGGER fail")
        worker(self.path, self.fail)
        self.assertEqual(self.load().receipt, "r1")

    def test_discovery_without_review_flag(self):
        self.load().request(1250)
        with self.db:
            self.db.execute(
                "UPDATE payments SET record=json_remove(record,'$.requires_review')"
            )
        worker(self.path, lambda key, amount: "r1")
        self.assertEqual(self.load().receipt, "r1")

    def test_discovery_excludes_review(self):
        self.load().request(1250)

        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        p = self.load()
        p.charge.defer(p.record.key)
        worker(self.path, lambda *args: self.fail())
        self.assertEqual(self.load().record, p.record)
