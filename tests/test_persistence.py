"""Record storage, conditional claims and local transitions."""

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
import unittest
from uuid import UUID

import django_fsm as fsm


class Conflict(Exception):
    pass


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(fsm, "StateData"), "AC7: missing django_fsm.StateData")
        self.assertFalse(hasattr(fsm.State, "persist"))
        self.flow = make_flow()

    def test_claim_complete(self):
        p = self.flow()
        self.assertTrue(p.run.can_proceed())
        key = p.run()
        UUID(key)
        self.assertEqual([r.version for _, r in p.writes], [1, 2])
        self.assertEqual([previous.version for previous in p.context], [0, 1])
        claim, end = [r for _, r in p.writes]
        self.assertEqual(
            (claim.value, claim.transition, claim.key), ("idle", "run", key)
        )
        self.assertEqual((p.writes[0][0], claim.value), ("running", "idle"))
        self.assertEqual((end.value, end.version, end.key), ("running", 2, None))
        self.assertEqual(p.state, "running")
        with self.assertRaises(fsm.NoTransition):
            p.run()
        self.assertEqual(len(p.writes), 2)

    def test_reload_resume_and_clear(self):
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
        self.assertEqual(retry.effects, [first.record.key])
        retry.reset()
        with self.assertRaises(fsm.RecoveryConflict):
            retry.run.retry(first.record.key)
        self.assertNotEqual(retry.run(), first.record.key)

    def test_conflict_at_each_boundary(self):
        for version in (1, 2):
            with self.subTest(version=version):
                p = self.flow()
                p.reject = version
                with self.assertRaises(Conflict):
                    p.run()
                self.assertEqual(p.state, "idle")
                self.assertEqual(p.record.version, version - 1)
                self.assertEqual(len(p.effects), int(version > 1))
                self.assertEqual(bool(p.record.key), version == 2)
                with self.assertRaises(RuntimeError):
                    _ = p.run.key

    def test_nested_local_transitions(self):
        for fail in (True, False):
            p = self.flow()
            p.run(nested=True, fail_inner=fail)
            self.assertEqual(p.state, "running" if fail else "inside")
            self.assertEqual(len(p.writes), 1)
            self.assertIsNone(p.record.key)

    def test_validation_and_access(self):
        p = self.flow()
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.blocked()
        with self.assertRaises(RuntimeError):
            _ = p.run.key
        self.assertFalse(hasattr(p.run, "step"))
        self.assertFalse(p.writes)

    def test_direct_set_cannot_bypass_persistence(self):
        """A direct State.set skips the persist hook and the conditional write."""

        class Payment:
            state = fsm.State(None, default="pending", persistent=True)

            def __init__(self):
                self.record = fsm.StateData("pending")
                self.saved = []

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.saved.append(current)
                self.record = current

            @state.transition(source="pending", target="paid")
            def charge(self, provider):
                provider(self.charge.key)

        def lost(key):
            raise TimeoutError

        fresh = Payment()
        Payment.state.set(fresh, "pending")  # admin writes the current value back
        self.assertEqual(fresh.record, fsm.StateData("pending"))
        with self.assertRaises(fsm.TransitionNotAllowed):
            Payment.state.set(fresh, "paid")
        self.assertEqual(fresh.record, fsm.StateData("pending"))

        p = Payment()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        claimed, key = p.record, p.record.key
        for value in ("paid", "pending"):
            with self.subTest(value=value):
                with self.assertRaises(fsm.RecoveryRequired):
                    Payment.state.set(p, value)
                self.assertEqual(p.record, claimed)
        p.charge.reconcile(key)
        self.assertEqual(p.state, "paid")
        self.assertIsNone(p.record.key)
        self.assertEqual(len(p.saved), 2)

    def test_async_transition_rejected_at_declaration(self):
        state = fsm.State(None, default="idle", persistent=True)

        async def charge(self):
            pass

        with self.assertRaises(TypeError):
            state.transition(source="idle", target="paid")(charge)
        with self.assertRaises(TypeError):
            state.super()(charge)
        with self.assertRaises(TypeError):
            state.setter()(charge)

    def test_missing_setter_rejected_before_body(self):
        class Missing:
            state = fsm.State(None, default="idle", persistent=True)

            @state.transition(source="idle", target="done")
            def run(self):
                raise AssertionError("body ran without a setter")

        with self.assertRaisesRegex(TypeError, "setter"):
            Missing().run()

    def test_async_transition_on_plain_state_still_works(self):
        class Job:
            state = fsm.State(None, default="idle")

            @state.transition(source="idle", target="done")
            async def finish(self):
                pass

        job = Job()
        self.assertTrue(job.finish.can_proceed())
        asyncio.run(job.finish())
        self.assertEqual(job.state, "done")

    def test_persistent_setter_publishes_only_after_success(self):
        class Payment:
            state = fsm.State(None, default="pending", persistent=True)
            record = fsm.StateData("pending")
            reject = 1

            @state.getter()
            def load(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                writes.append((self.record, previous, current, transition))
                if current.version == self.reject:
                    raise Conflict
                self.record = current

            @state.transition(source="pending", target="paid")
            def charge(self):
                sent.append(self.charge.key)

        writes, sent = [], []
        p = Payment()
        Payment.state.set(p, "pending")
        self.assertEqual(writes, [])
        with self.assertRaises(Conflict):
            p.charge()
        self.assertEqual(sent, [])
        self.assertEqual(p.record, fsm.StateData("pending"))
        p.reject = 2
        with self.assertRaises(Conflict):
            p.charge()
        self.assertEqual(sent, [p.record.key])
        self.assertEqual(p.record.version, 1)
        p.reject = None
        p.charge.retry(sent[0])
        self.assertEqual(sent, [sent[0], sent[0]])
        self.assertEqual(p.record, fsm.StateData("paid", version=3))
        self.assertEqual(p.state, "paid")
        self.assertFalse(hasattr(p, Payment.state.propname))
        for loaded, previous, current, transition in writes:
            self.assertEqual(loaded, previous)
            self.assertEqual(current.version, previous.version + 1)
            self.assertEqual(transition, "charge")

    def test_in_memory_and_subclass(self):
        class Record(fsm.StateData):
            pass

        class Job:
            state = fsm.State(None, default=0, persistent=True)

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.getter()
            def get(self):
                return getattr(self, "record", Record(0))

            @state.transition(source=0, target=1)
            def start(self):
                return self.start.key

        a, b = Job(), Job()
        key = a.start()
        self.assertEqual(b.state, 0)
        self.assertNotEqual(key, b.start())
        self.assertEqual(a.state, 1)


class IntegrationTests(unittest.TestCase):
    def test_scalar_compatibility(self):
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
        state = fsm.State(None, default="idle", persistent=True)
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
        def persist(self, previous, current, transition):
            if current.version == self.reject:
                raise Conflict
            self.context.append(previous)
            self.writes.append((self.state, current))
            self.record = current

        @state.transition(source="idle", target="running")
        def run(self, fail=False, nested=False, fail_inner=False):
            if nested:
                try:
                    self.inner(fail_inner)
                except ValueError:
                    pass
            else:
                self.effects.append(self.run.key)
            if fail:
                raise ValueError
            return self.record.key

        @state.transition(source="running", target="inside")
        def inner(self, fail):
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

    return Job


class Job:
    state = fsm.State(None, default=0, persistent=True)

    def __init__(self, record=None):
        self.record = record
        self.saved = []
        self.effects = []

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def persist(self, previous, current, transition):
        self.saved.append(current)
        self.record = current

    @state.transition(source=0)
    def simple(self, fail=False):
        if fail:
            raise ValueError
        return len(self.saved)

    @state.transition(source=0, target=1)
    def keyed(self):
        count = len(self.saved)
        key = self.keyed.key
        return count, key, self.record.key, len(self.saved)

    @state.transition(source=0, target=1)
    def outer(self):
        self.inner()

    @state.transition(source=1, target=2)
    def inner(self):
        self.effects.append(self.inner.key)


class ObservedJob(Job):
    state = fsm.State(None, default=0, persistent=True)

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def persist(self, previous, current, transition):
        self.saved.append((previous, current, transition))
        self.record = current

    @state.transition(source=0, target=1)
    def work(self):
        return self.work.key


class LazyClaimTests(unittest.TestCase):
    def test_pure_success_and_failure(self):
        p = Job()
        with self.assertRaises(ValueError):
            p.simple(fail=True)
        self.assertEqual(p.saved, [])
        self.assertEqual(p.simple(), 0)
        self.assertEqual(p.saved, [fsm.StateData(0, version=1)])

    def test_first_access_only(self):
        p = Job()
        before, first, second, after = p.keyed()
        self.assertEqual((before, after, len(p.saved)), (0, 1, 2))
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_retry_claim_before_effect(self):
        p = Job()
        p.keyed()
        claim = p.saved[0]
        fresh = Job(claim)
        self.assertEqual(fresh.keyed.retry(claim.key), (0, claim.key, claim.key, 1))
        self.assertEqual([r.version for r in fresh.saved], [2, 3])

    def test_nested_key_is_rejected_before_effect(self):
        p = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            p.outer()
        self.assertEqual(p.effects, [])
        self.assertEqual(p.saved, [])

    def test_previous_current_and_transition(self):
        p = ObservedJob(fsm.StateData(0))
        key = p.work()
        claim = fsm.StateData(0, version=1, key=key, transition="work")
        done = fsm.StateData(1, version=2)
        self.assertEqual(
            p.saved, [(fsm.StateData(0), claim, "work"), (claim, done, "work")]
        )
        self.assertEqual(p.record, done)

    def test_key_cannot_be_read_from_a_different_method(self):
        class Flow(Job):
            @Job.state.transition(source=0, target=1)
            def wrong(self):
                return self.keyed.key

        p = Flow()
        with self.assertRaises(RuntimeError):
            p.wrong()
        self.assertFalse(p.saved)
