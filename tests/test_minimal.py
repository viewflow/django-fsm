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
