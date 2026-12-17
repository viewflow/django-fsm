"""Storage-level checks for competing and interrupted transitions."""

from contextlib import closing
import sqlite3
import unittest

from django_fsm import RecoveryConflict
from examples.durable_payment import Conflict
from examples.payment_flow import load
from tests import test_payment_storage


class FlowStorageTests(unittest.TestCase):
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
