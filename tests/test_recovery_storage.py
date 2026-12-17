"""Exercise the SQLite example with independent readers and stale attempts."""

from contextlib import closing
import sqlite3
import unittest

import django_fsm as fsm
from examples.payment_recovery import load
from examples.durable_payment import Conflict
from tests import test_payment_storage


class WorkerTests(unittest.TestCase):
    def setUp(self):
        db = test_payment_storage.SQLiteTests()
        self.addCleanup(db.doCleanups)
        db.setUp()
        self.fixture = db
        load(db.db).request(1250)

    def test_new_reader_and_stale_reader_during_provider_call(self):
        with closing(sqlite3.connect(self.fixture.path)) as second:
            stale = load(second)

            def provider(idempotency_key, amount):
                fresh = load(second)
                self.assertEqual(fresh.record.key, idempotency_key)
                with self.assertRaises(fsm.RecoveryRequired):
                    fresh.charge(self.fail)
                with self.assertRaises(Conflict):
                    stale.charge(lambda *args: self.fail())
                return "receipt"

            load(self.fixture.db).charge(provider)
            self.assertEqual(load(second).receipt, "receipt")

    def test_two_reconcilers(self):
        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            load(self.fixture.db).charge(lost)
        with closing(sqlite3.connect(self.fixture.path)) as second:
            a, b = load(self.fixture.db), load(second)
            key = a.record.key
            a.charge.reconcile(key, "charge", "verified")
            a.charge.retry(key, self.fail)
            with self.assertRaises(Conflict):
                b.charge.reconcile(key, "charge", "conflicting")
            self.assertEqual(load(second).receipt, "verified")

    def test_invalid_declarations(self):
        for fields, result in [
            (("amount",), None),
            (("amount",), "amount"),
            ((), "receipt"),
            (("amount", "amount"), "receipt"),
        ]:
            state = fsm.State(None, default="pending")
            with self.assertRaises((TypeError, ValueError)):
                state.transition(
                    source="pending", target="paid", payload=fields, result=result
                )(lambda obj: None)
