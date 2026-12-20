from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.db import connection, models, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ModelState, ProjectState
from django.test import TransactionTestCase
from django.test.utils import isolate_apps

from django_fsm import (
    ConcurrentTransition,
    FSMField,
    RecoveryConflict,
    RecoveryRequired,
    transition,
)


class Payable(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        PAID = "paid"
        FAILED = "failed"

    state = FSMField(choices=Status.choices, default=Status.PENDING, persistent=True)
    amount = models.IntegerField(default=100)
    receipt = models.CharField(max_length=100, default="")

    class Meta:
        abstract = True

    @state.transition(source=Status.PENDING, target=Status.PAID)
    def charge(self, stripe):
        self.receipt = stripe(self.amount, key=self.charge.key)

    @state.transition(source=Status.PENDING, target=Status.FAILED, results=[])
    def fail(self):
        pass


class Payment(Payable):
    notes = models.JSONField(default=dict)
    meta = models.JSONField(null=True)
    shipping = FSMField(default="new", persistent=True)

    @transition(
        field="state",
        source="pending",
        target="paid",
        inputs=["amount"],
        results=["receipt"],
    )
    def capture(self, provider):
        self.receipt = provider(self.capture.key)

    @capture.commit
    def invoice(self):
        Invoice.objects.using(self._state.db).create(payment=self, receipt=self.receipt)
        if not self.receipt:
            raise ValueError("Missing receipt")

    @shipping.transition(source="new", target="sent", results=[])
    def ship(self):
        pass

    @transition(field=shipping, source="new", target="sent", inputs=["user__id"])
    def invalid(self):
        pass

    @shipping.transition(source="new", target="sent")
    async def async_ship(self):
        pass

    @shipping.transition(source="new", target="sent", on_error="failed")
    def unsafe_ship(self):
        pass


class Invoice(models.Model):
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE)
    receipt = models.CharField(max_length=100)


class PersistentFieldTests(TransactionTestCase):
    databases = {"default", "secondary"}

    def setUp(self):
        self.payment = Payment.objects.create()

    def test_minimal_payment(self):
        payment = self.payment

        def charge(amount, *, key):
            self.assertTrue(transaction.get_autocommit())
            row = Payment.objects.get()
            self.assertEqual(
                (amount, row.state_key, row.state_transition), (100, key, "charge")
            )
            self.assertEqual(
                (row.state, row.receipt, row.state_version), ("pending", "", 1)
            )
            self.assertEqual(payment.charge.key, key)
            self.assertEqual(payment.state, "paid")
            self.assertFalse(
                Payment.objects.filter(Payment.state.ready("pending")).exists()
            )
            return "ch_1"

        self.assertTrue(payment.charge.is_persistent)
        payment.charge(charge)
        payment.refresh_from_db()
        self.assertIs(payment.state, Payment.Status.PAID)
        self.assertEqual((payment.state_key, payment.state_transition), (None, None))
        self.assertEqual((payment.state_version, payment.receipt), (2, "ch_1"))
        self.assertEqual(payment.shipping_version, 0)

    def test_decline_and_independent_fields(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.charge(Mock(side_effect=TimeoutError))
        p = Payment.objects.get()
        key = p.state_key
        self.assertTrue(key)
        self.assertFalse(p.charge.can_proceed())
        with self.assertRaises(RecoveryRequired):
            p.charge(Mock())
        with self.assertRaises(RecoveryConflict):
            p.charge.retry("wrong", Mock())
        p.ship()
        p.refresh_from_db()
        self.assertEqual(
            (p.state_key, p.shipping, p.shipping_version), (key, "sent", 1)
        )
        p.charge.reconcile(key, via=p.fail)
        p.refresh_from_db()
        self.assertEqual((p.state, p.state_key, p.receipt), ("failed", None, ""))
        self.assertEqual(p.shipping, "sent")

    def test_selected_fields_and_secondary_database(self):
        p = Payment.objects.using("secondary").create()

        def provider(key):
            Payment.objects.using("secondary").update(notes={"other": True})
            return "paid"

        p.capture(provider)
        p.refresh_from_db()
        self.assertEqual(p.notes, {"other": True})
        self.assertEqual(Invoice.objects.using("secondary").get().receipt, "paid")
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(Payment.objects.get().state, "pending")

    def test_competing_result_and_commit_hook(self):
        p = self.payment

        def replace(key):
            Payment.objects.update(receipt="other")
            return "mine"

        with self.assertRaises(ConcurrentTransition):
            p.capture(replace)
        p.refresh_from_db()
        self.assertEqual(p.receipt, "other")
        self.assertTrue(p.state_key)
        self.assertFalse(Invoice.objects.exists())

    def test_hook_rollback_then_reconcile(self):
        p = self.payment
        with self.assertRaisesRegex(ValueError, "Missing receipt"):
            p.capture(lambda key: "")
        key = p.state_key
        self.assertTrue(key)
        self.assertEqual((p.state, p.state_version), ("pending", 1))
        self.assertFalse(Invoice.objects.exists())
        p = Payment.objects.get()
        stale = Payment.objects.get()
        p.receipt = "verified"
        p.capture.reconcile(key)
        with self.assertRaises(ConcurrentTransition):
            stale.capture.reconcile(key)
        self.assertEqual(Invoice.objects.get().receipt, "verified")
        with self.assertRaises(RecoveryConflict):
            p.capture.reconcile(key)

    def test_retry_same_key(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.capture(Mock(side_effect=TimeoutError))
        p.refresh_from_db()
        key = p.state_key
        provider = Mock(return_value="verified")
        p.capture.retry(key, provider)
        provider.assert_called_once_with(key)
        self.assertEqual(p.state_version, 3)
        self.assertEqual(Invoice.objects.get().receipt, "verified")

    def test_full_row_compare_and_in_place_edit(self):
        p = self.payment
        provider = Mock()
        Payment.objects.update(notes={"changed": True})
        with self.assertRaises(ConcurrentTransition):
            p.charge(provider)
        p.refresh_from_db()
        p.notes["changed"] = False
        with self.assertRaises(ConcurrentTransition):
            p.charge(provider)
        provider.assert_not_called()

    def test_stale_save_and_assignment(self):
        stale = Payment.objects.get()
        self.payment.charge(lambda *a, **kw: "receipt")
        with self.assertRaises(AttributeError):
            stale.state = "failed"
        with self.assertRaises(ValueError):
            stale.save()
        with self.assertRaises(ValueError):
            stale.save(update_fields=["state_key"])
        stale.notes = {"saved": True}
        stale.save(update_fields=["notes"])
        stale.refresh_from_db()
        self.assertEqual((stale.state, stale.receipt), ("paid", "receipt"))

    def test_no_io_on_deferred_unsaved_nested_or_invalid(self):
        provider = Mock()
        with self.assertRaises(ValueError):
            Payment().charge(provider)
        with transaction.atomic(), self.assertRaises(RuntimeError):
            self.payment.charge(provider)
        partial = Payment.objects.defer("notes").get()
        with self.assertRaisesRegex(ValueError, "notes"):
            partial.charge(provider)
        with self.assertRaisesRegex(ValueError, "user__id"):
            self.payment.invalid()
        provider.assert_not_called()
        partial.capture(lambda key: "ok")

    def test_load_from_write_database(self):
        provider = Mock()
        with patch("django.db.router.db_for_write", return_value="secondary"):
            with self.assertRaisesRegex(ValueError, "write database"):
                self.payment.charge(provider)
        provider.assert_not_called()

    def test_unsupported_transition_modes(self):
        with self.assertRaisesRegex(TypeError, "synchronous"):
            self.payment.async_ship()
        with self.assertRaisesRegex(TypeError, "on_error"):
            self.payment.unsafe_ship()

    def test_changed_amount_before_and_during_dispatch(self):
        p = self.payment
        Payment.objects.update(amount=50)
        provider = Mock()
        with self.assertRaises(ConcurrentTransition):
            p.capture(provider)
        provider.assert_not_called()
        p.refresh_from_db()

        def change_amount(key):
            Payment.objects.update(amount=60)
            return "paid"

        with self.assertRaises(ConcurrentTransition):
            p.capture(change_amount)
        p.refresh_from_db()
        self.assertEqual((p.amount, p.state, p.receipt), (60, "pending", ""))
        self.assertTrue(p.state_key)
        self.assertFalse(Invoice.objects.exists())

    @isolate_apps("testapp")
    def test_name_collision(self):
        with self.assertRaises(ImproperlyConfigured):

            class Collision(models.Model):
                state = FSMField(default="pending", persistent=True)
                state_key = models.CharField(max_length=20)


class SchemaTests(TransactionTestCase):
    @isolate_apps("testapp")
    def test_enable_on_existing_table(self):
        class Existing(models.Model):
            state = FSMField(default="new", persistent=True)

        after = ProjectState()
        after.add_model(ModelState.from_model(Existing))
        before = ProjectState()
        before.add_model(
            ModelState(
                "testapp",
                "Existing",
                [("id", Existing._meta.pk.clone()), ("state", FSMField(default="new"))],
            )
        )
        old = before.apps.get_model("testapp", "Existing")
        with connection.schema_editor() as editor:
            editor.create_model(old)
        try:
            old.objects.create(state="old")
            migrations = MigrationAutodetector(before, after)._detect_changes()[
                "testapp"
            ]
            current = before
            for migration in migrations:
                with connection.schema_editor() as editor:
                    current = migration.apply(current, editor)
            self.assertFalse(MigrationAutodetector(current, after)._detect_changes())
            row = Existing.objects.get()
            self.assertEqual(
                (row.state, row.state_version, row.state_key, row.state_transition),
                ("old", 0, None, None),
            )
            self.assertTrue(Existing._meta.get_field("state").clone().persistent)
            self.assertEqual(len(Existing._meta.indexes), 1)
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Existing)
