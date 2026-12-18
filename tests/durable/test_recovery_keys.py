"""Recovery with active, completed and superseded keys."""

import unittest

from django_fsm import RecoveryConflict, State

from .payment import Declined, Status, declined, payment_type


def finish_charge(payment):
    sent = []
    payment.charge(sent.append)
    (key,) = sent
    return key


class CompletedKeyTests(unittest.TestCase):
    def test_success_after_recorded_failure_conflicts(self):
        payment = payment_type()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key)  # the operator verified a success
        self.assertEqual(payment.state, "failed")
        self.assertIsNone(payment.record.key)

    def test_failure_after_recorded_success_conflicts(self):
        payment = payment_type()()
        key = finish_charge(payment)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        self.assertEqual(payment.state, "paid")

    def test_matching_outcomes_require_an_active_key(self):
        failed = payment_type()()
        with self.assertRaises(Declined):
            failed.charge(declined)
        key = failed.record.key
        failed.charge.reconcile(key, via=failed.fail)
        with self.assertRaises(RecoveryConflict):
            failed.charge.reconcile(key, via=failed.fail)
        paid = payment_type()()
        key = finish_charge(paid)
        with self.assertRaises(RecoveryConflict):
            paid.charge.reconcile(key)

    def test_completed_argument_validation(self):
        for target, args in [
            (Status.PAID, (Status.PAID,)),
            (State.RETURN_VALUE(Status.PAID), ()),
            (State.GET_STATE(lambda *_: Status.PAID), ()),
        ]:
            with self.subTest(target=target):
                p = payment_type(target)()
                key = finish_charge(p)
                with self.assertRaises(RecoveryConflict):
                    p.charge.reconcile(key, *args)
                with self.assertRaises(RecoveryConflict):
                    p.charge.retry(key, self.fail)

    def test_retry_of_declined_key_conflicts(self):
        payment = payment_type()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        payment.charge.reconcile(key, via=payment.fail)
        calls = []
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, calls.append)
        self.assertEqual(calls, [])
        self.assertEqual(payment.state, "failed")

    def test_retry_of_succeeded_key_conflicts(self):
        payment = payment_type()()
        key = finish_charge(payment)
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, self.fail)
