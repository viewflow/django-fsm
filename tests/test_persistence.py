"""Public acceptance checks for #310 v6, runnable without Django."""

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
import unittest
from tests.test_minimal import checkpoints
from uuid import UUID

import django_fsm as fsm


class Conflict(Exception):
    pass


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(fsm, "StateData"), "AC7: missing django_fsm.StateData")
        self.assertTrue(hasattr(fsm.State, "persist"), "AC9: missing State.persist")
        self.flow = make_flow()

    def test_claim_checkpoint_complete(self):
        # AC4–6, AC9–10, AC13
        p = self.flow()
        self.assertTrue(p.run.can_proceed())
        key = p.run()
        UUID(key)
        self.assertEqual([r.version for _, r in p.writes], [1, 2, 3])
        self.assertEqual([w.previous.version for w in p.context], [0, 1, 2])
        claim, step, end = [r for _, r in p.writes]
        self.assertEqual(
            (claim.value, claim.transition, claim.key), ("idle", "run", key)
        )
        self.assertEqual((p.writes[1][0], step.value), ("running", "idle"))
        self.assertEqual(checkpoints(claim), {})
        self.assertEqual(checkpoints(step), {"effect": None})
        self.assertEqual((end.value, end.version, end.key), ("running", 3, None))
        self.assertEqual(p.state, "running")
        with self.assertRaises(fsm.NoTransition):
            p.run()
        self.assertEqual(len(p.writes), 3)

    def test_reload_resume_and_clear(self):
        # AC4, AC11, AC13–14
        first = self.flow()
        with self.assertRaises(ValueError):
            first.run(fail=True)
        self.assertEqual(first.state, "idle")
        retry = self.flow(first.record)
        self.assertFalse(retry.run.can_proceed())
        with self.assertRaises(fsm.TransitionNotAllowed):
            retry.other()
        self.assertFalse(retry.writes)
        self.assertEqual(retry.run.retry(first.record.key), first.record.key)
        self.assertEqual(first.effects, [first.record.key])
        self.assertFalse(retry.effects)
        retry.reset()
        with self.assertRaises(fsm.RecoveryConflict):
            retry.run.retry(first.record.key)
        self.assertNotEqual(retry.run(), first.record.key)

    def test_conflict_at_each_boundary(self):
        # AC1–2, AC10–11
        for version in (1, 2, 3):
            with self.subTest(version=version):
                p = self.flow()
                p.reject = version
                with self.assertRaises(Conflict):
                    p.run()
                self.assertEqual(p.state, "idle")
                self.assertEqual(p.record.version, version - 1)
                self.assertEqual(len(p.effects), int(version > 1))
                self.assertEqual(bool(checkpoints(p.record)), version == 3)
                with self.assertRaises(RuntimeError):
                    p.run.step("no", self.fail)

    def test_nested(self):
        # AC12
        for fail in (True, False):
            p = self.flow()
            key = p.run(nested=True, fail_inner=fail)
            self.assertEqual(p.inner_key, key)
            self.assertEqual(p.state, "running" if fail else "inside")
            self.assertEqual(len(p.writes), 3)
            self.assertEqual(p.writes[1][1].value, "idle")
            self.assertEqual(p.writes[1][0], "inside")

    def test_validation_and_access(self):
        # AC13–14
        p = self.flow()
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.blocked()
        with self.assertRaises(RuntimeError):
            p.run.step("no", self.fail)
        with self.assertRaises(RuntimeError):
            p.run.step("bad", lambda: self.fail())
        with self.assertRaises(TypeError):
            asyncio.run(p.async_call())
        self.assertFalse(p.writes)

    def test_in_memory_and_subclass(self):
        # AC7–8
        class Record(fsm.StateData):
            pass

        class Job:
            state = fsm.State(None, default=0)

            @state.persist()
            def save(self, write):
                pass

            @state.getter()
            def get(self):
                return getattr(self, "record", Record(0))

            @state.setter()
            def put(self, record):
                self.record = record

            @state.transition(source=0, target=1)
            def start(self):
                return self.start.step("start", lambda key: key)

        a, b = Job(), Job()
        key = a.start()
        self.assertEqual(b.state, 0)
        self.assertNotEqual(key, b.start())
        self.assertEqual(a.state, 1)


class IntegrationTests(unittest.TestCase):
    def test_scalar_compatibility(self):
        # AC5, AC7
        @dataclass(frozen=True)
        class Value:
            name: str

        class Job:
            state = fsm.State(Value, default=Value("ready"))

            @state.getter()
            def read(self):
                return getattr(self, "slot", None)

            @state.setter()
            def write(self, value):
                self.slot = value

            @state.transition(source=Value("ready"), target=Value("done"))
            def finish(self):
                pass

        job = Job()
        job.finish()
        self.assertEqual(job.slot, Value("done"))

    def test_restart_example(self):
        # AC1–3
        root = Path(__file__).resolve().parents[1]
        self.assertTrue(
            (root / "examples/durable_payment.py").is_file(), "AC3: missing example"
        )
        result = subprocess.run(
            [sys.executable, "-S", "examples/durable_payment.py"],
            cwd=root,
            env=dict(os.environ, PYTHONPATH=str(root)),
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "calls=2 charges=1 receipts=1")


def make_flow():
    class Job:
        state = fsm.State(None, default="idle")
        reject = None

        def __init__(self, record=None):
            self.record = record or fsm.StateData("idle")
            self.writes = []
            self.context = []
            self.effects = []

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def write(self, record):
            self.record = record

        @state.persist()
        def persist(self, write):
            if self.record.version == self.reject:
                raise Conflict
            self.context.append(write)
            self.writes.append((self.state, self.record))

        @state.transition(source="idle", target="running")
        def run(self, fail=False, nested=False, fail_inner=False):
            if nested:
                try:
                    self.inner(fail_inner)
                except ValueError:
                    pass
            else:
                self.run.step("effect", self.effects.append)
            if fail:
                raise ValueError
            return self.record.key

        @state.transition(source="running", target="inside")
        def inner(self, fail):
            self.inner.step("effect", self.effects.append)
            self.inner_key = self.record.key
            if fail:
                raise ValueError

        @state.transition(source="running", target="idle")
        def reset(self):
            pass

        @state.transition(source="idle", target="other")
        def other(self):
            raise AssertionError

        @state.transition(source="idle", conditions=[lambda obj: False])
        def blocked(self):
            raise AssertionError

        @state.transition(source="idle")
        async def async_call(self):
            raise AssertionError

    return Job
