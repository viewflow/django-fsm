from django.conf import settings

from tests.example_support import ExampleTestCase

from .demo import worker
from .models import Order
from .tasks import charge, rescan, ship


class ShippingTests(ExampleTestCase):
    def test_lost_shipping_task_and_duplicate_scan(self):
        order = Order.objects.create()
        charge.delay(order.pk)
        worker(2, crash_before=ship.name)

        order.refresh_from_db()
        self.assertEqual(order.state, "paid")
        self.assertIsNone(order.state_key)
        self.assertFalse(self.remote.calls("ship"))
        self.assertFalse(list(settings.BROKER_FOLDER.glob("*.msg")))
        self.assertTrue(order.receipt)
        receipt = order.receipt

        rescan()
        rescan()
        worker(2)

        order.refresh_from_db()
        self.assertEqual(order.state, "shipped")
        self.assertTrue(order.shipment)
        self.assertEqual(order.receipt, receipt)
        self.assertEqual(len(self.remote.calls("charge")), 1)
        self.assertEqual(len(self.remote.calls("ship")), 1)
        self.assertEqual(self.remote.effects(), 2)

    def test_missed_initial_enqueue_and_late_duplicate(self):
        order = Order.objects.create()
        rescan()
        worker(2)  # Charge enqueues shipping.
        charge.delay(order.pk)
        worker(1)
        order.refresh_from_db()
        self.assertEqual(order.state, "shipped")
        self.assertFalse(list(settings.BROKER_FOLDER.glob("*.msg")))
        self.assertEqual(len(self.remote.calls("charge")), 1)
        self.assertEqual(len(self.remote.calls("ship")), 1)

    def test_interrupted_charge_requires_its_original_key(self):
        order = Order.objects.create()
        charge.delay(order.pk)
        worker(1, crash_after="charge")

        order.refresh_from_db()
        key = order.state_key
        self.assertTrue(key)
        self.assertEqual(self.remote.calls("charge"), [key])
        rescan()
        self.assertFalse(list(settings.BROKER_FOLDER.glob("*.msg")))

        # The worker has exited and this provider deduplicates by key.
        order.charge.retry(key)
        rescan()
        worker(1)

        order.refresh_from_db()
        self.assertEqual(order.state, "shipped")
        self.assertEqual(self.remote.calls("charge"), [key, key])
        self.assertEqual(len(self.remote.calls("ship")), 1)
        self.assertEqual(self.remote.effects(), 2)
