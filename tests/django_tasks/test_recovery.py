from django.tasks import TaskResultStatus
from django_tasks_db.models import DBTaskResult

from tests.example_support import ExampleTestCase

from .demo import worker
from .models import Payment
from .tasks import charge_payment, scan_pending


class PaymentTests(ExampleTestCase):
    def test_worker_dies_after_bank_accepts_charge(self):
        payment = Payment.objects.create(amount=100)
        original = charge_payment.enqueue(payment.pk)
        worker(crash_after="charge")

        payment.refresh_from_db()
        key = payment.state_key
        self.assertTrue(key)
        self.assertEqual(payment.state, "pending")
        self.assertFalse(payment.receipt)
        self.assertEqual(self.remote.calls("charge"), [key])
        scan_pending()
        self.assertFalse(DBTaskResult.objects.ready().exists())

        duplicate = charge_payment.enqueue(payment.pk)
        worker()
        duplicate.refresh()
        self.assertEqual(duplicate.status, TaskResultStatus.SUCCESSFUL)
        payment.refresh_from_db()
        self.assertEqual(payment.state_key, key)
        payment.confirm_charge()

        payment.refresh_from_db()
        self.assertEqual(payment.state, "paid")
        self.assertEqual(payment.receipt, f"charge-{key}")
        self.assertIsNone(payment.state_key)
        self.assertEqual(self.remote.calls("charge"), [key])
        original.refresh()
        self.assertEqual(original.status, TaskResultStatus.RUNNING)

    def test_two_scans_after_missed_enqueue(self):
        payment = Payment.objects.create(amount=100)
        scan_pending()
        scan_pending()
        self.assertEqual(DBTaskResult.objects.ready().count(), 2)
        worker()
        payment.refresh_from_db()
        self.assertEqual(payment.state, "paid")
        self.assertEqual(DBTaskResult.objects.successful().count(), 2)
        self.assertEqual(len(self.remote.calls("charge")), 1)
