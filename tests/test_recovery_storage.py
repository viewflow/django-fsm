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
            a.receipt = "verified"
            a.charge.reconcile(key)
            b.receipt = "conflicting"
            with self.assertRaises(Conflict):
                b.charge.reconcile(key)
            self.assertEqual(load(second).receipt, "verified")

    def test_no_extra_declarations(self):
        state = fsm.State(None, default="pending")
        for name in ("payload", "result", "revision", "steps"):
            with self.assertRaises(TypeError):
                state.transition(source="pending", target="paid", **{name: 1})(
                    lambda obj: None
                )
