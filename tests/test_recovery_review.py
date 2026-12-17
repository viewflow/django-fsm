"""#309 v4 regressions from external review."""

from dataclasses import replace
import unittest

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
        class Payment:
            state = fsm.State(fsm.StateData, default="pending")
            amount = 50
            allowed = True

            @state.transition(
                source="pending",
                target="paid",
                payload=("amount",),
                result="receipt",
                conditions=[lambda p: p.allowed],
            )
            def charge(self):
                self.saved_key = self.charge.key
                raise Lost

        p = Payment()
        with self.assertRaises(Lost):
            p.charge()
        p.allowed = False
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.charge.retry(p.saved_key)
        p.charge.reconcile(p.saved_key, "r")
        self.assertEqual((p.state, p.receipt), ("paid", "r"))

    def test_ac7_source_required(self):
        self.p.record = replace(self.p.record, value="cancelled")
        with self.assertRaises(fsm.NoTransition):
            self.p.charge.reconcile(self.key, "r")
        self.assertFalse(self.p.events)

    def test_ac8_nested_json_types(self):
        p = self.p
        p.charge.reconcile(self.key, {"flags": [True], "id": 1})
        p.events.clear()
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.reconcile(self.key, {"flags": [1], "id": 1})
        self.assertEqual(
            p.charge.reconcile(self.key, {"id": 1, "flags": [True]}), p.receipt
        )
        self.assertFalse(p.events)

    def test_ac10_existing_attribute(self):
        self.p.receipt = "old"
        self.p.reject = True
        with self.assertRaises(Conflict):
            self.p.charge.reconcile(self.key, "new")
        self.assertEqual(self.p.receipt, "old")

    def test_ac10_absent_attribute(self):
        del self.p.receipt
        self.p.reject = True
        with self.assertRaises(Conflict):
            self.p.charge.reconcile(self.key, "new")
        self.assertFalse(hasattr(self.p, "receipt"))

    def test_ac10_postcommit_failure(self):
        @self.Payment.state.on_success()
        def fail(obj, *args):
            raise LookupError

        with self.assertRaises(LookupError):
            self.p.charge.reconcile(self.key, "verified")
        self.assertEqual((self.p.state, self.p.receipt), ("paid", "verified"))

    def test_ac11_malformed_records(self):
        fp = self.p.record.fingerprint
        for attrs in [
            dict(completed_key="k"),
            dict(completed_transition="charge"),
            dict(completed_key="", completed_transition="", fingerprint=fp),
            dict(completed_key="k", completed_transition="charge"),
            dict(
                completed_key="k",
                completed_transition="charge",
                fingerprint=fp,
                key="b",
                transition="run",
            ),
            dict(fingerprint=fp),
            dict(key=1, transition="run"),
            dict(key="k", transition=" "),
        ]:
            with self.subTest(attrs=attrs), self.assertRaises(ValueError):
                _ = self.Payment(fsm.StateData("pending", **attrs)).state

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
        fresh.charge.reconcile(self.key, "verified")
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
        p.charge.reconcile_step(k, "notify", None)
        self.assertTrue(p.record.requires_review)
        self.assertEqual(p.record.checkpoints, {"charge": "receipt", "notify": None})
        p.charge.retry(k, self.fail, self.fail)
        self.assertFalse(p.record.requires_review)
