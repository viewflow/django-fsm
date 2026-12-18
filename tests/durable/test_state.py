"""Persistent state declaration, setters and ordinary State compatibility."""

import asyncio
from dataclasses import dataclass
import unittest

import django_fsm as fsm


class Conflict(Exception):
    pass


class PersistentStateTests(unittest.TestCase):
    def test_bound_transition_execution_flags(self):
        class Flow:
            local = fsm.State(None, default="idle")
            durable = fsm.State(None, default="idle", persistent=True)

            @durable.getter()
            def load(self):
                raise AssertionError("Inspecting a transition must not load state")

            @local.transition(source="idle")
            def run(self):
                pass

            @local.transition(source="idle")
            async def fetch(self):
                pass

            @durable.transition(source="idle")
            def charge(self):
                pass

        flow = Flow()
        self.assertFalse(flow.run.is_async)
        self.assertFalse(flow.run.is_persistent)
        self.assertTrue(flow.fetch.is_async)
        self.assertFalse(flow.fetch.is_persistent)
        self.assertFalse(flow.charge.is_async)
        self.assertTrue(flow.charge.is_persistent)

    def test_direct_set_cannot_bypass_persistence(self):
        """Direct assignment cannot bypass the conditional write."""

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


class ScalarStateTests(unittest.TestCase):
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

    def test_no_persistent_members_on_scalar(self):
        class Plain:
            state = fsm.State(None, default=0)

            @state.transition(source=0)
            def run(self):
                pass

        for member in ("step", "retry", "reconcile", "defer", "payload", "key"):
            self.assertFalse(hasattr(Plain().run, member))
