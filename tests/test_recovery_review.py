"""#309 v4 regressions from external review."""

from dataclasses import replace
import unittest

import django_fsm as fsm
from tests.test_recovery import Conflict, Lost, payment_type


def lost(*args, **kwargs):
    raise Lost


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.Payment = payment_type()
        self.p = self.Payment()
        with self.assertRaises(Lost):
            self.p.charge(lost)
        self.key = self.p.record.key
        self.p.events.clear()

    def test_ac7_expired_condition(self):
        from tests.test_minimal import Payment, Status

        p = Payment()
        with self.assertRaises(Lost):
            p.charge(lost)
        key = p.record.key
        p.allowed = False
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.charge.retry(key, lost)
        p.receipt = "r"
        p.charge.reconcile(key)
        self.assertEqual((p.state, p.receipt), (Status.PAID, "r"))

    def test_ac7_source_required(self):
        self.p.record = replace(self.p.record, value="cancelled")
        with self.assertRaises(fsm.NoTransition):
            self.p.charge.reconcile(self.key)
        self.assertFalse(self.p.events)

    def test_no_provider_execution_on_reconcile(self):
        self.p.receipt = {"flags": [True]}
        self.p.charge.reconcile(self.key)
        self.assertEqual(self.p.events, ["complete", ("success", self.p.receipt)])

    def test_rejected_completion_preserves_claim(self):
        self.p.receipt = "new"
        self.p.reject = True
        with self.assertRaises(Conflict):
            self.p.charge.reconcile(self.key)
        self.assertEqual(self.p.record.key, self.key)
        self.assertEqual(self.p.state, "pending")

    def test_ac10_postcommit_failure(self):
        @self.Payment.state.on_success()
        def fail(obj, *args):
            raise LookupError

        with self.assertRaises(LookupError):
            self.p.receipt = "verified"
            self.p.charge.reconcile(self.key)
        self.assertEqual((self.p.state, self.p.receipt), ("paid", "verified"))

    def test_ac11_malformed_records(self):
        for attrs in [
            dict(key=None),
            dict(transition=""),
            dict(key=" "),
            dict(key=2),
            dict(completed_key="another"),
            dict(version=-1),
            dict(requires_review=1),
        ]:
            with self.subTest(attrs=attrs), self.assertRaises(ValueError):
                _ = self.Payment(replace(self.p.record, **attrs)).state
        with self.assertRaises(ValueError):
            _ = self.Payment(fsm.StateData("pending", requires_review=True)).state

    def test_ac12_defer_and_resolve(self):
        self.assertTrue(hasattr(self.p.charge, "defer"))
        before = self.p.record
        with self.assertRaises(fsm.RecoveryConflict):
            self.p.charge.defer("wrong")
        self.p.charge.defer(self.key)
        self.p.charge.defer(self.key)
        self.assertEqual(self.p.events, ["review"])
        self.assertEqual(
            self.p.record,
            replace(before, version=before.version + 1, requires_review=True),
        )
        fresh = self.Payment(self.p.record)
        fresh.receipt = "verified"
        fresh.charge.reconcile(self.key)
        self.assertFalse(fresh.record.requires_review)
        with self.assertRaises(fsm.RecoveryConflict):
            fresh.charge.defer(self.key)
