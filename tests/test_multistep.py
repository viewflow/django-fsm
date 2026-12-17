"""#311 v3 public checks for ordered effect recovery."""

from dataclasses import asdict
from decimal import Decimal
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from tests.test_minimal import checkpoints

import django_fsm as fsm


def flow_type(steps=("charge", "notify"), revision=1):
    class Payment:
        state = fsm.State(None, default="pending")
        amount = 1250
        receipt = None
        stop = False
        skip = False
        destination = "alice"

        def __init__(self, saved=None):
            self.record = saved or fsm.StateData("pending")
            self.writes = []

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def store(self, record):
            self.record = record

        @state.persist()
        def persist(self, write):
            self.writes.append(json.loads(json.dumps(asdict(self.record))))

        @state.transition(
            source="pending",
            target="paid",
            revision=revision,
        )
        def charge(self, provider, notify):
            receipt = self.charge.step(steps[0], provider, self.amount)
            if self.stop:
                raise InterruptedError
            if not self.skip:
                self.charge.step(steps[1], notify, receipt, recipient=self.destination)
            return receipt

    return Payment


class StepTests(unittest.TestCase):
    def setUp(self):
        self.assertNotIn("steps", inspect.signature(fsm.State.transition).parameters)
        self.Payment = flow_type()
        self.p = self.Payment()
        self.calls = []

    def provider(self, idempotency_key, amount):
        self.calls.append(("charge", amount, idempotency_key))
        return {"id": "r1"}

    def notify(self, idempotency_key, receipt, recipient):
        self.calls.append(("notify", receipt["id"], idempotency_key))

    def reload(self, cls=None):
        return (cls or self.Payment)(fsm.StateData(**self.p.writes[-1]))

    def interrupt(self):
        self.p.stop = True
        with self.assertRaises(InterruptedError):
            self.p.charge(self.provider, self.fail)
        return self.p.record.key

    def test_ac1_ac5_replay(self):
        key = self.interrupt()
        self.assertEqual(self.p.record.value, "pending")
        self.assertEqual(checkpoints(self.p.record), {"charge": {"id": "r1"}})
        fresh = self.reload()
        with self.assertRaises(fsm.RecoveryRequired):
            fresh.charge(self.fail, self.fail)
        self.assertEqual(fresh.charge.retry(key, self.fail, self.notify), {"id": "r1"})
        self.assertEqual(fresh.charge.retry(key, self.fail, self.fail), {"id": "r1"})
        self.assertEqual(fresh.state, "paid")
        self.assertEqual(self.calls[0], ("charge", 1250, key))
        self.assertNotEqual(self.calls[1][2], key)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(r["value"] == "pending" for r in fresh.writes[:-1]))

    def test_ac2_ac5_second_response_lost(self):
        def lost(*args, **kw):
            self.notify(*args, **kw)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.p.charge(self.provider, lost)
        key = self.p.record.key
        changed = self.reload()
        changed.destination = "bob"
        with self.assertRaises(fsm.RecoveryConflict):
            changed.charge.retry(key, self.fail, self.fail)
        self.reload().charge.retry(key, self.fail, self.notify)
        self.assertEqual(self.calls[1], self.calls[2])
        self.assertNotEqual(self.calls[1][2], key)

    def test_ac3_ac4_compatibility(self):
        key = self.interrupt()
        for cls in (flow_type(revision=2), flow_type(("notify", "charge"))):
            fresh = self.reload(cls)
            with self.assertRaises(fsm.RecoveryConflict):
                fresh.charge.retry(key, self.fail, self.fail)
            self.assertEqual(fresh.writes, [])
        skip = self.reload()

        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            skip.charge.retry(key, self.fail, lost)
        skip.skip = True
        with self.assertRaises(fsm.RecoveryConflict):
            skip.charge.retry(key, self.fail, self.fail)
        self.assertEqual(skip.state, "pending")

    def test_ac4_configuration(self):
        for revision in (True, 0, -1, "1"):
            with self.assertRaises(ValueError):
                flow_type(revision=revision)
        for names in (("", "x"), ("x", "x")):
            with self.assertRaises(ValueError):
                flow_type(names)().charge(self.provider, self.notify)

    def test_ac6_invalid_input(self):
        self.p.destination = Decimal("1")
        with self.assertRaises(TypeError):
            self.p.charge(self.provider, self.fail)
        self.assertEqual(self.p.state, "pending")
        self.assertEqual(len(self.calls), 1)

    def test_ac6_invalid_result(self):
        def invalid(*args, **kw):
            self.provider(*args, **kw)
            return Decimal("1")

        with self.assertRaises(TypeError):
            self.p.charge(invalid, self.fail)
        self.assertTrue(self.p.record.key)
        self.assertEqual(checkpoints(self.p.record), {})
        self.assertEqual(len(self.calls), 1)

    def test_ac6_snapshot_isolation(self):
        def mutate(key, receipt, **kwargs):
            receipt.clear()
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.p.charge(self.provider, mutate)
        self.assertEqual(checkpoints(self.p.record)["charge"], {"id": "r1"})

    def test_ac7_verified_step(self):
        def lost(*args, **kw):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.p.charge(lost, self.fail)
        key = self.p.record.key
        fresh = self.reload()
        with self.assertRaises(TypeError):
            fresh.charge.reconcile(key, {"id": "r1"})
        for k, name in [(key, "notify"), ("wrong", "charge")]:
            with self.assertRaises(fsm.RecoveryConflict):
                fresh.charge.reconcile(k, name, {"id": "r1"})
        fresh.charge.reconcile(key, "charge", {"id": "r1"})
        self.assertEqual(fresh.state, "pending")
        with self.assertRaises(fsm.RecoveryConflict):
            fresh.charge.reconcile(key, "charge", {"id": "other"})
        fresh.charge.retry(key, self.fail, self.notify)
        self.assertEqual(fresh.state, "paid")
        self.assertEqual(len(self.calls), 1)


class ExampleTests(unittest.TestCase):
    def test_ac8_restart(self):
        root = Path(__file__).resolve().parents[1]
        example = root / "examples/multistep_payment.py"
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
