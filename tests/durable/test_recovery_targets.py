"""Explicit targets, nested failure transitions and declared self-loops."""

from enum import Enum
import unittest

from django_fsm import RecoveryConflict, State, StateData

from .payment import Declined, Status, declined, lost, payment_type


class RecoveryTargetTests(unittest.TestCase):
    def test_via_runs_nested_local_transitions(self):
        Payment = payment_type(nested_fail=True)
        direct = Payment()
        direct.fail()
        self.assertEqual(direct.state, "closed")
        payment = Payment()
        with self.assertRaises(Declined):
            payment.charge(declined)
        try:
            payment.charge.reconcile(payment.record.key, via=payment.fail)
        except RuntimeError as error:
            self.fail(f"via cannot run a nested local transition: {error}")
        self.assertEqual(payment.state, "closed")
        self.assertIsNone(payment.record.key)

    def test_return_value_reconcile_cannot_stay_in_source(self):
        """The same rule as via: never leave an unclaimed source row."""
        payment = payment_type(
            State.RETURN_VALUE(Status.PAID, Status.FAILED, Status.PENDING)
        )()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        key = payment.record.key
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, Status.PENDING)
        self.assertEqual(payment.state, "pending")
        self.assertEqual(payment.record.key, key)

    def test_get_state_uses_verified_target_without_recomputing(self):
        from django_fsm import InvalidTargetState

        calls = []
        p = payment_type(
            State.GET_STATE(
                lambda *_: calls.append(1) or Status.PAID,
                states=[Status.PAID, Status.FAILED],
            )
        )()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        with self.assertRaisesRegex(RecoveryConflict, "GET_STATE"):
            p.charge.reconcile(key)
        with self.assertRaises(InvalidTargetState):
            p.charge.reconcile(key, "bogus")
        self.assertEqual(p.record.key, key)
        p.charge.reconcile(key, Status.FAILED)
        self.assertEqual(p.state, "failed")
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key, Status.FAILED)
        self.assertEqual(calls, [1])


class InvoiceStatus(str, Enum):
    AWAITING = "awaiting"
    PAID = "paid"


def build_invoice():
    class Invoice:
        state = State(InvoiceStatus, default=InvoiceStatus.AWAITING, persistent=True)

        def __init__(self):
            self.record = StateData(InvoiceStatus.AWAITING)

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def save(self, previous, current, transition):
            self.record = current

        @state.transition(source=InvoiceStatus.AWAITING, target=InvoiceStatus.AWAITING)
        def remind(self, mailer):
            mailer(self.remind.key)  # one reminder email per key

        @state.transition(source=InvoiceStatus.AWAITING, target=InvoiceStatus.AWAITING)
        def snooze(self):
            pass

        @state.transition(source=InvoiceStatus.AWAITING, target=InvoiceStatus.PAID)
        def pay(self):
            pass

    return Invoice()


class SelfLoopRecoveryTests(unittest.TestCase):
    def test_declared_self_loop_can_be_reconciled(self):
        invoice = build_invoice()
        with self.assertRaises(TimeoutError):
            invoice.remind(lost)
        key = invoice.record.key
        invoice.remind.reconcile(key)  # the mail provider confirmed delivery
        self.assertEqual(invoice.state, "awaiting")
        self.assertIsNone(invoice.record.key)
        with self.assertRaises(RecoveryConflict):
            invoice.remind.reconcile(key)
        invoice.pay()
        self.assertEqual(invoice.state, "paid")

    def test_recovery_cannot_choose_the_source_state(self):
        invoice = build_invoice()
        with self.assertRaises(TimeoutError):
            invoice.remind(lost)
        key = invoice.record.key
        with self.assertRaises(RecoveryConflict):
            invoice.remind.reconcile(key, via=invoice.snooze)
        self.assertEqual(invoice.record.key, key)

    def test_previous_key_cannot_change_a_new_claim(self):
        invoice = build_invoice()
        keys = []
        invoice.remind(keys.append)
        with self.assertRaises(TimeoutError):
            invoice.remind(lost)
        active = invoice.record
        self.assertTrue(active.key)
        self.assertNotEqual(active.key, keys[0])
        for action in (
            invoice.remind.retry,
            invoice.remind.reconcile,
        ):
            with self.assertRaises(RecoveryConflict):
                action(keys[0])
            self.assertEqual(invoice.record, active)
