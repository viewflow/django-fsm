from unittest.mock import patch

from django_fsm import RecoveryConflict, RecoveryRequired
from tests.example_support import ExampleTestCase
from .demo import confirm_credit, send
from .models import Transfer


class TransferTests(ExampleTestCase):
    def test_lost_credit_reply_does_not_trigger_refund(self):
        self.remote.timeout = "credit"
        transfer = send(100)
        transfer.refresh_from_db()
        self.assertFalse(transfer.refund.can_proceed())
        confirm_credit(transfer)
        transfer.refresh_from_db()
        self.assertEqual(transfer.state, "credited")
        self.assertEqual(len(self.remote.calls("credit")), 1)
        self.assertFalse(self.remote.calls("refund"))

    def test_no_credit_evidence_leaves_claim_open(self):
        transfer = Transfer.objects.create(amount=100)
        transfer.debit()

        with patch("tests.transfer.models.credit_account", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                transfer.credit()
        key = transfer.state_key
        with self.assertRaises(RecoveryRequired):
            confirm_credit(transfer)
        transfer.refresh_from_db()
        self.assertTrue(key)
        self.assertEqual(transfer.state_key, key)
        self.assertFalse(transfer.refund.can_proceed())

    def test_mismatched_amount_cannot_confirm_credit(self):
        self.remote.timeout = "credit"
        transfer = send(100)
        transfer.amount += 1
        with self.assertRaises(RecoveryConflict):
            confirm_credit(transfer)
        transfer.refresh_from_db()
        self.assertTrue(transfer.state_key)

    def test_confirmed_decline_refunds_with_a_new_key(self):
        self.remote.decline = "credit"
        transfer = send(50)
        transfer.refresh_from_db()
        self.assertEqual(transfer.state, "refunded")
        (credit,) = self.remote.calls("credit")
        (refund,) = self.remote.calls("refund")
        self.assertNotEqual(credit, refund)
        self.assertEqual(self.remote.effects(), 2)
