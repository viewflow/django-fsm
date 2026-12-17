"""#308 v4. The same transition grows a second effect without a second protocol."""

from decimal import Decimal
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
        revision=1,
        conditions=[lambda obj: obj.allowed and obj.state == Status.PENDING],
    )
    def charge(self, provider, notify=None):
        self.receipt = self.charge.step("charge", provider, self.amount)
        if notify is not None:
            self.charge.step("notify", notify, self.receipt)
        return self.receipt


def lost(key, value):
    raise TimeoutError


class MinimalTests(unittest.TestCase):
    def interrupted(self, second=False):
        p = Payment()
        with self.assertRaises(TimeoutError):
            if second:
                p.charge(lambda key, amount: "ok", lost)
            else:
                p.charge(lost)
        return Payment(p.record), p.record.key

    def test_expired_after_last_effect(self):
        p, key = self.interrupted(True)
        p.allowed = False
        p.charge.reconcile(key, "notify", None)
        self.assertEqual(p.charge.retry(key, self.fail, self.fail), "ok")
        self.assertEqual(p.state, Status.PAID)

    def test_expired_before_new_effect(self):
        p, key = self.interrupted()
        p.charge.reconcile(key, "charge", "ok")
        p.allowed = False
        with self.assertRaises(TransitionConditionsUnmet):
            p.charge.retry(key, self.fail, self.fail)
        self.assertEqual(p.state, Status.PENDING)

    def test_adapter_preflight(self):
        p = Payment()
        with self.assertRaises(TypeError):
            p.charge(lambda amount: None)
        self.assertFalse(p.writes)
        self.assertEqual(p.charge(lambda request_id, amount: amount), 1250)

    def test_result_types(self):
        p = Payment()
        with self.assertRaises(TypeError):
            p.charge(lambda key, amount: Decimal(1))
        with self.assertRaises(TypeError):
            p.charge.reconcile(p.record.key, "charge", Decimal(1))
        with self.assertRaises(RecoveryRequired):
            p.charge(self.fail)

    def test_duplicate_confirmation(self):
        p, key = self.interrupted()
        p.charge.reconcile(key, "charge", True)
        p.charge.reconcile(key, "charge", True)
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key, "charge", 1)
        self.assertEqual(len(p.writes), 1)

    def test_completed_replay(self):
        p, key = self.interrupted()
        p.charge.retry(key, lambda request_id, amount: "ok")
        count = len(p.writes)
        self.assertEqual(p.charge.retry(key, self.fail), "ok")
        p.amount += 1
        with self.assertRaises(RecoveryConflict):
            p.charge.retry(key, self.fail)
        self.assertEqual(len(p.writes), count)

    def test_replay_cannot_add_to_completed_history(self):
        p, key = self.interrupted()
        p.charge.retry(key, lambda key, amount: "ok")
        count = len(p.writes)
        with self.assertRaises(RecoveryConflict):
            p.charge.retry(key, self.fail, lambda *args: self.fail())
        self.assertEqual(len(p.writes), count)

    def test_retry_can_extend_recorded_prefix(self):
        p, key = self.interrupted()
        p.charge.reconcile(key, "charge", "receipt")
        calls = []

        def deliver(request_id, receipt):
            calls.append((request_id, receipt))

        p.charge.retry(key, self.fail, deliver)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0][0], key)
        self.assertEqual(calls[0][1], "receipt")

    def test_no_nested_effect_before_checkpoint(self):
        p = Payment()

        def provider(key, amount):
            p.charge.step("overlap", lambda key: self.fail())

        with self.assertRaises(RecoveryConflict):
            p.charge(provider)
        self.assertEqual(len(p.writes), 1)
        self.assertTrue(p.record.key)

    def test_no_persistent_members_on_scalar(self):
        class Plain:
            state = State(None, default=0)

            @state.transition(source=0)
            def run(self):
                pass

        for member in ("step", "retry", "reconcile", "defer", "payload", "key"):
            self.assertFalse(hasattr(Plain().run, member))


def checkpoints(record):
    return {
        entry["name"]: entry["result"]
        for entry in record.journal.get("steps", [])
        if "result" in entry
    }


class NestedReplayTests(unittest.TestCase):
    def test_completed_nested_replay(self):
        class Flow:
            state = State(None, default="pending")
            allowed = True

            @state.persist()
            def save(self, write):
                self.events.append(write.phase)
                self.key = write.previous.key

            @state.on_success()
            def success(self, *args):
                self.events.append("success")

            @state.transition(source="pending", target="running")
            def run(self, provider, amount):
                return self.state, self.inner(provider, amount)

            @state.transition(
                source="running", target="done", conditions=[lambda p: p.allowed]
            )
            def inner(self, provider, amount):
                return self.state, self.inner.step("charge", provider, amount)

        flow = Flow()
        flow.events = []
        expected = ("running", ("done", 10))
        self.assertEqual(flow.run(lambda key, amount: amount, 10), expected)
        flow.allowed = False
        flow.events.clear()
        self.assertEqual(flow.run.retry(flow.key, self.fail, 10), expected)
        with self.assertRaises(RecoveryConflict):
            flow.run.retry(flow.key, self.fail, 11)
        self.assertEqual(flow.state, "done")
        self.assertEqual(flow.events, [])
