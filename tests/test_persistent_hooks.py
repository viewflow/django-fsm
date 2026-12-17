"""StateData success, eligibility and ownership regressions (#310 v8)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest

import django_fsm as fsm


class Flow:
    state = fsm.State(None, default="new")

    def __init__(self, record=None):
        self.record = record or fsm.StateData("new")
        self.events = []
        self.reject = self.hook_error = False

    @state.getter()
    def read(self):
        return self.record

    @state.setter()
    def update(self, record):
        self.record = record

    @state.persist()
    def save(self, write):
        phase = write.phase
        self.events.append(phase)
        if self.reject and phase == "complete":
            raise LookupError("stale")

    @state.on_success()
    def notify(self, method, source, target, **kwargs):
        self.events.append((source, target, self.record.value, self.record.key, kwargs))
        if self.hook_error:
            raise ValueError("after commit")

    @state.transition(source="new", target=fsm.RETURN_VALUE("done"), permission=None)
    def run(self, result="done"):
        self.run.step("x", lambda key: None)
        return result

    def condition(self):
        self.events.append("condition")
        return True

    def resolve(self):
        self.events.append("resolve")
        return "done"

    @state.transition(
        source="new",
        target=fsm.GET_STATE(resolve),
        conditions=[condition],
        permission=None,
    )
    def other(self):
        self.events.append(self.state)

    @state.transition(source="new", target="middle")
    def outer(self, abort=False, catch=False):
        try:
            self.inner(fail=catch)
        except ArithmeticError:
            pass
        if abort:
            raise LookupError

    @state.transition(source="middle", target="final")
    def inner(self, fail=False):
        if fail:
            self.leaf()
            raise ArithmeticError

    @state.transition(source="final", target="leaf")
    def leaf(self):
        pass


class PersistentHooks(unittest.TestCase):
    def test_ac17_rejected_completion(self):
        p = Flow()
        p.reject = True
        with self.assertRaises(LookupError):
            p.run()
        self.assertEqual(p.events, ["claim", "checkpoint", "complete"])
        self.assertEqual(p.record.transition, "run")

    def test_ac17_return_value(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run(result="bad")
        self.assertEqual(p.events, ["claim", "checkpoint"])
        p.run.retry(p.record.key, result="done")
        self.assertEqual(
            p.events[2:],
            ["complete", ("new", "done", "done", None, {"result": "done"})],
        )

    def test_ac17_callback_error_does_not_revert(self):
        p = Flow()
        p.hook_error = True
        with self.assertRaisesRegex(ValueError, "after commit"):
            p.run()
        self.assertEqual(
            (p.record.value, p.record.version, p.record.key), ("done", 3, None)
        )
        self.assertEqual(p.state, "done")

    def test_ac17_nesting(self):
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

    def test_ac17_discard_failed_subtree(self):
        p = Flow()
        p.outer(catch=True)
        self.assertEqual(
            p.events, ["complete", ("new", "middle", "middle", None, {"catch": True})]
        )

    def test_ac18_inspection(self):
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

    def test_ac18_available(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run("bad")
        p.events.clear()
        available = Flow.state.get_available_transitions(p, p.state, None)
        self.assertEqual([t.slug for t in available], [])
        self.assertFalse(p.events)

    def test_ac18_lookup_then_guard(self):
        p = Flow()
        with self.assertRaises(fsm.InvalidTargetState):
            p.run("bad")
        p.events.clear()
        with self.assertRaises(fsm.NoTransition):
            p.inner()
        with self.assertRaisesRegex(fsm.TransitionNotAllowed, "Unfinished transition"):
            p.other()
        self.assertFalse(p.events)

    def test_ac17_get_state(self):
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

    def test_ac19_thread_ownership(self):
        entered, release = Event(), Event()

        class Worker:
            state = fsm.State(None, default=0)

            @state.persist()
            def save(self, write):
                pass

            @state.transition(source=0)
            def work(self, pause=False):
                if pause:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError
                return self.work.step("id", lambda key: key)

        one, two = Worker(), Worker()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(one.work, True)
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(RuntimeError):
                    one.work()
                other = pool.submit(two.work).result(timeout=3)
            finally:
                release.set()
            self.assertNotEqual(first.result(), other)
        self.assertTrue(one.work.can_proceed())
