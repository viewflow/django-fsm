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


def finish_charge(payment):
    sent = []
    payment.charge(sent.append)
    (key,) = sent
    return key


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
        self.assertIsNone(payment.record.key)

    def test_failure_after_recorded_success_conflicts(self):
        payment = build()()
        key = finish_charge(payment)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        self.assertEqual(payment.state, "paid")

    def test_matching_outcomes_require_an_active_key(self):
        failed = build()()
        with self.assertRaises(Declined):
            failed.charge(declined)
        key = failed.record.key
        failed.charge.reconcile(key, via=failed.fail)
        with self.assertRaises(RecoveryConflict):
            failed.charge.reconcile(key, via=failed.fail)
        paid = build()()
        key = finish_charge(paid)
        with self.assertRaises(RecoveryConflict):
            paid.charge.reconcile(key)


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


class VerifiedTargets(unittest.TestCase):
    def test_pending_write_export(self):
        import django_fsm

        self.assertIn("PendingWrite", django_fsm.__all__)
        self.assertIsInstance(
            django_fsm.PendingWrite(StateData("new"), "go", "claim").previous, StateData
        )

    def test_get_state_uses_verified_target_without_recomputing(self):
        from django_fsm import InvalidTargetState

        calls = []
        p = build(
            State.GET_STATE(
                lambda *_: calls.append(1) or "paid", states=["paid", "failed"]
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
        p.charge.reconcile(key, "failed")
        self.assertEqual(p.state, "failed")
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key, "failed")
        self.assertEqual(calls, [1])

    def test_completed_argument_validation(self):
        for target, args in [
            ("paid", ("paid",)),
            (State.RETURN_VALUE("paid"), ()),
            (State.GET_STATE(lambda *_: "paid"), ()),
        ]:
            with self.subTest(target=target):
                p = build(target)()
                key = finish_charge(p)
                with self.assertRaises(RecoveryConflict):
                    p.charge.reconcile(key, *args)
                with self.assertRaises(RecoveryConflict):
                    p.charge.retry(key, self.fail)

    def test_invalid_claim_never_published(self):
        class Record(StateData):
            def validate(self):
                super().validate()
                if self.key:
                    raise ValueError("claim rejected")

        p = build()()
        original = p.record = Record("pending")
        with self.assertRaisesRegex(ValueError, "claim rejected"):
            p.charge(self.fail)
        self.assertIs(p.record, original)

    def test_foreign_writer_during_initial_getter(self):
        p = build()()
        entered, leave = threading.Event(), threading.Event()
        p.block_next_read = entered, leave
        worker = threading.Thread(target=p.charge, args=(succeeded,))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(p.charge.can_proceed())
            with self.assertRaisesRegex(RuntimeError, "Another thread"):
                p.charge(self.fail)
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(p.state, "paid")


def build_invoice():
    class Invoice:
        state = State(None, default="awaiting")

        def __init__(self):
            self.record = StateData("awaiting")

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def store(self, record):
            self.record = record

        @state.persist()
        def save(self, write):
            pass

        @state.transition(source="awaiting", target="awaiting")
        def remind(self, mailer):
            mailer(self.remind.key)  # one reminder email per key

        @state.transition(source="awaiting", target="awaiting")
        def snooze(self):
            pass

        @state.transition(source="awaiting", target="paid")
        def pay(self):
            pass

    return Invoice()


class SelfLoopRecovery(unittest.TestCase):
    """Review of 6703139: the source guard also blocked declared self-loops.

    Keep rejecting a source outcome chosen during recovery (RETURN_VALUE or
    via). A declared fixed target is what a successful call commits anyway.
    """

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


class RetryAfterRecordedDecline(unittest.TestCase):
    def test_retry_of_declined_key_conflicts(self):
        payment = build()()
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
        payment = build()()
        key = finish_charge(payment)
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, self.fail)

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
            invoice.remind.defer,
        ):
            with self.assertRaises(RecoveryConflict):
                action(keys[0])
            self.assertEqual(invoice.record, active)


if __name__ == "__main__":
    unittest.main()
