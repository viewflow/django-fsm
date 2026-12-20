from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.files.uploadedfile import TemporaryUploadedFile
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.functions import Now
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.text import slugify

from django_fsm import (
    ConcurrentTransition,
    ConcurrentTransitionMixin,
    FSMField,
    FSMModelMixin,
    RecoveryConflict,
    RecoveryRequired,
    TransitionNotAllowed,
    this,
    transition,
)


class Payable(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        PAID = "paid"
        FAILED = "failed"

    state = FSMField(choices=Status.choices, default=Status.PENDING, durable=True)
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
    shipping = FSMField(default="new", durable=True)
    attachment = models.BinaryField(default=bytes)

    @transition(field="state", source="pending", target="paid", results=["attachment"])
    def upload(self, content):
        self.attachment = content

    @shipping.transition(source="new", target="sent", inputs=["attachment"], results=[])
    def send_attachment(self):
        pass

    @transition(field="state", source="pending", target="paid")
    def premature_result(self, provider):
        self.receipt = "too early"
        provider(self.premature_result.key)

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

    def has_invoice(self):
        return models.Exists(Invoice.objects.filter(payment_id=models.OuterRef("pk")))

    @transition(
        field=shipping, source="new", target="sent", guards=[has_invoice, this.is_paid]
    )
    def dispatch(self, provider):
        provider(self.dispatch.key)

    def is_paid(self):
        return models.Exists(
            Payment.objects.filter(pk=models.OuterRef("pk"), state="paid")
        )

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


class PaymentProxy(Payment):
    class Meta:
        proxy = True


class TimedPayment(Payable):
    created = models.DateTimeField(db_default=Now())
    scheduled = models.TimeField(null=True)


class StoredValueTests(TransactionTestCase):
    def test_db_default_and_update_now(self):
        TimedPayment.objects.create()
        TimedPayment.objects.get().fail()
        payment = TimedPayment.objects.create()
        TimedPayment.objects.filter(pk=payment.pk).update(created=Now())
        payment.refresh_from_db()
        payment.fail()
        self.assertEqual(TimedPayment.objects.filter(state="failed").count(), 2)

    def test_multiple_time_values_with_millisecond_precision(self):
        TimedPayment.objects.create()
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE testapp_timedpayment SET scheduled = %s", ["12:34:56.123"]
            )
        TimedPayment.objects.get().fail()
        self.assertEqual(TimedPayment.objects.get().scheduled.microsecond, 123000)

    def test_microsecond_change_still_blocks_claim(self):
        created = datetime(2026, 1, 1, microsecond=123000, tzinfo=timezone.utc)
        payment = TimedPayment.objects.create(created=created)
        TimedPayment.objects.update(created=created.replace(microsecond=123001))
        provider = Mock()
        with self.assertRaises(ConcurrentTransition):
            payment.charge(provider)
        provider.assert_not_called()

    def payment_with_compact_json(self):
        Payment.objects.create()
        with connection.cursor() as cursor:
            cursor.execute("UPDATE testapp_payment SET notes = %s", ['{"flag":1}'])
        return Payment.objects.get()

    def test_compact_json_allows_one_claim_and_completion(self):
        payment = self.payment_with_compact_json()
        stale = Payment.objects.get()
        provider = Mock(return_value="receipt")
        payment.charge(provider)
        with self.assertRaises(ConcurrentTransition):
            stale.charge(provider)
        provider.assert_called_once()
        payment.refresh_from_db()
        self.assertEqual((payment.state, payment.state_version), ("paid", 2))
        self.assertEqual(payment.notes, {"flag": 1})

    def test_json_type_change_still_blocks_claim(self):
        payment = Payment.objects.create(notes={"flag": 1})
        Payment.objects.update(notes={"flag": True})
        provider = Mock()
        with self.assertRaises(ConcurrentTransition):
            payment.charge(provider)
        provider.assert_not_called()

    def test_change_during_external_call_preserves_compact_json_claim(self):
        payment = self.payment_with_compact_json()

        def charge(amount, *, key):
            Payment.objects.update(amount=amount + 1)
            return "receipt"

        with self.assertRaises(ConcurrentTransition):
            payment.charge(charge)
        payment.refresh_from_db()
        self.assertEqual((payment.amount, payment.receipt), (101, ""))
        self.assertIsNotNone(payment.state_key)

    def test_matching_json_needs_no_select(self):
        payment = Payment.objects.create(notes={"flag": 1})
        with CaptureQueriesContext(connection) as queries:
            payment.fail()
        self.assertFalse(any(q["sql"].startswith("SELECT") for q in queries))


@contextmanager
def manual_transaction():
    transaction.set_autocommit(False)
    try:
        yield
        transaction.commit()
    except BaseException:
        transaction.rollback()
        raise
    finally:
        transaction.set_autocommit(True)


class ManualTransactionTests(TransactionTestCase):
    def test_save_and_refresh_after_manual_rollback(self):
        payment = Payment.objects.create()
        with manual_transaction():
            payment.amount = 250
            payment.save()
            self.assertEqual(Payment.objects.get().amount, 250)
            transaction.rollback()
            payment.refresh_from_db()
            self.assertEqual(payment.amount, 100)
            payment.amount = 300
            payment.save()
        payment.fail()
        self.assertEqual(Payment.objects.get().amount, 300)

    def test_deferred_read_in_manual_transaction(self):
        Payment.objects.create()
        payment = Payment.objects.defer("amount").get()
        with manual_transaction():
            self.assertEqual(payment.amount, 100)
        payment.fail()

    def test_savepoint_does_not_mask_a_later_manual_save(self):
        payment = Payment.objects.create()
        with manual_transaction():
            with transaction.atomic():
                payment.amount = 250
                payment.save()
            payment.amount = 300
            payment.save()
            payment.amount = 250
            payment.save()
        self.assertEqual(Payment.objects.get().amount, 250)
        payment.fail()


def make_cancel(state):
    @state.transition(source="new", target="cancelled", results=[])
    def _cancel(self):
        pass

    return _cancel


class Document(FSMModelMixin, models.Model):
    state = FSMField(default="new", durable=True)
    moderation = FSMField(default="draft", protected=True)
    title = models.CharField(max_length=50, default="Original")
    slug = models.SlugField()
    file = models.FileField(blank=True)
    cancel = make_cancel(state)

    def save(self, *args, **kwargs):
        self.slug = slugify(self.title)
        super().save(*args, **kwargs)

    @moderation.transition(source="draft", target="approved")
    def approve(self):
        pass

    @state.transition(source="new", target="done", results=[])
    def finish(self):
        pass

    @state.transition(source="new", target="done", results=["file"])
    def attach(self, value):
        self.file = value


class WrappedPayment(Payable):
    def fail(self):
        return super().fail()


class DocumentTests(TransactionTestCase):
    def test_custom_save_computes_slug_before_dirty_check(self):
        doc = Document.objects.create()
        doc.title = "New Title"
        doc.save()
        self.assertEqual(Document.objects.get().slug, "new-title")
        doc.finish()

    def test_implicit_partial_save_includes_deferred_slug(self):
        Document.objects.create()
        doc = Document.objects.only("title", "state").get()
        doc.title = "New Title"
        doc.save()
        self.assertEqual(Document.objects.get().slug, "new-title")
        with self.assertRaises(ValueError):
            doc.save(update_fields=["state"])

    def test_protected_field_refreshed_with_business_snapshot(self):
        doc = Document.objects.create()
        other = Document.objects.get()
        doc.approve()
        doc.refresh_from_db()
        self.assertEqual(doc.moderation, "draft")
        other.approve()
        other.save()
        doc.refresh_from_db()
        self.assertEqual(doc.moderation, "approved")
        doc.finish()

    def test_upload_on_normal_save_uses_storage_even_for_same_name(self):
        storage = Mock(spec=Storage)
        storage.save.return_value = "a.pdf"
        with patch.object(Document.file.field, "storage", storage):
            with TemporaryUploadedFile("a.pdf", "application/pdf", 20, None) as upload:
                doc = Document.objects.create(file=upload)
            doc.file = ContentFile(b"new", name="a.pdf")
            self.assertFalse(doc.file._committed)
            doc.save()
            self.assertEqual(storage.save.call_count, 2)
            self.assertEqual(Document.objects.get().file.name, "a.pdf")

    def test_no_storage_access_or_copy_of_the_instance(self):
        doc = Document.objects.create(file="a.pdf")
        doc.lock = Lock()
        with patch.object(
            Document.file.field, "storage", Mock(spec=Storage)
        ) as storage:
            self.assertEqual(doc.file.name, "a.pdf")
            doc.save(update_fields=["file"])
            doc.attach("stored.pdf")
            self.assertEqual(Document.objects.get().file.name, "stored.pdf")
            self.assertEqual(storage.mock_calls, [])

    def test_transition_cannot_upload_a_file(self):
        doc = Document.objects.create(file="old.pdf")
        with self.assertRaisesRegex(ValueError, "file"):
            doc.attach(ContentFile(b"document", name="new.pdf"))
        doc.refresh_from_db()
        self.assertEqual((doc.file.name, doc.state), ("old.pdf", "new"))

    def test_factory_and_super_use_the_bound_descriptor(self):
        doc = Document.objects.create()
        doc.cancel()
        self.assertEqual(doc.state, "cancelled")
        payment = WrappedPayment.objects.create()
        payment.fail()
        self.assertEqual(WrappedPayment.objects.get().state, "failed")


class Invoice(models.Model):
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE)
    receipt = models.CharField(max_length=100)


class Refund(models.Model):
    state = FSMField(default="new", durable=True)
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE)
    note = models.CharField(max_length=100, default="")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            kwargs.setdefault("update_fields", ["payment"])
        super().save(*args, **kwargs)


class Article(ConcurrentTransitionMixin, FSMModelMixin, models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft"
        APPROVED = "approved"
        PUBLISHED = "published"

    id = models.CharField(max_length=30, primary_key=True)
    state = FSMField(
        default=Status.DRAFT,
        choices=Status.choices,
        durable=True,
        protected=True,
        null=True,
    )
    notes = models.CharField(max_length=100, default="")
    updated = models.DateTimeField(auto_now=True)

    @state.transition(source=Status.DRAFT, target=Status.APPROVED)
    def approve(self, then=None):
        if then:
            then()

    @state.transition(source=Status.APPROVED, target=Status.PUBLISHED)
    def publish(self, notify):
        notify()


class DurableModelTests(TransactionTestCase):
    def test_auto_now_only_on_ordinary_edits(self):
        article = Article.objects.create(pk="one")
        created = article.updated
        article.approve()
        article.refresh_from_db()
        self.assertEqual(article.updated, created)
        with self.assertNumQueries(0):
            article.save()
        article.notes = "edited"
        article.save()
        article.refresh_from_db()
        self.assertGreater(article.updated, created)
        article.publish(Mock())

    def test_nested_transition_is_rejected_before_its_body(self):
        article = Article.objects.create(pk="one")
        notify = Mock()

        def publish():
            self.assertFalse(article.publish.can_proceed())
            article.publish(notify)

        with self.assertRaisesRegex(TransitionNotAllowed, "nest"):
            article.approve(publish)
        notify.assert_not_called()
        self.assertIs(article.state, Article.Status.DRAFT)
        article.refresh_from_db()
        self.assertEqual((article.state, article.state_version), ("draft", 0))
        article.approve()
        article.publish(notify)
        notify.assert_called_once_with()

    def test_other_instances_can_transition_independently(self):
        first = Article.objects.create(pk="one")
        second = Article.objects.create(pk="two")
        first.approve(second.approve)
        self.assertEqual(Article.objects.filter(state="approved").count(), 2)

    def test_partial_save_observes_committed_state(self):
        winner = Article.objects.create(pk="one")
        stale = Article.objects.get()
        winner.approve()
        winner.notes = "reviewed"
        winner.save(update_fields=["notes"])
        with self.assertRaises(ConcurrentTransition):
            stale.save(update_fields=["notes"])
        self.assertEqual(Article.objects.get().notes, "reviewed")

    def test_refresh_protected_state_and_concurrency_baseline(self):
        article = Article.objects.create(pk="one")
        stale = Article.objects.get()
        article.approve()
        stale.refresh_from_db()
        self.assertIs(stale.state, Article.Status.APPROVED)
        self.assertEqual(stale.state_version, 1)
        stale.notes = "reviewed"
        stale.save(update_fields=["notes"])
        stale.publish(Mock())
        self.assertEqual(Article.objects.get().state, "published")

    def test_nullable_and_legacy_states_remain_readable(self):
        Article.objects.create(pk="one", state=None)
        self.assertIsNone(Article.objects.get().state)
        Article.objects.update(state="archived")
        article = Article.objects.get()
        self.assertEqual(article.state, "archived")
        self.assertFalse(article.approve.can_proceed())

    def test_explicit_primary_key_requires_an_insert(self):
        article = Article(pk="one")
        with self.assertRaisesRegex(ValueError, "force_insert=True"):
            article.save()
        article.save(force_insert=True)
        article.approve()
        with self.assertRaisesRegex(ValueError, "force_insert=True"):
            Article(pk="one").save()
        self.assertEqual(Article.objects.get().state, "approved")


class DurableFieldTests(TransactionTestCase):
    databases = {"default", "secondary"}

    def setUp(self):
        self.payment = Payment.objects.create()

    def test_guards_are_combined_and_checked_on_every_write(self):
        p = self.payment
        provider = Mock()
        self.assertTrue(p.dispatch.can_proceed())  # Preview checks conditions only.
        Invoice.objects.create(payment=p, receipt="one")
        with self.assertRaises(ConcurrentTransition):
            p.dispatch(provider)  # Invoice exists, payment missing.
        Invoice.objects.all().delete()
        p.charge(lambda amount, key: "paid")
        with self.assertRaises(ConcurrentTransition):
            p.dispatch(provider)  # Payment exists, invoice missing.
        provider.assert_not_called()
        Invoice.objects.create(payment=p, receipt="two")

        def lose_invoice(key):
            Invoice.objects.all().delete()

        with self.assertRaises(ConcurrentTransition):
            p.dispatch(lose_invoice)  # Claim succeeded, completion lost its guard.
        p.refresh_from_db()
        key = p.shipping_key
        self.assertTrue(key)
        with self.assertRaises(ConcurrentTransition):
            p.dispatch.retry(key, provider)
        provider.assert_not_called()
        with self.assertRaises(ConcurrentTransition):
            p.dispatch.reconcile(key)
        Invoice.objects.create(payment=p, receipt="three")
        p.dispatch.reconcile(key)
        self.assertEqual(p.shipping, "sent")

    def test_guard_requires_a_correlated_expression(self):
        (rule,) = Payment.dispatch.get_transitions()
        with patch.object(rule, "guards", (lambda obj: True,)):
            with self.assertRaisesRegex(TypeError, "Exists"):
                self.payment.dispatch(Mock())
        self.assertIsNone(self.payment.shipping_key)

    def test_hook_catching_integrity_error_cannot_report_success(self):
        def broken_hook(payment):
            Invoice.objects.create(pk=1, payment=payment, receipt="first")
            try:
                Invoice.objects.create(pk=1, payment=payment, receipt="second")
            except IntegrityError:
                pass  # Transaction is still marked for rollback.

        p = self.payment
        with patch.object(Payment.capture._descriptor, "commit_hook", broken_hook):
            with self.assertRaises(transaction.TransactionManagementError):
                p.capture(lambda key: "paid")
        row = Payment.objects.get()
        self.assertEqual(
            (row.state, row.state_version, row.receipt), ("pending", 1, "")
        )
        self.assertTrue(row.state_key)
        self.assertEqual(
            (p.state, p.state_version, p.state_key), ("pending", 1, row.state_key)
        )
        self.assertFalse(Invoice.objects.exists())

    def test_hook_cannot_reload_uncommitted_state(self):
        payment = self.payment
        with patch.object(
            Payment.capture._descriptor, "commit_hook", Payment.refresh_from_db
        ):
            with self.assertRaisesRegex(ValueError, "refresh"):
                payment.capture(lambda key: "receipt")
        row = Payment.objects.get()
        self.assertTrue(row.state_key)
        self.assertEqual(
            (payment.state, payment.state_version, payment.state_key),
            ("pending", 1, row.state_key),
        )
        payment.refresh_from_db()
        self.assertEqual(payment.receipt, "")

    def test_callback_reads_committed_record_even_if_it_raises(self):
        seen = []

        def notify(payment):
            seen.append((payment.state, payment.state_version, payment.state_key))
            raise RuntimeError("after commit")

        def hook(payment):
            transaction.on_commit(lambda: notify(payment))

        p = self.payment
        with patch.object(Payment.capture._descriptor, "commit_hook", hook):
            with self.assertRaisesRegex(RuntimeError, "after commit"):
                p.capture(lambda key: "paid")
        self.assertEqual(seen, [("paid", 2, None)])
        self.assertEqual((p.state, p.state_version, p.state_key), ("paid", 2, None))
        self.assertEqual(Payment.objects.get().state, "paid")
        p.ship()  # Its full-row comparison must see the committed receipt.

    def test_result_before_claim_is_a_local_error(self):
        provider = Mock()
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.payment.premature_result(provider)
        provider.assert_not_called()
        self.assertTrue(Payment.objects.filter(Payment.state.ready("pending")).exists())
        stored = Payment.objects.get()
        self.assertEqual((stored.state_version, stored.receipt), (0, ""))

    def test_binary_snapshot_on_load_and_completion(self):
        payment = Payment.objects.create(attachment=memoryview(b"input"))
        output = bytearray(b"output")
        payment.upload(memoryview(output))
        output[0] = ord("O")
        with self.assertRaisesRegex(ValueError, "attachment"):
            payment.send_attachment()
        payment.refresh_from_db()
        self.assertEqual(
            (payment.state, bytes(payment.attachment)), ("paid", b"output")
        )
        payment.send_attachment()

    def test_default_transition_skips_files_and_binary_fields(self):
        payment = Payment.objects.defer("attachment").get()
        Payment.objects.update(attachment=b"other")
        payment.charge(lambda amount, key: "receipt")
        self.assertEqual(Payment.objects.get().attachment, b"other")
        doc = Document.objects.create(file="a.pdf")
        Document.objects.update(file="b.pdf")
        doc.finish()
        self.assertEqual(Document.objects.get().file.name, "b.pdf")

    def test_only_requires_the_whole_record_without_lazy_queries(self):
        partial = Payment.objects.only("state", "amount", "receipt").get()
        provider = Mock()
        with self.assertNumQueries(0):
            with self.assertRaisesRegex(ValueError, "state_version"):
                partial.capture.can_proceed()
            with self.assertRaisesRegex(ValueError, "state_version"):
                partial.capture(provider)
        provider.assert_not_called()
        full = Payment.objects.only(
            "state",
            "state_key",
            "state_version",
            "state_transition",
            "amount",
            "receipt",
        ).get()
        full.capture(lambda key: "confirmed")
        self.assertEqual(full.state, "paid")

    def test_proxy_reports_unsupported_model(self):
        with self.assertRaisesRegex(ValueError, "proxy"):
            PaymentProxy.objects.get().ship()

    def test_json_number_to_boolean_is_a_change(self):
        p = Payment.objects.create(notes={"flags": [0], "tag": "ok"})
        p.notes["flags"][0] = False
        provider = Mock()
        with self.assertRaisesRegex(ValueError, "notes"):
            p.charge(provider)
        provider.assert_not_called()

        p.notes = {"tag": "ok", "flags": [0]}  # A different key order is equivalent.

        def charge(amount, key):
            p.notes["flags"][0] = False
            return "receipt"

        p.charge(charge)
        p.refresh_from_db()
        self.assertIs(p.notes["flags"][0], False)

    def test_json_result_does_not_lose_a_type_change(self):
        p = Payment.objects.create(notes={"send": 0})

        def charge(amount, key):
            p.notes["send"] = False
            return "receipt"

        p.charge(charge)
        p.refresh_from_db()
        self.assertIs(p.notes["send"], False)

    def test_ordinary_save_rollback_preserves_committed_snapshot(self):
        p = self.payment
        original = p.amount
        with transaction.atomic():
            p.amount = 50
            p.save(update_fields=["amount"])
            transaction.set_rollback(True)
        p.amount = original
        p.ship()
        self.assertEqual(Payment.objects.get().shipping, "sent")

    def test_snapshot_captures_saved_value_before_commit(self):
        p = self.payment
        with transaction.atomic():
            p.notes["x"] = 1
            p.save(update_fields=["notes"])
            p.notes["x"] = 2
        with self.assertRaisesRegex(ValueError, "notes"):
            p.ship()
        p.notes["x"] = 1
        p.ship()

    def test_json_null_and_sql_null(self):
        json_null = (
            models.JSONNull()
            if hasattr(models, "JSONNull")
            else models.Value(None, output_field=models.JSONField())
        )
        Payment.objects.update(meta=json_null)
        p = Payment.objects.get(meta__isnull=False)
        self.assertIsNone(p.meta)
        p.ship()
        self.assertTrue(
            Payment.objects.filter(shipping="sent", meta__isnull=False).exists()
        )
        Payment.objects.update(meta={"edited": True})
        provider = Mock()
        with self.assertRaises(ConcurrentTransition):
            p.charge(provider)
        provider.assert_not_called()

    def test_bulk_created_rows_use_generated_primary_keys(self):
        payment, stale = Payment.objects.bulk_create([Payment(), Payment()])
        if payment.pk is None:
            self.skipTest("Database does not return bulk-created IDs")

        payment.ship()
        payment.charge(lambda amount, key: "receipt")
        saved = Payment.objects.get(pk=payment.pk)
        self.assertEqual(
            (saved.shipping, saved.state, saved.receipt), ("sent", "paid", "receipt")
        )

        Payment.objects.filter(pk=stale.pk).update(amount=999)
        provider = Mock()
        with self.assertRaises(ConcurrentTransition):
            stale.charge(provider)
        provider.assert_not_called()

    def test_reloading_after_bulk_create_picks_up_edits_before_insert(self):
        payment = Payment()
        payment.amount = 250
        Payment.objects.bulk_create([payment])
        payment = Payment.objects.get(amount=250)
        payment.ship()
        self.assertEqual(payment.shipping, "sent")

    def test_callback_registered_after_save_sees_committed_input(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 250
            payment.save(update_fields=["amount"])
            transaction.on_commit(payment.ship)
        self.assertEqual(Payment.objects.get().shipping, "sent")

    def test_ready_matches_only_unclaimed_rows_in_requested_state(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.charge(Mock(side_effect=TimeoutError))
        Payment.objects.create().charge(lambda *a, **kw: "receipt")
        ready = Payment.objects.create()
        self.assertEqual(
            list(Payment.objects.filter(Payment.state.ready("pending"))), [ready]
        )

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

        self.assertTrue(payment.charge.is_durable)
        payment.charge(charge)
        payment.refresh_from_db()
        self.assertIs(payment.state, Payment.Status.PAID)
        self.assertEqual((payment.state_key, payment.state_transition), (None, None))
        self.assertEqual((payment.state_version, payment.receipt), (2, "ch_1"))
        self.assertEqual(payment.shipping_version, 0)

    def test_nested_call_on_a_different_field_is_allowed(self):
        payment = self.payment

        def charge(amount, *, key):
            payment.ship()
            return "paid"

        payment.charge(charge)
        payment.refresh_from_db()
        self.assertEqual((payment.state, payment.shipping), ("paid", "sent"))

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

    def test_alternative_reconciliation_skips_the_interrupted_commit_hook(self):
        with self.assertRaises(TimeoutError):
            self.payment.capture(Mock(side_effect=TimeoutError))
        self.payment.capture.reconcile(self.payment.state_key, via=self.payment.fail)
        self.assertEqual(Payment.objects.get().state, "failed")
        self.assertFalse(Invoice.objects.exists())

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
        with self.assertRaisesRegex(ValueError, "notes"):
            p.charge(provider)
        provider.assert_not_called()

    def test_stale_save_and_assignment(self):
        stale = Payment.objects.get()
        self.payment.charge(lambda *a, **kw: "receipt")
        with self.assertRaises(AttributeError):
            stale.state = "failed"
        with self.assertNumQueries(0):
            stale.save()
        with self.assertRaises(ValueError):
            stale.save(update_fields=["state_key"])
        stale.notes["saved"] = True
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(
            (stale.state, stale.receipt, stale.state_version), ("paid", "receipt", 2)
        )
        self.assertEqual(stale.notes, {"saved": True})

    def test_partial_save_preserves_active_claim(self):
        stale = Payment.objects.get()
        with self.assertRaises(TimeoutError):
            self.payment.charge(Mock(side_effect=TimeoutError))
        stale.amount = 100
        stale.notes = {"review": True}
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.state_key, self.payment.state_key)
        self.assertEqual((stale.state_transition, stale.state_version), ("charge", 1))
        self.assertEqual(stale.notes, {"review": True})

    def test_save_tracks_nested_json_types_and_publishes_after_commit(self):
        payment = Payment.objects.create(notes={"n": [0]})
        payment.notes["n"][0] = False
        payment.save()
        self.assertIs(Payment.objects.get(pk=payment.pk).notes["n"][0], False)
        payment.ship()

    def test_repeated_save_can_restore_value_in_one_transaction(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 250
            payment.save()
            payment.amount = 100
            payment.save()
        self.assertEqual(Payment.objects.get().amount, 100)
        payment.ship()

    def test_refresh_after_save_is_the_snapshot_at_commit(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 250
            payment.save()
            Payment.objects.update(amount=999)
            payment.refresh_from_db()
            transaction.on_commit(payment.fail)
        self.assertEqual(payment.amount, 999)
        self.assertEqual(Payment.objects.get().state, "failed")

    def test_partial_refresh_replaces_pending_value_before_next_save(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 250
            payment.save()
            Payment.objects.update(amount=999)
            payment.refresh_from_db(fields=["amount"])
            payment.amount = 250
            payment.save()
        self.assertEqual(Payment.objects.get().amount, 250)

    def test_savepoint_rollback_discards_refresh(self):
        payment = self.payment
        with transaction.atomic():
            with transaction.atomic():
                Payment.objects.update(amount=999)
                payment.refresh_from_db()
                transaction.set_rollback(True)
            payment.save()
        self.assertEqual(Payment.objects.get().amount, 999)

    def test_save_after_rollback_retries_the_change(self):
        payment = self.payment
        payment.amount = 250
        with transaction.atomic():
            payment.save()
            transaction.set_rollback(True)
        self.assertEqual(Payment.objects.get().amount, 100)
        with transaction.atomic():
            payment.save()
        self.assertEqual(Payment.objects.get().amount, 250)
        payment.ship()

    def test_nested_rollback_discards_only_the_inner_write(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 200
            payment.save()
            with transaction.atomic():
                payment.amount = 250
                payment.save()
                transaction.set_rollback(True)
            self.assertEqual(Payment.objects.get().amount, 200)
            payment.save()
            self.assertEqual(Payment.objects.get().amount, 250)
        payment.ship()

    def test_released_savepoint_still_counts_until_outer_commit(self):
        with transaction.atomic():
            with transaction.atomic():
                self.payment.amount = 250
                self.payment.save()
            self.payment.amount = 100
            self.payment.save()
        self.assertEqual(Payment.objects.get().amount, 100)
        self.payment.ship()

    def test_pending_saves_are_scoped_to_the_write_connection(self):
        payment = self.payment
        Payment.objects.using("secondary").create(pk=payment.pk)
        with transaction.atomic():
            payment.amount = 250
            payment.save()
            payment.save(using="secondary")
            self.assertEqual(Payment.objects.using("secondary").get().amount, 250)
            transaction.set_rollback(True)
        self.assertEqual(Payment.objects.get().amount, 100)

    def test_deferred_save_only_writes_assigned_fields(self):
        payment = Payment.objects.only("pk", "amount").get()
        payment.notes = {"ok": True}
        with self.assertNumQueries(1):
            payment.save()
        self.assertEqual(Payment.objects.get().notes, {"ok": True})

    def test_deferred_custom_save_accepts_foreign_key_name(self):
        Refund.objects.create(payment=self.payment)
        refund = Refund.objects.defer("state").get()
        other = Payment.objects.create()
        refund.payment = other
        refund.note = "unsaved"
        refund.save()
        saved = Refund.objects.get()
        self.assertEqual((saved.payment_id, saved.note), (other.pk, ""))

    def test_save_during_transition_cannot_publish_partial_results(self):
        def charge(amount, *, key):
            self.payment.receipt = "partial"
            self.payment.save()

        with self.assertRaisesRegex(ValueError, "transition"):
            self.payment.charge(charge)
        stored = Payment.objects.get()
        self.assertEqual(stored.receipt, "")
        self.assertTrue(stored.state_key)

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
                state = FSMField(default="pending", durable=True)
                state_key = models.CharField(max_length=20)


class SchemaTests(TransactionTestCase):
    @isolate_apps("testapp")
    def test_enable_on_existing_table(self):
        class Existing(models.Model):
            state = FSMField(default="new", durable=True)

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
            self.assertTrue(Existing._meta.get_field("state").clone().durable)
            self.assertEqual(len(Existing._meta.indexes), 1)
            historical = current.apps.get_model("testapp", "Existing").objects.get()
            historical.refresh_from_db()
            historical.state = "renamed"
            historical.save()
            self.assertEqual(Existing.objects.get().state, "renamed")
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Existing)
