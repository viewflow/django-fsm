"""Recovery decisions, evidence and interrupted transitions."""

import inspect
import json
import os
import subprocess
import sys
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from enum import Enum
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

    def test_retry(self):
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

    def test_uncertain(self):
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
        sent = []
        self.assertIs(
            p.charge(lambda key, amount: sent.append(key) or receipt), receipt
        )
        self.assertNotIn("amount", asdict(p.record))
        self.assertNotIn("receipt", asdict(p.record))
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.retry(sent[0], self.fail)
        self.assertIs(p.receipt, receipt)

    def test_snapshot(self):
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

    def test_wrong_identity(self):
        p, k = self.interrupt()
        for call in [
            lambda: p.charge.retry("wrong", self.fail),
            lambda: p.charge.reconcile("wrong"),
            lambda: p.reset.retry(k),
        ]:
            with self.assertRaises(fsm.RecoveryConflict):
                call()
        self.assertEqual(p.events, [])

    def test_verified_receipt(self):
        p, k = self.interrupt()
        p.receipt = "verified"
        p.charge.reconcile(k)
        self.assertEqual(p.events, ["complete", ("success", "verified")])
        self.assertEqual(p.state, "paid")
        self.assertEqual(len(self.calls), 1)

    def test_stale_version(self):
        p, k = self.interrupt()
        p.reject = True
        with self.assertRaises(Conflict):
            p.charge.reconcile(k)
        self.assertEqual((p.record.key, p.state), (k, "pending"))
        self.assertEqual(p.events, [])

    def test_completed(self):
        self.p.charge(self.provider)
        k = self.calls[0][1]
        p = self.Payment(fsm.StateData(**json.loads(json.dumps(asdict(self.p.record)))))
        p.receipt = self.p.receipt
        self.assertEqual(
            asdict(p.record),
            dict(
                value="paid",
                version=2,
                key=None,
                transition=None,
                requires_review=False,
            ),
        )
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.retry(k, self.fail)
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.reconcile(k)
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.defer(k)
        with self.assertRaises(fsm.NoTransition):
            p.charge(self.fail)
        self.assertEqual(p.events, [])
        self.assertEqual(p.receipt, "r1")


class RecoveryExample(unittest.TestCase):
    def test_example(self):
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


class Status(Enum):
    PENDING = 1
    PAID = 2


class Payment:
    state = fsm.State(Status, default=Status.PENDING)
    amount = 1250
    allowed = True
    reject = False

    def __init__(self, record=None):
        self.record = record or fsm.StateData(Status.PENDING)
        self.writes = []

    @state.getter()
    def read(self):
        return self.record

    @state.setter()
    def store(self, record):
        self.record = record

    @state.persist()
    def save(self, write):
        self.writes.append(write)
        if self.reject and write.phase == "complete":
            raise LookupError

    @state.transition(
        source=Status.PENDING,
        target=Status.PAID,
        conditions=[lambda obj: obj.allowed and obj.state == Status.PENDING],
    )
    def charge(self, provider):
        self.receipt = provider(self.charge.key, self.amount)
        return self.receipt


def timeout(key, value):
    raise TimeoutError


class PersistentAPITests(unittest.TestCase):
    def test_api(self):
        self.assertFalse(hasattr(Payment().charge, "step"))
        self.assertFalse(hasattr(fsm.StateData(0), "journal"))
        for arg in ("steps", "revision", "payload", "result"):
            self.assertNotIn(arg, inspect.signature(fsm.State.transition).parameters)

    def test_retry_requires_authorization(self):
        p = Payment()
        with self.assertRaises(TimeoutError):
            p.charge(timeout)
        key = p.record.key
        with self.assertRaises(fsm.RecoveryRequired):
            p.charge(self.fail)
        p.allowed = False
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.charge.retry(key, self.fail)
        self.assertEqual(len(p.writes), 1)
        p.receipt = "confirmed"
        p.charge.reconcile(key)
        self.assertEqual(p.state, Status.PAID)
        self.assertEqual(len(p.writes), 2)
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.retry(key, self.fail)
        self.assertEqual(len(p.writes), 2)

    def test_stale_identity_on_new_cycle(self):
        from tests.test_persistence import make_flow

        p = make_flow()()
        key = p.run()
        p.reset()
        with self.assertRaises(fsm.RecoveryConflict):
            p.run.retry(key)
        self.assertNotEqual(key, p.run())

    def test_no_persistent_members_on_scalar(self):
        class Plain:
            state = fsm.State(None, default=0)

            @state.transition(source=0)
            def run(self):
                pass

        for member in ("step", "retry", "reconcile", "defer", "payload", "key"):
            self.assertFalse(hasattr(Plain().run, member))

    def test_no_extra_declarations(self):
        state = fsm.State(None, default="pending")
        for name in ("payload", "result", "revision", "steps"):
            with self.assertRaises(TypeError):
                state.transition(source="pending", target="paid", **{name: 1})(
                    lambda obj: None
                )


def lost(*args, **kwargs):
    raise Lost


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.Payment = payment_type()
        self.p = self.Payment()
        with self.assertRaises(Lost):
            self.p.charge(lost)
        self.key = self.p.record.key
        self.p.events.clear()

    def test_expired_condition(self):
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

    def test_source_required(self):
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

    def test_postcommit_failure(self):
        @self.Payment.state.on_success()
        def fail(obj, *args):
            raise LookupError

        with self.assertRaises(LookupError):
            self.p.receipt = "verified"
            self.p.charge.reconcile(self.key)
        self.assertEqual((self.p.state, self.p.receipt), ("paid", "verified"))

    def test_malformed_records(self):
        for attrs in [
            dict(key=None),
            dict(transition=""),
            dict(key=" "),
            dict(key=2),
            dict(transition=None),
            dict(version=-1),
            dict(requires_review=1),
        ]:
            with self.subTest(attrs=attrs), self.assertRaises(ValueError):
                _ = self.Payment(replace(self.p.record, **attrs)).state
        with self.assertRaises(ValueError):
            _ = self.Payment(fsm.StateData("pending", requires_review=True)).state

    def test_defer_and_resolve(self):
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
