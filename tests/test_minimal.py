"""#308 v8. One external effect per persistent transition."""

import inspect
from enum import Enum
import unittest

from django_fsm import (
    State,
    StateData,
    RecoveryConflict,
    RecoveryRequired,
    TransitionConditionsUnmet,
)


class Status(Enum):
    PENDING = 1
    PAID = 2


class Payment:
    state = State(Status, default=Status.PENDING)
    amount = 1250
    allowed = True
    reject = False

    def __init__(self, record=None):
        self.record = record or StateData(Status.PENDING)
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


def lost(key, value):
    raise TimeoutError


class MinimalTests(unittest.TestCase):
    def test_api(self):
        self.assertFalse(hasattr(Payment().charge, "step"))
        self.assertFalse(hasattr(StateData(0), "journal"))
        for arg in ("steps", "revision", "payload", "result"):
            self.assertNotIn(arg, inspect.signature(State.transition).parameters)

    def test_retry_requires_authorization(self):
        p = Payment()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        with self.assertRaises(RecoveryRequired):
            p.charge(self.fail)
        p.allowed = False
        with self.assertRaises(TransitionConditionsUnmet):
            p.charge.retry(key, self.fail)
        self.assertEqual(len(p.writes), 1)
        p.receipt = "confirmed"
        p.charge.reconcile(key)
        self.assertEqual(p.state, Status.PAID)
        self.assertEqual(len(p.writes), 2)
        p.charge.retry(key, self.fail)
        self.assertEqual(len(p.writes), 2)

    def test_stale_identity_on_new_cycle(self):
        from tests.test_persistence import make_flow

        p = make_flow()()
        key = p.run()
        p.reset()
        with self.assertRaises(RecoveryConflict):
            p.run.retry(key)
        self.assertNotEqual(key, p.run())

    def test_no_persistent_members_on_scalar(self):
        class Plain:
            state = State(None, default=0)

            @state.transition(source=0)
            def run(self):
                pass

        for member in ("step", "retry", "reconcile", "defer", "payload", "key"):
            self.assertFalse(hasattr(Plain().run, member))
