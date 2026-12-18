"""Integration tests for the example's conditional SQLite writes."""

from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from django_fsm import RecoveryRequired, StateData
from examples.payment_recovery import discover, load, recover
from examples.durable_payment import Conflict, Payment, worker


class PaymentDatabase(unittest.TestCase):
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


class SQLiteTests(PaymentDatabase):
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

    def test_failed_completion_requires_verification(self):
        self.load().request(1250)
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='paid' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            worker(self.path, lambda *a, **kw: "r1")
        pending = self.load()
        self.assertEqual(pending.state, "pending")
        self.assertIsNone(pending.receipt)
        self.assertTrue(pending.record.key)
        self.db.execute("DROP TRIGGER fail")
        pending.receipt = "r1"
        pending.charge.reconcile(pending.record.key)
        worker(self.path, self.fail)
        self.assertEqual(self.load().receipt, "r1")

    def test_discovery_selects_unclaimed_rows(self):
        self.load().request(1250)
        self.assertEqual([p.pk for p in discover(self.db)], [1])
        worker(self.path, lambda key, amount: "r1")
        self.assertEqual(self.load().receipt, "r1")

    def test_unknown_outcome_preserves_claim_until_verified(self):
        self.load().request(1250)

        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        before = self.load().record
        writes = self.db.total_changes
        for evidence in (None, (1250, "pending", None), (1250, "paid", None)):
            with self.subTest(evidence=evidence):
                recover(
                    self.load(),
                    self.fail,
                    dedup_valid=False,
                    lookup=lambda key: evidence,
                )
                self.assertEqual(self.db.total_changes, writes)
                self.assertEqual(discover(self.db), [])
                worker(self.path, self.fail)
                self.assertEqual(self.load().record, before)
        recover(
            self.load(),
            self.fail,
            dedup_valid=False,
            lookup=lambda key: (1250, "paid", "verified"),
        )
        p = self.load()
        self.assertEqual(p.record, StateData("paid", version=before.version + 1))
        self.assertEqual(p.receipt, "verified")

    def test_amount_checked_on_claim_retry_and_completion(self):
        self.load().request(1250)
        p = self.load()
        p.amount = 1
        with self.assertRaises(Conflict):
            p.charge(self.fail)

        def lost(*args):
            raise TimeoutError

        p = self.load()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        p.amount = 1
        with self.assertRaises(Conflict):
            p.charge.retry(p.record.key, self.fail)
        with self.assertRaises(Conflict):
            p.charge.reconcile(p.record.key)
        self.assertEqual(self.load().amount, 1250)

    def test_entire_row_on_rejected_request(self):
        old = self.db.execute("SELECT * FROM payments").fetchone()
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='pending' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.load().request(1250)
        self.assertEqual(self.db.execute("SELECT * FROM payments").fetchone(), old)

    def test_stale_retry(self):
        self.load().request(1250)

        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        a, b = self.load(), self.load()
        key = a.record.key
        with self.assertRaises(TimeoutError):
            a.charge.retry(key, lost)
        self.assertEqual(a.record.key, key)
        self.assertEqual(a.record.version, b.record.version + 1)
        with self.assertRaises(Conflict):
            b.charge.retry(key, lost)


class WorkerTests(PaymentDatabase):
    def setUp(self):
        super().setUp()
        load(self.db).request(1250)

    def test_new_reader_and_stale_reader_during_provider_call(self):
        with closing(sqlite3.connect(self.path)) as second:
            stale = load(second)

            def provider(idempotency_key, amount):
                fresh = load(second)
                self.assertEqual(fresh.record.key, idempotency_key)
                with self.assertRaises(RecoveryRequired):
                    fresh.charge(self.fail)
                with self.assertRaises(Conflict):
                    stale.charge(lambda *args: self.fail())
                return "receipt"

            load(self.db).charge(provider)
            self.assertEqual(load(second).receipt, "receipt")

    def test_two_reconcilers(self):
        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            load(self.db).charge(lost)
        with closing(sqlite3.connect(self.path)) as second:
            a, b = load(self.db), load(second)
            key = a.record.key
            a.receipt = "verified"
            a.charge.reconcile(key)
            b.receipt = "conflicting"
            with self.assertRaises(Conflict):
                b.charge.reconcile(key)
            self.assertEqual(load(second).receipt, "verified")

    def test_worker_does_not_supersede_running_charge(self):
        def send(key, amount):
            before = self.load().record
            worker(self.path, lambda *_: "competing")
            self.assertEqual(self.load().record, before)
            return "verified"

        self.load().charge(send)
        self.assertEqual(self.load().receipt, "verified")

    def test_decline_does_not_save_unverified_receipt(self):
        p = self.load()
        with self.assertRaises(TimeoutError):
            p.charge(lambda *_: (_ for _ in ()).throw(TimeoutError))
        p.receipt = "unverified"
        p.charge.reconcile(p.record.key, via=p.fail)
        self.assertIsNone(self.load().receipt)
