"""Storage-level checks for competing and incompatible checkpoint writes."""

from contextlib import closing
import sqlite3
import unittest
from tests.test_minimal import checkpoints

from django_fsm import RecoveryConflict
from examples.durable_payment import Conflict
from examples.multistep_payment import load
from tests import test_payment_storage


class StepStorageTests(unittest.TestCase):
    def setUp(self):
        fixture = test_payment_storage.SQLiteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.db = fixture.db
        self.path = fixture.path
        load(self.db).request(1250)

    def test_competing_reconciliation(self):
        def provider(idempotency_key, amount):
            with closing(sqlite3.connect(self.path)) as other:
                worker = load(other)
                worker.charge.reconcile(idempotency_key, "charge", "verified")
            return "stale"

        with self.assertRaises(Conflict):
            load(self.db).charge(provider, self.fail)
        p = load(self.db)
        self.assertEqual(checkpoints(p.record), {"charge": "verified"})
        self.assertEqual(p.state, "pending")
        p.charge.retry(p.record.key, self.fail, lambda key, receipt, **kw: None)
        self.assertEqual(load(self.db).receipt, "verified")

    def test_corrupt_result_rejected_before_claim(self):
        def notify(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            load(self.db).charge(lambda *a, **kw: "original", notify)
        p = load(self.db)
        p.record.journal["steps"][0]["result"] = "corrupt"
        with self.assertRaises(RecoveryConflict):
            p.charge.retry(p.record.key, self.fail, self.fail)
        self.assertEqual(load(self.db).record.version, p.record.version)

    def test_failed_completion_replays_both_results_including_none(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='paid' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            load(self.db).charge(lambda *a, **kw: "r1", lambda *a, **kw: None)
        p = load(self.db)
        self.assertEqual(checkpoints(p.record), {"charge": "r1", "notify": None})
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual(p.charge.retry(p.record.key, self.fail, self.fail), "r1")
        self.assertIsNone(load(self.db).record.key)
