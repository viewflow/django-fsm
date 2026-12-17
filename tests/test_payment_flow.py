"""Storage-level checks for competing and interrupted transitions."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

from django_fsm import RecoveryConflict
from examples.durable_payment import Conflict
from examples.payment_flow import load
from tests.test_payment_storage import PaymentDatabase


class FlowStorageTests(PaymentDatabase):
    def setUp(self):
        super().setUp()
        load(self.db).request(1250)

    def test_competing_reconciliation(self):
        def provider(idempotency_key, amount):
            with closing(sqlite3.connect(self.path)) as other:
                worker = load(other)
                worker.receipt = "verified"
                worker.charge.reconcile(idempotency_key)
            return "stale"

        with self.assertRaises(Conflict):
            load(self.db).charge(provider)
        p = load(self.db)
        self.assertEqual(p.state, "paid")
        self.assertEqual(p.receipt, "verified")
        self.assertIsNone(p.record.key)

    def test_notification_lost(self):
        p = load(self.db)
        p.charge(lambda *args: "receipt")
        calls = []

        def lost(key, receipt):
            calls.append((key, receipt))
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            p.notify(lost)
        fresh = load(self.db)
        self.assertEqual(fresh.state, "paid")
        self.assertEqual(fresh.record.transition, "notify")
        with self.assertRaises(RecoveryConflict):
            fresh.charge.retry(fresh.record.key, self.fail)
        fresh.notify.retry(fresh.record.key, lambda *args: calls.append(args))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(load(self.db).state, "notified")

    def test_changed_receipt_before_notify(self):
        p = load(self.db)
        p.charge(lambda *args: "receipt")
        p.receipt = "changed"
        with self.assertRaises(Conflict):
            p.notify(self.fail)


class ExampleTests(unittest.TestCase):
    def test_restart(self):
        root = Path(__file__).resolve().parents[1]
        example = root / "examples/payment_flow.py"
        self.assertTrue(example.exists())
        result = subprocess.run(
            [sys.executable, "-S", str(example)],
            cwd=root,
            env=dict(os.environ, PYTHONPATH=str(root)),
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in ("before", "after"):
            self.assertIn(label, result.stdout)


class WorkerBoundaries(PaymentDatabase):
    def test_no_implicit_notification_retry(self):
        from examples.payment_flow import worker

        p = load(self.db)
        p.request(1250)
        p.charge(lambda *_: "receipt")

        def lost(*args):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            p.notify(lost)
        calls = []
        worker(load(self.db), self.fail, lambda *args: calls.append(args))
        self.assertEqual(calls, [])
        self.assertEqual(load(self.db).record, p.record)

    def test_receipt_immutable_after_notification(self):
        from examples.payment_flow import Payment

        class Archive(Payment):
            @Payment.state.transition(source="notified", target="archived")
            def archive(self):
                pass

        p = Archive(
            self.db,
            *self.db.execute(
                "SELECT id,record,amount,receipt FROM payments"
            ).fetchone(),
        )
        p.request(1250)
        p.charge(lambda *_: "receipt")
        p.notify(lambda *_: None)
        p.receipt = "replacement"
        with self.assertRaises(Conflict):
            p.archive()
        self.assertEqual(load(self.db).receipt, "receipt")
