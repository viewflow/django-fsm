"""Success notifications, nested transitions and eligibility checks."""

import asyncio
from enum import Enum
import unittest

import django_fsm as fsm


class Status(str, Enum):
    NEW = "new"
    MIDDLE = "middle"
    FINAL = "final"
    LEAF = "leaf"
    DONE = "done"


class Flow:
    state = fsm.State(Status, default=Status.NEW, persistent=True)

    def __init__(self, record=None):
        self.record = record or fsm.StateData(Status.NEW)
        self.events = []
        self.reject = self.hook_error = False

    @state.getter()
    def read(self):
        return self.record

    @state.setter()
    def save(self, previous, current, transition):
        phase = "claim" if current.key is not None else "complete"
        self.events.append(phase)
        if self.reject and phase == "complete":
            raise LookupError("stale")
        self.record = current

    @state.on_success()
    def notify(self, method, source, target, **kwargs):
        self.events.append((source, target, self.record.value, self.record.key, kwargs))
        if self.hook_error:
            raise ValueError("after commit")

    @state.transition(
        source=Status.NEW, target=fsm.RETURN_VALUE(Status.DONE), permission=None
    )
    def run(self, result=Status.DONE):
        _ = self.run.key
        return result

    def condition(self):
        self.events.append("condition")
        return True

    def resolve(self):
        self.events.append("resolve")
        return Status.DONE

    @state.transition(
        source=Status.NEW,
        target=fsm.GET_STATE(resolve),
        conditions=[condition],
        permission=None,
    )
    def other(self):
        self.events.append(self.state)

    @state.transition(source=Status.NEW, target=Status.MIDDLE)
    def outer(self, abort=False, catch=False):
        try:
            self.inner(fail=catch)
        except ArithmeticError:
            pass
        if abort:
            raise LookupError

    @state.transition(source=Status.MIDDLE, target=Status.FINAL)
    def inner(self, fail=False):
        if fail:
            self.leaf()
            raise ArithmeticError

    @state.transition(source=Status.FINAL, target=Status.LEAF)
    def leaf(self):
        pass


class PersistentHooks(unittest.TestCase):
    def test_rejected_completion(self):
        p = Flow()
        p.reject = True
        with self.assertRaises(LookupError):
            p.run()
        self.assertEqual(p.events, ["claim", "complete"])
        self.assertEqual(p.record.transition, "run")

    def test_return_value(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run(result="bad")
        self.assertEqual(p.events, ["claim"])
        p.run.retry(p.record.key, result=Status.DONE)
        self.assertEqual(
            p.events[2:],
            ["complete", ("new", "done", "done", None, {"result": "done"})],
        )

    def test_callback_error_does_not_revert(self):
        p = Flow()
        p.hook_error = True
        with self.assertRaisesRegex(ValueError, "after commit"):
            p.run()
        self.assertEqual(
            (p.record.value, p.record.version, p.record.key), ("done", 2, None)
        )
        self.assertEqual(p.state, "done")

    def test_nesting(self):
        p = Flow()
        with self.assertRaises(LookupError):
            p.outer(abort=True)
        self.assertFalse(p.events)
        p.outer()
        self.assertEqual(
            p.events,
            [
                "complete",
                ("middle", "final", "final", None, {"fail": False}),
                ("new", "middle", "final", None, {}),
            ],
        )

    def test_discard_failed_subtree(self):
        p = Flow()
        p.outer(catch=True)
        self.assertEqual(
            p.events, ["complete", ("new", "middle", "middle", None, {"catch": True})]
        )

    def test_inspection(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run("bad")
        p.events.clear()
        self.assertFalse(p.run.can_proceed())
        self.assertFalse(p.other.can_proceed(False))
        self.assertFalse(fsm.can_proceed(p.other))
        self.assertFalse(asyncio.run(fsm.acan_proceed(p.other)))
        self.assertFalse(asyncio.run(fsm.ahas_transition_perm(p.other, None)))
        self.assertFalse(p.events)

    def test_available(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run("bad")
        p.events.clear()
        available = Flow.state.get_available_transitions(p, p.state, None)
        self.assertEqual([t.slug for t in available], [])
        self.assertFalse(p.events)

    def test_lookup_then_guard(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run("bad")
        p.events.clear()
        with self.assertRaises(fsm.NoTransition):
            p.inner()
        with self.assertRaisesRegex(fsm.TransitionNotAllowed, "Unfinished transition"):
            p.other()
        self.assertFalse(p.events)

    def test_get_state(self):
        p = Flow()
        p.other()
        self.assertEqual(
            p.events,
            [
                "condition",
                "resolve",
                "done",
                "complete",
                ("new", "done", "done", None, {}),
            ],
        )


class PersistentKeywordNames(unittest.TestCase):
    def test_committed_transition_does_not_fail_on_keyword_names(self):
        class Payment:
            state = fsm.State(Status, default=Status.NEW, persistent=True)

            def __init__(self):
                self.record = fsm.StateData(Status.NEW)
                self.sent = []

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(source=Status.NEW, target=Status.DONE)
            def charge(self, **params):
                self.sent.append((self.charge.key, params))

        for name in ("source", "target", "descriptor", "instance"):
            with self.subTest(name=name):
                payment = Payment()
                payment.charge(**{name: "tok_visa"})
                self.assertEqual(payment.record, fsm.StateData(Status.DONE, 2))
                self.assertEqual(len(payment.sent), 1)
