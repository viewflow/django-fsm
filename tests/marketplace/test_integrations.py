"""Run in a fresh process with python -m unittest -v tests.marketplace.test_integrations."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from django_fsm import RecoveryConflict
from .demo import configure, Endpoint, Receiver


class Service(Endpoint):
    """Reuse the separate SQLite receiver. Its seller column identifies the service."""

    def __call__(self, key, **params):
        return super().__call__(key, seller=self.kind, **params)

    def verify(self, key, **params):
        return self.lookup(key, dict(seller=self.kind, **params))


def deliver(remote):
    from .integrations import OrderPaid

    for row in OrderPaid.objects.filter(OrderPaid.state.ready("pending")).order_by(
        "pk"
    ):
        row.send(Service(remote, row.destination))


def worker(path, phase):
    configure(path)
    from .integrations import Checkout

    if phase == "checkout":
        order = Checkout.objects.get()
        order.reserve(Service(Receiver(path), "reserve"))
        order.pay(Service(Receiver(path), "pay"))
        os._exit(17)  # Payment committed. No job was enqueued.
    deliver(Receiver(path, crash_at="billing"))


class Integrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from django.conf import settings

        if settings.configured:
            raise unittest.SkipTest("Run the examples in a fresh Python process")
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.path = Path(directory.name)
        configure(cls.path)
        from django.db import connection
        from .integrations import Check, Checkout, OrderPaid, OrderReview, Transfer

        with connection.schema_editor() as editor:
            for model in (Checkout, Transfer, OrderPaid, OrderReview, Check):
                editor.create_model(model)

    def setUp(self):
        self.remote = Receiver(self.path)
        self.remote.reset()

    def crash(self, phase):
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "tests.marketplace.test_integrations",
                self.path,
                phase,
            ],
            timeout=20,
        )
        self.assertEqual(child.returncode, 17)

    def test_checkout_lost_job(self):
        from .integrations import Checkout

        Checkout.objects.create()
        self.crash("checkout")
        for _ in range(2):
            for order in Checkout.objects.filter(Checkout.state.ready("paid")):
                order.dispatch(Service(self.remote, "dispatch"))
        self.assertEqual(Checkout.objects.get().state, "sent")
        for service in ("reserve", "pay", "dispatch"):
            self.assertEqual(self.remote.calls(service), 1)

    def test_transfer_refund_only_after_confirmed_decline(self):
        from .integrations import Transfer

        transfer = Transfer.objects.create(amount=100)
        transfer.debit(Service(self.remote, "debit"))
        credit = Service(self.remote, "credit")
        self.remote.lose_response = True
        with self.assertRaises(TimeoutError):
            transfer.credit(credit)
        transfer.refresh_from_db()
        self.assertFalse(transfer.refund.can_proceed())
        key = transfer.state_key
        credit.verify(key, amount=100, debit=transfer.debit_id)
        transfer.credit.reconcile(key)
        self.assertEqual(transfer.state, "credited")
        self.assertEqual(self.remote.calls("refund"), 0)

        self.remote.lose_response = False
        other = Transfer.objects.create(amount=50)
        other.debit(Service(self.remote, "debit"))

        class Declined(Exception):
            pass

        def declined(key, **params):
            raise Declined(key)  # Definitive provider response for this exact request.

        with self.assertRaises(Declined) as outcome:
            other.credit(declined)
        rejected_key = outcome.exception.args[0]
        other.credit.reconcile(rejected_key, via=other.reject)

        def refund(key, **params):
            self.assertNotEqual(key, rejected_key)
            Service(self.remote, "refund")(key, **params)

        other.refund(refund)
        self.assertEqual(other.state, "refunded")
        self.assertEqual(self.remote.calls("refund"), 1)

    def test_webhook_crash_after_acceptance(self):
        from .integrations import OrderPaid

        for recovery in ("lookup", "retry"):
            with self.subTest(recovery=recovery):
                self.remote.reset()
                for name in ("warehouse", "billing", "crm"):
                    OrderPaid.objects.create(event=recovery, destination=name)
                self.crash("webhook")
                self.assertEqual(self.remote.calls("crm"), 0)
                deliver(self.remote)
                self.assertEqual(self.remote.calls("crm"), 1)
                self.assertEqual(self.remote.calls("warehouse"), 1)
                row = OrderPaid.objects.get(event=recovery, destination="billing")
                billing = Service(self.remote, "billing")
                if recovery == "lookup":
                    billing.verify(row.state_key, event=row.event)
                    row.send.reconcile(row.state_key)
                else:
                    row.send.retry(row.state_key, billing)
                deliver(self.remote)
                self.assertEqual(
                    OrderPaid.objects.filter(event=recovery, state="sent").count(), 3
                )
                self.assertEqual(self.remote.calls(), 3 if recovery == "lookup" else 4)
                self.assertEqual(self.remote.effects(), 3)

    def test_validation_delayed_and_duplicate_reply(self):
        from .integrations import OrderReview

        review = OrderReview.objects.create()
        for service in sorted(review.required):
            check = review.checks.create(service=service)
            self.remote.lose_response = service == "fraud"
            try:
                check.validate(Service(self.remote, service))
            except TimeoutError:
                continue  # Other checks can finish while this reply is missing.

        self.assertFalse(review.approve.can_proceed())
        check = review.checks.get(service="fraud")
        key = check.state_key
        Service(self.remote, "fraud").verify(key, order=review.pk)
        check.validate.reconcile(key)
        review.approve()
        with self.assertRaises(RecoveryConflict):
            check.validate.reconcile(key)
        self.assertFalse(review.approve.can_proceed())
        self.assertEqual(self.remote.calls(), 3)


if __name__ == "__main__":
    worker(Path(sys.argv[1]), sys.argv[2])
