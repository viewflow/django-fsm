from django_fsm import RecoveryConflict, RecoveryRequired
from tests.example_support import ExampleTestCase
from .demo import send, verify_credit
from .models import Transfer


class TransferTests(ExampleTestCase):
    def test_lost_credit_reply_does_not_trigger_refund(self):
        self.remote.timeout = "credit"
        transfer = send(100, self.remote)
        transfer.refresh_from_db()
        self.assertFalse(transfer.refund.can_proceed())
        verify_credit(transfer, self.remote)
        transfer.refresh_from_db()
        self.assertEqual(transfer.state, "credited")
        self.assertEqual(len(self.remote.calls("credit")), 1)
        self.assertFalse(self.remote.calls("refund"))

    def test_no_credit_evidence_leaves_claim_open(self):
        transfer = Transfer.objects.create(amount=100)
        transfer.debit(self.remote.endpoint("debit"))

        def unreachable(key, **params):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            transfer.credit(unreachable)
        key = transfer.state_key
        with self.assertRaises(RecoveryRequired):
            verify_credit(transfer, self.remote)
        transfer.refresh_from_db()
        self.assertTrue(key)
        self.assertEqual(transfer.state_key, key)
        self.assertFalse(transfer.refund.can_proceed())

    def test_mismatched_amount_cannot_confirm_credit(self):
        self.remote.timeout = "credit"
        transfer = send(100, self.remote)
        transfer.amount += 1
        with self.assertRaises(RecoveryConflict):
            verify_credit(transfer, self.remote)
        transfer.refresh_from_db()
        self.assertTrue(transfer.state_key)

    def test_confirmed_decline_refunds_with_a_new_key(self):
        self.remote.decline = "credit"
        transfer = send(50, self.remote)
        transfer.refresh_from_db()
        self.assertEqual(transfer.state, "refunded")
        (credit,) = self.remote.calls("credit")
        (refund,) = self.remote.calls("refund")
        self.assertNotEqual(credit, refund)
        self.assertEqual(self.remote.effects(), 2)
