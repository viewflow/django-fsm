"""Storage-level checks for competing and interrupted transitions."""

from contextlib import closing
import sqlite3

from django_fsm import RecoveryConflict
from tests.durable.durable_payment import Conflict, PaymentStatus
from tests.durable.payment_flow import load

from .database import PaymentDatabase


class FlowStorageTests(PaymentDatabase):
    def setUp(self):
        super().setUp()
        load(self.db).request(1250)

    def test_competing_reconciliation(self):
        def provider(idempotency_key, amount):
            with closing(sqlite3.connect(self.path)) as other:
                worker = load(other)
                worker.receipt = "verified"
                worker.charge.reconcile(idempotency_key)
            return "stale"

        with self.assertRaises(Conflict):
            load(self.db).charge(provider)
        p = load(self.db)
        self.assertEqual(p.state, "paid")
        self.assertEqual(p.receipt, "verified")
        self.assertIsNone(p.record.key)

    def test_notification_lost(self):
        p = load(self.db)
        p.charge(lambda *args: "receipt")
        calls = []

        def lost(key, receipt):
            calls.append((key, receipt))
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            p.notify(lost)
        fresh = load(self.db)
        self.assertEqual(fresh.state, "paid")
        self.assertEqual(fresh.record.transition, "notify")
        with self.assertRaises(RecoveryConflict):
            fresh.charge.retry(fresh.record.key, self.fail)
        fresh.notify.retry(fresh.record.key, lambda *args: calls.append(args))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(load(self.db).state, "notified")

    def test_changed_receipt_before_notify(self):
        p = load(self.db)
        p.charge(lambda *args: "receipt")
        p.receipt = "changed"
        with self.assertRaises(Conflict):
            p.notify(self.fail)


class WorkerBoundaries(PaymentDatabase):
    def test_no_implicit_notification_retry(self):
        from tests.durable.payment_flow import worker

        p = load(self.db)
        p.request(1250)
        p.charge(lambda *_: "receipt")

        def lost(*args):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            p.notify(lost)
        calls = []
        worker(load(self.db), self.fail, lambda *args: calls.append(args))
        self.assertEqual(calls, [])
        self.assertEqual(load(self.db).record, p.record)

    def test_receipt_immutable_after_notification(self):
        from tests.durable.payment_flow import Payment

        class Archive(Payment):
            @Payment.state.transition(
                source=PaymentStatus.NOTIFIED, target=PaymentStatus.ARCHIVED
            )
            def archive(self):
                pass

        p = Archive(
            self.db,
            *self.db.execute(
                "SELECT id,record,amount,receipt FROM payments"
            ).fetchone(),
        )
        p.request(1250)
        p.charge(lambda *_: "receipt")
        p.notify(lambda *_: None)
        p.receipt = "replacement"
        with self.assertRaises(Conflict):
            p.archive()
        self.assertEqual(load(self.db).receipt, "receipt")
