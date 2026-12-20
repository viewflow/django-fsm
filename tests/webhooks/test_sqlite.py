from tests.example_support import ExampleTestCase, crash_worker
from .demo import confirm, deliver, enqueue
from .models import OrderPaid


class WebhookTests(ExampleTestCase):
    def interrupted_delivery(self):
        enqueue("order-42-paid")
        crash_worker(__package__, self.remote)
        self.assertFalse(self.remote.calls("crm"))
        deliver(self.remote)
        self.assertEqual(len(self.remote.calls("crm")), 1)
        self.assertEqual(len(self.remote.calls("warehouse")), 1)
        row = OrderPaid.objects.get(destination="billing")
        self.assertEqual(self.remote.calls("billing"), [row.state_key])
        return row

    def test_verified_delivery_needs_no_resend(self):
        row = self.interrupted_delivery()
        confirm(row, self.remote)
        deliver(self.remote)
        self.assertEqual(OrderPaid.objects.filter(state="sent").count(), 3)
        self.assertEqual(len(self.remote.calls("billing")), 1)
        self.assertEqual(self.remote.effects(), 3)

    def test_retry_only_with_receiver_deduplication(self):
        row = self.interrupted_delivery()
        key = row.state_key
        row.send.retry(key, self.remote.endpoint("billing"))
        deliver(self.remote)
        self.assertEqual(self.remote.calls("billing"), [key, key])
        self.assertEqual(OrderPaid.objects.filter(state="sent").count(), 3)
        self.assertEqual(self.remote.effects(), 3)

    def test_duplicate_event_creates_no_extra_deliveries(self):
        enqueue("order-42-paid")
        deliver(self.remote)
        enqueue("order-42-paid")
        deliver(self.remote)
        self.assertEqual(OrderPaid.objects.count(), 3)
        self.assertEqual(self.remote.effects(), 3)
