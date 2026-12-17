"""#309 v4 regressions from external review."""

from dataclasses import replace
import unittest
from tests.test_minimal import checkpoints

import django_fsm as fsm
from tests.test_recovery import Conflict, Lost, payment_type
from tests.test_multistep import flow_type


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
        p.charge.reconcile(key, "charge", "r")
        p.charge.retry(key, self.fail)
        self.assertEqual((p.state, p.receipt), (Status.PAID, "r"))

    def test_ac7_source_required(self):
        self.p.record = replace(self.p.record, value="cancelled")
        with self.assertRaises(fsm.NoTransition):
            self.p.charge.reconcile(self.key, "charge", "r")
        self.assertFalse(self.p.events)

    def test_ac8_nested_json_types(self):
        p = self.p
        p.charge.reconcile(self.key, "charge", {"flags": [True], "id": 1})
        p.charge.retry(self.key, self.fail)
        p.events.clear()
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.reconcile(self.key, "charge", {"flags": [1], "id": 1})
        self.assertIsNone(
            p.charge.reconcile(self.key, "charge", {"id": 1, "flags": [True]})
        )
        self.assertFalse(p.events)

    def test_ac10_existing_attribute(self):
        self.p.receipt = "old"
        self.p.charge.reconcile(self.key, "charge", "new")
        self.p.reject = True
        with self.assertRaises(Conflict):
            self.p.charge.retry(self.key, self.fail)
        self.assertEqual(self.p.receipt, "old")

    def test_ac10_absent_attribute(self):
        del self.p.receipt
        self.p.charge.reconcile(self.key, "charge", "new")
        self.p.reject = True
        with self.assertRaises(Conflict):
            self.p.charge.retry(self.key, self.fail)
        self.assertFalse(hasattr(self.p, "receipt"))

    def test_ac10_postcommit_failure(self):
        @self.Payment.state.on_success()
        def fail(obj, *args):
            raise LookupError

        with self.assertRaises(LookupError):
            self.p.charge.reconcile(self.key, "charge", "verified")
            self.p.charge.retry(self.key, self.fail)
        self.assertEqual((self.p.state, self.p.receipt), ("paid", "verified"))

    def test_ac11_malformed_records(self):
        journal = self.p.record.journal
        for attr in journal:
            with self.subTest(attr=attr), self.assertRaises(fsm.RecoveryConflict):
                _ = self.Payment(
                    replace(
                        self.p.record,
                        journal={k: v for k, v in journal.items() if k != attr},
                    )
                ).state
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
        fresh.charge.reconcile(self.key, "charge", "verified")
        fresh.charge.retry(self.key, self.fail)
        self.assertFalse(fresh.record.requires_review)
        with self.assertRaises(fsm.RecoveryConflict):
            fresh.charge.defer(self.key)

    def test_ac12_review_preserves_steps(self):
        self.assertTrue(hasattr(self.p.charge, "defer"))
        p = flow_type()()
        with self.assertRaises(Lost):
            p.charge(lambda *a, **kw: "receipt", lost)
        k = p.record.key
        p.charge.defer(k)
        p.charge.reconcile(k, "notify", None)
        self.assertTrue(p.record.requires_review)
        self.assertEqual(checkpoints(p.record), {"charge": "receipt", "notify": None})
        p.charge.retry(k, self.fail, self.fail)
        self.assertFalse(p.record.requires_review)
