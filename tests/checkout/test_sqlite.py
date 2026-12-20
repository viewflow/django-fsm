from tests.example_support import Declined, ExampleTestCase, crash_worker
from .demo import dispatch_paid
from .models import Checkout


class CheckoutTests(ExampleTestCase):
    def test_missing_job_after_payment(self):
        order = Checkout.objects.create()
        crash_worker(__package__, self.remote)
        order.refresh_from_db()
        self.assertEqual(order.state, "paid")
        self.assertTrue(order.receipt)
        self.assertFalse(self.remote.calls("dispatch"))
        for _ in range(2):
            dispatch_paid(self.remote.endpoint("dispatch"))
        order.refresh_from_db()
        self.assertEqual(order.state, "sent")
        for service in ("reserve", "pay", "dispatch"):
            self.assertEqual(len(self.remote.calls(service)), 1)
        self.assertEqual(self.remote.effects(), 3)

    def test_release_only_after_confirmed_decline(self):
        order = Checkout.objects.create()
        order.reserve(self.remote.endpoint("reserve"))
        self.remote.decline = "pay"
        with self.assertRaises(Declined) as outcome:
            order.pay(self.remote.endpoint("pay"))
        self.assertFalse(order.release.can_proceed())
        order.pay.reconcile(outcome.exception.key, via=order.decline)
        order.release(self.remote.endpoint("release"))
        dispatch_paid(self.remote.endpoint("dispatch"))
        self.assertEqual(Checkout.objects.get().state, "cancelled")
        self.assertEqual(len(self.remote.calls("release")), 1)
        self.assertFalse(self.remote.calls("dispatch"))

    def test_timeout_keeps_the_reservation(self):
        order = Checkout.objects.create()
        order.reserve(self.remote.endpoint("reserve"))
        self.remote.timeout = "pay"
        with self.assertRaises(TimeoutError):
            order.pay(self.remote.endpoint("pay"))
        order.refresh_from_db()
        self.assertTrue(order.state_key)
        self.assertFalse(order.release.can_proceed())
        self.assertFalse(order.dispatch.can_proceed())
