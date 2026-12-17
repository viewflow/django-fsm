"""Regression tests from the second external review of PR #313 (9c1aacc).

Red tests mark open defects. Two encode the reviewer's recommended answers to
open questions: a conflicting outcome for a completed key raises, and via may
run nested local transitions. Change them if the owner decides otherwise.
"""

import threading
import unittest

from django_fsm import RecoveryConflict, State, StateData


class Declined(Exception):
    pass


def build(target="paid", nested_fail=False):
    class Payment:
        state = State(None, default="pending")

        def __init__(self):
            self.record = StateData("pending")
            self.block_next_read = None

        @state.getter()
        def read(self):
            if self.block_next_read:  # a getter that loads the row takes time
                entered, leave = self.block_next_read
                self.block_next_read = None
                entered.set()
                leave.wait(5)
            return self.record

        @state.setter()
        def store(self, record):
            self.record = record

        @state.persist()
        def save(self, write):
            pass

        @state.transition(source="pending", target=target)
        def charge(self, provider):
            if provider(self.charge.key) == "declined":
                if target == "paid":
                    raise Declined
                return "failed"
            return "paid"

        @state.transition(source="pending", target="failed")
        def fail(self):
            if nested_fail:
                self.close()  # local bookkeeping, no external work

        @state.transition(source="failed", target="closed")
        def close(self):
            pass

    return Payment


def declined(key):
    return "declined"


def succeeded(key):
    return "ok"


def lost(key):
    raise TimeoutError


class CompletedOutcome(unittest.TestCase):
    def test_success_after_recorded_failure_conflicts(self):
        payment = build()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key)  # the operator verified a success
        self.assertEqual(payment.state, "failed")
        self.assertEqual(payment.record.completed_key, key)

    def test_failure_after_recorded_success_conflicts(self):
        payment = build()()
        payment.charge(succeeded)
        key = payment.record.completed_key
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        self.assertEqual(payment.state, "paid")

    def test_matching_outcomes_stay_idempotent(self):
        failed = build()()
        with self.assertRaises(Declined):
            failed.charge(declined)
        key = failed.record.key
        failed.charge.reconcile(key, via=failed.fail)
        self.assertIsNone(failed.charge.reconcile(key, via=failed.fail))
        paid = build()()
        paid.charge(succeeded)
        self.assertIsNone(paid.charge.reconcile(paid.record.completed_key))


class Recovery(unittest.TestCase):
    def test_via_runs_nested_local_transitions(self):
        Payment = build(nested_fail=True)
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
        payment = build(State.RETURN_VALUE("paid", "failed", "pending"))()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        key = payment.record.key
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, "pending")
        self.assertEqual(payment.state, "pending")
        self.assertEqual(payment.record.key, key)


class Readers(unittest.TestCase):
    def test_other_thread_reads_while_owner_loads_the_record(self):
        payment = build()()
        entered, leave = threading.Event(), threading.Event()
        payment.block_next_read = (entered, leave)
        worker = threading.Thread(target=payment.charge, args=(succeeded,))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            try:
                state = payment.state
            except RuntimeError as error:
                self.fail(f"reading the state raised: {error}")
            self.assertEqual(state, "pending")
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(payment.state, "paid")


if __name__ == "__main__":
    unittest.main()
