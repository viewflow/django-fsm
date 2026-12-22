"""Interleave recovery and ordinary Django edits on two copies of one payment."""

import os
import unittest
from unittest.mock import Mock

from django.test import TransactionTestCase
from hypothesis import settings, strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)

from django_fsm import ConcurrentTransition, RecoveryConflict

from .test_durable_field import Invoice, Payment

raises = unittest.TestCase().assertRaises
workers = st.sampled_from([0, 1])


class CaptureMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        payment = Payment.objects.create(notes={"edit": 0})
        provider = Mock(side_effect=TimeoutError)
        with raises(TimeoutError):
            payment.capture(provider)
        provider.assert_called_once()
        self.key = provider.call_args.args[0]
        assert self.key
        self.copies = [payment, Payment.objects.get(pk=payment.pk)]
        self.version = 1
        self.loaded = [1, 1]
        self.receipt = ""
        self.edits = 0

    def teardown(self):
        # Each example commits its own rows within the same TransactionTestCase.
        self.copies[0].delete()

    def conflict(self, i):
        if self.loaded[i] != self.version:
            return ConcurrentTransition
        if self.receipt:
            return RecoveryConflict
        return None

    @rule(i=workers)
    def refresh(self, i):
        self.copies[i].refresh_from_db()
        self.loaded[i] = self.version

    @rule(i=workers)
    def save(self, i):
        payment = self.copies[i]
        self.edits += 1
        payment.notes = {"edit": self.edits}
        # An ordinary save protects workflow columns only. Avoid overwriting
        # a business result with a stale or uncommitted receipt.
        if payment.receipt == self.receipt:
            payment.save()
        else:
            payment.save(update_fields=["notes"])

    @rule(i=workers, reply=st.booleans())
    def retry(self, i, reply):
        payment = self.copies[i]
        # Renewing the claim must leave this unsaved result out of the row.
        payment.receipt = "unverified"
        provider = (
            Mock(return_value="verified") if reply else Mock(side_effect=TimeoutError)
        )
        conflict = self.conflict(i)
        if conflict:
            with raises(conflict):
                payment.capture.retry(self.key, provider)
            provider.assert_not_called()
            return

        if reply:
            payment.capture.retry(self.key, provider)
            self.version += 2  # Renewal and completion commit separately.
            self.receipt = "verified"
        else:
            with raises(TimeoutError):
                payment.capture.retry(self.key, provider)
            self.version += 1
        provider.assert_called_once_with(self.key)
        self.loaded[i] = self.version

    @rule(i=workers, rollback=st.booleans())
    def reconcile(self, i, rollback):
        payment = self.copies[i]
        payment.receipt = "" if rollback else "verified"
        conflict = self.conflict(i)
        if conflict:
            with raises(conflict):
                payment.capture.reconcile(self.key)
        elif rollback:
            # The commit hook inserts the invoice before checking the receipt.
            with raises(ValueError) as error:
                payment.capture.reconcile(self.key)
            assert str(error.exception) == "Missing receipt"
        else:
            payment.capture.reconcile(self.key)
            self.version += 1
            self.loaded[i] = self.version
            self.receipt = "verified"

    def check_snapshot(self, payment, version):
        assert payment.state_version == version
        state = payment.state, payment.state_key, payment.state_transition
        if self.receipt and version == self.version:
            assert state == ("paid", None, None)
        else:
            assert state == ("pending", self.key, "capture")

    @invariant()
    def check_committed_payment(self):
        row = Payment.objects.get(pk=self.copies[0].pk)
        self.check_snapshot(row, self.version)
        for payment, version in zip(self.copies, self.loaded):
            self.check_snapshot(payment, version)
        assert row.notes == {"edit": self.edits}
        assert row.receipt == self.receipt
        invoices = Invoice.objects.filter(payment=row).values_list("receipt", flat=True)
        assert list(invoices) == ([self.receipt] if self.receipt else [])


class DurableFieldStatefulTests(TransactionTestCase):
    def test_recovery(self):
        run_state_machine_as_test(
            CaptureMachine,
            settings=settings(
                max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "100")),
                stateful_step_count=15,
                deadline=None,
            ),
        )
