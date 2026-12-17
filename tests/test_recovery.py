"""Public contract for #309 v4."""

import json
import os
import subprocess
import sys
import unittest
from dataclasses import asdict
from copy import deepcopy
from pathlib import Path

import django_fsm as fsm


class Lost(Exception):
    pass


class Conflict(Exception):
    pass


def payment_type():
    class Payment:
        state = fsm.State(None, default="pending")

        def __init__(self, record=None):
            self.record = record or fsm.StateData("pending")
            self.amount = 1250
            self.receipt = None
            self.events = []
            self.reject = False

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def update(self, value):
            self.record = value

        @state.persist()
        def save(self, write):
            phase = write.phase
            if self.reject:
                raise Conflict
            self.events.append(phase)

        @state.on_success()
        def notify(self, *args):
            self.events.append(("success", self.receipt))

        def allowed(self):
            self.events.append("predicate")
            return True

        @state.transition(
            source="pending",
            target="paid",
            conditions=[allowed],
            permission=None,
        )
        def charge(self, provider):
            self.events.append("body")
            self.receipt = provider(self.charge.key, deepcopy(self.amount))
            return self.receipt

        @state.transition(source="paid", target="pending")
        def reset(self):
            pass

    return Payment


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(fsm, "RecoveryRequired"), "missing recovery API")
        self.Payment = payment_type()
        self.p = self.Payment()
        self.calls = []

    def provider(self, idempotency_key, amount):
        self.calls.append((amount, idempotency_key))
        return "r1"

    def interrupt(self):
        def lost(*args, **kwargs):
            self.provider(*args, **kwargs)
            raise Lost

        with self.assertRaises(Lost):
            self.p.charge(lost)
        record = fsm.StateData(**json.loads(json.dumps(asdict(self.p.record))))
        return self.Payment(record), record.key

    def test_ac1_ac2_ac6_retry(self):
        p, k = self.interrupt()
        self.assertTrue(k)
        self.assertEqual(p.charge.retry(k, self.provider), "r1")
        self.assertEqual(self.calls, [(1250, k)] * 2)
        self.assertEqual(
            p.events,
            ["predicate", "body", "claim", "complete", ("success", "r1")],
        )
        self.assertEqual((p.state, p.receipt, p.record.key), ("paid", "r1", None))
        p.reset()
        p.charge(self.provider)
        self.assertNotEqual(self.calls[-1][1], k)

    def test_ac3_ac5_uncertain(self):
        p, k = self.interrupt()
        self.assertFalse(p.charge.can_proceed(False))
        self.assertFalse(self.Payment.state.get_available_transitions(p, p.state, None))
        with self.assertRaises(fsm.RecoveryRequired):
            p.charge(self.fail)
        self.assertEqual(p.record.key, k)
        self.assertEqual(p.events, [])

    def test_domain_objects_need_no_library_codec(self):
        p = self.Payment()
        p.amount = (1, 2)
        receipt = object()
        self.assertIs(p.charge(lambda key, amount: receipt), receipt)
        self.assertNotIn("amount", asdict(p.record))
        self.assertNotIn("receipt", asdict(p.record))
        self.assertIsNone(p.charge.retry(p.record.completed_key, self.fail))
        self.assertIs(p.receipt, receipt)

    def test_ac4_snapshot(self):
        self.p.amount = {"parts": [1, 2], "country": "KZ"}

        def mutate(idempotency_key, amount):
            amount["parts"].append(3)
            raise Lost

        with self.assertRaises(Lost):
            self.p.charge(mutate)
        self.assertEqual(self.p.amount["parts"], [1, 2])
        self.p.amount = {"country": "KZ", "parts": [1, 2]}
        self.p.charge.retry(self.p.record.key, self.provider)
        self.assertEqual(self.calls[0][0]["parts"], [1, 2])

    def test_ac6_wrong_identity(self):
        p, k = self.interrupt()
        for call in [
            lambda: p.charge.retry("wrong", self.fail),
            lambda: p.charge.reconcile("wrong"),
            lambda: p.reset.retry(k),
        ]:
            with self.assertRaises(fsm.RecoveryConflict):
                call()
        self.assertEqual(p.events, [])

    def test_ac7_verified_receipt(self):
        p, k = self.interrupt()
        p.receipt = "verified"
        p.charge.reconcile(k)
        self.assertEqual(p.events, ["complete", ("success", "verified")])
        self.assertEqual(p.state, "paid")
        self.assertEqual(len(self.calls), 1)

    def test_ac7_stale_version(self):
        p, k = self.interrupt()
        p.reject = True
        with self.assertRaises(Conflict):
            p.charge.reconcile(k)
        self.assertEqual((p.record.key, p.state), (k, "pending"))
        self.assertEqual(p.events, [])

    def test_ac8_completed(self):
        self.p.charge(self.provider)
        k = self.calls[0][1]
        p = self.Payment(fsm.StateData(**json.loads(json.dumps(asdict(self.p.record)))))
        p.receipt = self.p.receipt
        self.assertEqual(p.record.completed_key, k)
        self.assertIsNone(p.charge.retry(k, self.fail))
        self.assertIsNone(p.charge.reconcile(k))
        with self.assertRaises(fsm.NoTransition):
            p.charge(self.fail)
        self.assertEqual(p.events, [])
        self.assertEqual(p.receipt, "r1")


class RecoveryExample(unittest.TestCase):
    def test_ac9_example(self):
        root = Path(__file__).resolve().parents[1]
        example = root / "examples/payment_recovery.py"
        self.assertTrue(example.exists(), "missing example")
        result = subprocess.run(
            [sys.executable, "-S", str(example)],
            cwd=root,
            env=dict(os.environ, PYTHONPATH=str(root)),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in ("retry", "reconciled", "unresolved"):
            self.assertIn(label, result.stdout)
