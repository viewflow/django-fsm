"""Resolving uncertain payments with verified outcomes and local transitions."""

import unittest

from django_fsm import (
    State,
    StateData,
    TransitionNotAllowed,
    InvalidTargetState,
    RecoveryConflict,
    TransitionConditionsUnmet,
)

from .payment import Status


class Declined(Exception):
    pass


def payment_type(target=Status.PAID):
    class Payment:
        state = State(Status, default=Status.PENDING, persistent=True)
        amount = 1250

        def __init__(self, value=Status.PENDING):
            self.record = StateData(value)
            self.receipt = None
            self.events = []
            self.allow_failure = True
            self.reject = False

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def save(self, previous, current, transition):
            if self.reject:
                raise LookupError("stale")
            self.events.append(
                (
                    "claim" if current.key is not None else "complete",
                    transition,
                    current.value,
                    current.key,
                )
            )
            self.record = current

        @state.on_success()
        def notify(self, method, source, target):
            self.events.append(("success", source, target))

        @state.transition(source=Status.PENDING, target=target)
        def charge(self, provider):
            result = provider(self.charge.key, self.amount)
            if result != "declined":
                self.receipt = result
                return Status.PAID
            if target == Status.PAID:
                raise Declined
            return Status.FAILED

        @state.transition(
            source=Status.PENDING,
            target=Status.FAILED,
            conditions=[lambda p: p.allow_failure],
        )
        def fail(self):
            self.events.append("fail")

        @state.transition(source=Status.PENDING, target=Status.CANCELLED)
        def other_effect(self):
            _ = self.other_effect.key

    return Payment


def declined(key, amount):
    return "declined"  # a final answer, no money moved


def lost(key, amount):
    raise TimeoutError


class VerifiedOutcomes(unittest.TestCase):
    def test_final_decline_can_leave_pending(self):
        payment = payment_type()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        with self.assertRaises(TransitionNotAllowed):
            payment.fail()  # blocked while the claim is active, as intended
        payment.events.clear()
        payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, self.fail)
        self.assertEqual(
            payment.events,
            [
                "fail",
                ("complete", "fail", "failed", None),
                ("success", "pending", "failed"),
            ],
        )
        self.assertEqual(payment.state, "failed")
        self.assertIsNone(payment.record.key)

    def test_return_value_target_can_be_reconciled(self):
        payment = payment_type(State.RETURN_VALUE(Status.PAID, Status.FAILED))()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        payment.receipt = "r1"  # the operator verified the charge
        payment.charge.reconcile(payment.record.key, Status.PAID)
        self.assertEqual(payment.state, "paid")
        self.assertIsNone(payment.record.key)

    def test_failed_resolution_never_unlocks_pending(self):
        p = payment_type()()
        with self.assertRaises(Declined):
            p.charge(declined)
        key = p.record.key
        before = p.record
        p.allow_failure = False
        with self.assertRaises(TransitionConditionsUnmet):
            p.charge.reconcile(key, via=p.fail)
        p.allow_failure = True
        p.reject = True
        with self.assertRaises(LookupError):
            p.charge.reconcile(key, via=p.fail)
        self.assertEqual(p.record, before)
        self.assertEqual(p.state, "pending")
        self.assertFalse(p.charge.can_proceed())
        p.reject = False
        p.charge.reconcile(key, via=p.fail)
        self.assertIsNone(p.record.key)
        self.assertEqual(p.state, "failed")

    def test_fixed_target_cannot_be_overridden(self):
        p = payment_type()()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        for params in (
            dict(target=Status.FAILED),
            dict(via=p.charge),
            dict(via=payment_type()().fail),
            dict(via=p.fail, target=Status.FAILED),
            dict(via=p.other_effect),
        ):
            with self.subTest(params=params), self.assertRaises(TransitionNotAllowed):
                p.charge.reconcile(key, **params)
            self.assertEqual(p.record.key, key)
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile("wrong", via=p.fail)
        self.assertEqual(p.events, [("claim", "charge", "pending", key)])

    def test_return_value_checks_the_declared_targets(self):
        p = payment_type(State.RETURN_VALUE(Status.PAID, Status.FAILED))()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key)
        with self.assertRaises(InvalidTargetState):
            p.charge.reconcile(key, Status.CANCELLED)
        self.assertEqual(p.record.key, key)
        p.charge.reconcile(key, Status.FAILED)
        self.assertEqual(p.state, "failed")
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key, Status.PAID)


class RetryTests(unittest.TestCase):
    def test_active_claim_survives_a_failed_retry(self):
        payment = payment_type()()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        key = payment.record.key
        with self.assertRaises(TimeoutError):
            payment.charge.retry(key, lost)
        self.assertEqual(payment.record.transition, "charge")
        self.assertEqual(payment.record.key, key)

    def test_completed_retry_with_str_enum_value(self):
        payment = payment_type()(Status.PENDING)
        payment.charge(lambda key, amount: "r1")
        key = payment.events[0][-1]
        self.assertTrue(key)
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, lost)
        self.assertEqual(payment.state, "paid")


def redeclared_payment(fail_body=None):
    class Base:
        state = State(Status, default=Status.PENDING, persistent=True)

        def __init__(self):
            self.record = StateData(Status.PENDING)
            self.calls = []

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def save(self, previous, current, transition):
            self.record = current

        @state.transition(source=[Status.PENDING, Status.FAILED], target=Status.PAID)
        def charge(self, provider=None):
            self.calls.append("base charge")

        @state.transition(source=Status.PENDING, target=Status.FAILED)
        def fail(self):
            if fail_body:
                fail_body(self)

        @state.transition(source=Status.FAILED, target=Status.CLOSED)
        def close(self):
            self.calls.append("close")

    class Sub(Base):
        # Redeclared with a new descriptor under the same stored name.
        @Base.state.transition(source=Status.PENDING, target=Status.PAID)
        def charge(self, provider):
            provider(self.charge.key)

    return Sub


class RedeclaredTransitionTests(unittest.TestCase):
    """The stored operation name, not the descriptor, identifies it."""

    def interrupted(self, Sub):
        payment = Sub()

        def lost(key):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        return payment, payment.record.key

    def test_via_cannot_be_the_base_declaration_of_the_operation(self):
        Sub = redeclared_payment()
        payment, key = self.interrupted(Sub)
        claimed = payment.record
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=super(Sub, payment).charge)
        self.assertEqual(payment.record, claimed)
        self.assertEqual(payment.calls, [])

    def test_via_cannot_reenter_the_base_declaration(self):
        def fail_body(payment):
            super(type(payment), payment).charge()

        Sub = redeclared_payment(fail_body)
        payment, key = self.interrupted(Sub)
        claimed = payment.record
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        self.assertEqual(payment.record, claimed)
        self.assertEqual(payment.calls, [])

    def test_other_local_transitions_still_resolve(self):
        Sub = redeclared_payment(lambda payment: payment.close())
        payment, key = self.interrupted(Sub)
        payment.charge.reconcile(key, via=payment.fail)
        self.assertEqual(payment.record, StateData(Status.CLOSED, version=2))
        self.assertEqual(payment.calls, ["close"])
