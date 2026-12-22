from contextlib import contextmanager
from datetime import datetime, timezone
from io import StringIO
from threading import Lock
from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.files.uploadedfile import TemporaryUploadedFile
from django.core.management import call_command
from django.core.serializers import serialize
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.functions import Now
from django.db.models.signals import class_prepared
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

from . import ignore_concurrent_transition_deprecation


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

    @state.transition(
        source=Status.PENDING,
        target=Status.PAID,
        inputs=["amount"],
        results=["receipt"],
    )
    def charge(self, stripe):
        self.receipt = stripe(self.amount, key=self.charge.key)

    @state.transition(source=Status.PENDING, target=Status.FAILED)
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

    @shipping.transition(source="new", target="sent", inputs=["attachment"])
    def send_attachment(self):
        pass

    @shipping.transition(source="new", target="sent", inputs=["meta"])
    def send_metadata(self):
        pass

    @transition(field="state", source="pending", target="paid", results=["receipt"])
    def early_result(self, provider):
        self.receipt = "local"
        provider(self.early_result.key)

    @shipping.transition(
        source="new", target="sent", inputs=("notes",), results=("notes",)
    )
    def amend_notes(self):
        self.notes["send"] = False

    def no_receipt(self):
        return models.Exists(
            Payment.objects.filter(pk=models.OuterRef("pk"), receipt="")
        )

    @transition(
        field="state",
        source="pending",
        target="paid",
        inputs=["amount"],
        results=["receipt"],
        guards=[no_receipt],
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

    @shipping.transition(source="new", target="sent")
    def ship(self):
        self.notes = {"sent": True}

    @shipping.transition(
        source="new", target="sent", conditions=[lambda obj: obj.ship.can_proceed()]
    )
    def express_ship(self):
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


class CustomStateField(FSMField):
    def pre_save(self, instance, add):
        return super().pre_save(instance, add)


class CustomJob(models.Model):
    state = CustomStateField(default="new", durable=True)
    note = models.CharField(max_length=80, blank=True)


class ServerDefaults(models.Model):
    state = FSMField(db_default="new", durable=True)
    note = models.CharField(max_length=80, blank=True)

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        if fields is None:
            self.refresh_from_db(using=using, fields=["note"])
        return super().refresh_from_db(using=using, fields=fields, **kwargs)


class StoredValueTests(TransactionTestCase):
    def test_db_default_writeback_and_nested_refresh(self):
        row = ServerDefaults.objects.create()
        if connection.features.can_return_columns_from_insert:
            self.assertEqual(row.state, "new")
        ServerDefaults.objects.filter(pk=row.pk).update(note="saved")
        row.refresh_from_db()
        self.assertEqual((row.state, row.note), ("new", "saved"))
        with self.assertRaises(AttributeError):
            row.state = "changed"
        row.full_clean()
        self.assertEqual(row.state, "new")

    def test_update_or_create_with_a_custom_pre_save_preserves_the_claim(self):
        job = CustomJob()
        job.full_clean()
        job.save()
        CustomJob.objects.update(
            state="ready", state_version=1, state_key="worker", state_transition="start"
        )
        _, created = CustomJob.objects.update_or_create(
            pk=job.pk, defaults={"note": "edited"}
        )
        self.assertFalse(created)
        job.save(update_fields=["state"])
        with self.assertRaises(ValueError):
            job.save(update_fields=["state_key"])
        job.refresh_from_db()
        self.assertEqual(
            (job.note, job.state, job.state_version, job.state_key),
            ("edited", "ready", 1, "worker"),
        )

    def test_db_default_bulk_create_accepts_explicit_and_generated_values(self):
        ServerDefaults.objects.bulk_create(
            [ServerDefaults(), ServerDefaults(state="imported")]
        )
        self.assertCountEqual(
            ServerDefaults.objects.values_list("state", flat=True), ["new", "imported"]
        )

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

    def test_unlisted_timestamp_does_not_block_claim(self):
        created = datetime(2026, 1, 1, microsecond=123000, tzinfo=timezone.utc)
        payment = TimedPayment.objects.create(created=created)
        TimedPayment.objects.update(created=created.replace(microsecond=123001))
        payment.charge(lambda amount, key: "paid")
        payment.refresh_from_db()
        self.assertEqual(payment.created.microsecond, 123001)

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

    def test_explicit_json_input_blocks_a_competing_change(self):
        payment = Payment.objects.create(notes={"flag": 1})
        Payment.objects.update(notes={"flag": True})
        with self.assertRaises(ConcurrentTransition):
            payment.amend_notes()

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
    @state.transition(source="new", target="cancelled")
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
        fields = kwargs.get("update_fields")
        if fields and "title" in fields:
            fields.append("slug")
        super().save(*args, **kwargs)

    @moderation.transition(source="draft", target="approved")
    def approve(self):
        pass

    @state.transition(source="new", target="done")
    def finish(self):
        pass

    @state.transition(source="new", target="done", results=["file"])
    def attach(self, value):
        self.file = value

    @state.transition(source="new", target="done", results=["file"])
    def clear_file(self, reread):
        self.file.delete(save=False)
        if reread:
            return self.file


class WrappedPayment(Payable):
    def fail(self):
        return super().fail()


class DocumentTests(TransactionTestCase):
    def test_custom_save_can_extend_update_fields(self):
        doc = Document.objects.create()
        doc.title = "Updated"
        doc.save(update_fields=["title"])
        self.assertEqual(Document.objects.get().slug, "updated")

    def test_custom_save_computes_slug(self):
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

    def test_refresh_includes_ordinary_protected_field(self):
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

    def test_deleted_file_result_clears_the_stored_name(self):
        for reread in (False, True):
            with (
                self.subTest(reread=reread),
                patch.object(
                    Document.file.field, "storage", Mock(spec=Storage)
                ) as storage,
            ):
                doc = Document.objects.create(file="old.pdf")
                doc.clear_file(reread)
                storage.delete.assert_called_once_with("old.pdf")
                doc.refresh_from_db()
                self.assertEqual((doc.file.name, doc.state), ("", "done"))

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


with ignore_concurrent_transition_deprecation():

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
        with self.assertNumQueries(1):
            article.save()
        self.assertGreater(article.updated, created)
        article.notes = "edited"
        article.save()
        article.refresh_from_db()
        self.assertGreater(article.updated, created)
        article.publish(Mock())

    def test_on_commit_can_start_the_next_transition_on_the_same_instance(self):
        article = Article.objects.create(pk="one")
        notify = Mock()

        def publish():
            self.assertTrue(article.publish.can_proceed())
            available = article.get_available_state_transitions()
            self.assertEqual([rule.name for rule in available], ["publish"])
            article.publish(notify)

        def hook(obj):
            transaction.on_commit(publish)

        with patch.object(Article.approve._descriptor, "commit_hook", hook):
            article.approve()
        notify.assert_called_once_with()
        for obj in (article, Article.objects.get()):
            self.assertEqual((obj.state, obj.state_version), ("published", 2))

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

    def test_explicit_primary_key_uses_normal_insert_and_update(self):
        Payment(pk=300, amount=100).save()
        payment = Payment.objects.get(pk=300)
        payment.charge(lambda amount, key: "receipt")
        Payment(pk=300, amount=200).save()
        payment.refresh_from_db()
        self.assertEqual(
            (payment.amount, payment.state, payment.state_version), (200, "paid", 2)
        )


class DurableFieldTests(TransactionTestCase):
    databases = {"default", "secondary"}

    def setUp(self):
        self.payment = Payment.objects.create()

    def test_copy_cannot_inherit_an_active_key(self):
        with self.assertRaises(TimeoutError):
            self.payment.charge(Mock(side_effect=TimeoutError))
        key = self.payment.state_key
        copy = Payment.objects.get()
        copy.pk = None
        with self.assertRaisesRegex(ValueError, "active durable operation"):
            copy.save()
        copy._state.adding = True
        with self.assertRaisesRegex(ValueError, "active durable operation"):
            copy.save()
        with self.assertRaisesRegex(ValueError, "active durable operation"):
            Payment.objects.bulk_create([copy])
        self.assertEqual(Payment.objects.get().state_key, key)
        self.payment.receipt = "confirmed"
        self.payment.charge.reconcile(key)
        self.assertEqual(Payment.objects.get().state, "paid")

    def test_update_fields_iterator_survives_validation(self):
        self.payment.amount = 7
        self.payment.save(update_fields=iter(["amount"]))
        self.assertEqual(Payment.objects.get().amount, 7)
        with self.assertRaises(ValueError):
            self.payment.save(update_fields=iter(["amount", "state_key"]))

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
        for guard in (lambda obj: True, lambda obj: ~models.Value(True)):
            with patch.object(rule, "guards", (guard,)):
                with self.assertRaisesRegex(TypeError, "Exists"):
                    self.payment.dispatch(Mock())
        self.assertIsNone(self.payment.shipping_key)

    def test_negated_exists_checked_before_claim_and_completion(self):
        p = self.payment
        (rule,) = Payment.dispatch.get_transitions()
        provider = Mock()
        with patch.object(rule, "guards", (lambda obj: ~obj.has_invoice(),)):
            Invoice.objects.create(payment=p, receipt="first")
            with self.assertRaises(ConcurrentTransition):
                p.dispatch(provider)
            provider.assert_not_called()
            self.assertIsNone(p.shipping_key)
            Invoice.objects.all().delete()
            with self.assertRaises(ConcurrentTransition):
                p.dispatch(
                    lambda key: Invoice.objects.create(payment=p, receipt="late")
                )
            p.refresh_from_db()
            self.assertTrue(p.shipping_key)
            self.assertEqual(p.shipping, "new")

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
        p.ship()

    def test_claim_never_writes_declared_results(self):
        def check_claim(key):
            row = Payment.objects.get()
            self.assertEqual((row.state_key, row.receipt), (key, ""))

        self.payment.early_result(check_claim)
        self.assertEqual(Payment.objects.get().receipt, "local")

    def test_binary_input_compared_at_transition_start(self):
        payment = Payment.objects.create(attachment=memoryview(b"input"))
        output = bytearray(b"output")
        payment.upload(memoryview(output))
        output[0] = ord("O")
        with self.assertRaises(ConcurrentTransition):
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

    def test_condition_can_check_another_transition_on_the_same_field(self):
        self.assertTrue(self.payment.express_ship.can_proceed())
        self.payment.express_ship()
        self.assertEqual(Payment.objects.get().shipping, "sent")

    def test_proxy_reports_unsupported_model(self):
        proxy = PaymentProxy.objects.get()
        self.assertFalse(proxy.ship.can_proceed())
        with self.assertRaisesRegex(ValueError, "proxy"):
            proxy.ship()

    def test_mutable_input_is_frozen_before_the_body(self):
        p = Payment.objects.create(notes={"send": 0})
        p.amend_notes()
        self.assertIs(Payment.objects.get(pk=p.pk).notes["send"], False)

    def test_transition_after_rollback_and_restoring_input(self):
        p = self.payment
        original = p.amount
        with transaction.atomic():
            p.amount = 50
            p.save(update_fields=["amount"])
            transaction.set_rollback(True)
        p.amount = original
        p.ship()
        self.assertEqual(Payment.objects.get().shipping, "sent")

    def test_transition_rejects_an_unsaved_edit_after_commit(self):
        p = self.payment
        with transaction.atomic():
            p.notes["x"] = 1
            p.save(update_fields=["notes"])
            p.notes["x"] = 2
        with self.assertRaises(ConcurrentTransition):
            p.amend_notes()
        p.refresh_from_db()
        self.assertEqual(p.notes, {"x": 1})
        p.amend_notes()

    @staticmethod
    def json_null():
        return (
            models.JSONNull()
            if hasattr(models, "JSONNull")
            else models.Value(None, output_field=models.JSONField())
        )

    def test_json_input_matches_both_nulls_and_rejects_a_concurrent_edit(self):
        for value in (None, self.json_null()):
            with self.subTest(value=value):
                payment = Payment.objects.create(meta=value)
                payment.refresh_from_db()
                self.assertIsNone(payment.meta)
                payment.send_metadata()
                stored = Payment.objects.filter(pk=payment.pk, shipping="sent")
                self.assertTrue(stored.filter(meta__isnull=value is None).exists())

        Payment.objects.filter(pk=self.payment.pk).update(meta={})
        with self.assertRaises(ConcurrentTransition):
            self.payment.send_metadata()

    def test_unlisted_json_null_and_concurrent_edit_are_preserved(self):
        Payment.objects.update(meta=self.json_null())
        p = Payment.objects.get(meta__isnull=False)
        self.assertIsNone(p.meta)
        p.ship()
        self.assertTrue(
            Payment.objects.filter(shipping="sent", meta__isnull=False).exists()
        )
        Payment.objects.update(meta={"edited": True})
        p.charge(lambda amount, key: "receipt")
        self.assertEqual(Payment.objects.get().meta, {"edited": True})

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

    def test_recovery_binds_key_to_the_claimed_method(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.charge(Mock(side_effect=TimeoutError))
        key = p.state_key
        provider = Mock()
        with self.assertRaises(RecoveryConflict):
            p.capture.retry(key, provider)
        with self.assertRaises(RecoveryConflict):
            p.capture.reconcile(key)
        provider.assert_not_called()
        p.receipt = "verified"
        p.notes = {"local": True}
        p.charge.reconcile(key)
        p.refresh_from_db()
        self.assertEqual((p.state, p.receipt, p.notes), ("paid", "verified", {}))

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

    def _renew_capture(self, key):
        # Only the version changes. The second attempt also loses its reply.
        fresh = Payment.objects.get(pk=self.payment.pk)
        provider = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            fresh.capture.retry(key, provider)
        provider.assert_called_once_with(key)
        self.assertEqual(fresh.state_version, 2)

    def _assert_renewed_capture(self, key):
        row = Payment.objects.get(pk=self.payment.pk)
        self.assertEqual(
            (row.state, row.state_version, row.state_key, row.state_transition),
            ("pending", 2, key, "capture"),
        )
        self.assertEqual(row.receipt, "")
        self.assertFalse(Invoice.objects.exists())

    def test_retry_hook_rollback_preserves_renewal(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.capture(Mock(side_effect=TimeoutError))
        key = p.state_key
        stale = Payment.objects.get(pk=p.pk)

        def missing_receipt(retry_key):
            self.assertEqual(retry_key, key)
            self.assertTrue(transaction.get_autocommit())
            self._assert_renewed_capture(key)
            return ""

        p.receipt = "unverified"
        with self.assertRaisesRegex(ValueError, "Missing receipt"):
            p.capture.retry(key, missing_receipt)
        self._assert_renewed_capture(key)
        self.assertEqual((p.state, p.state_version, p.state_key), ("pending", 2, key))

        stale.receipt = "late"
        with self.assertRaises(ConcurrentTransition):
            stale.capture.reconcile(key)
        p.receipt = "verified"
        p.capture.reconcile(key)
        self.assertEqual((p.state, p.state_version, p.state_key), ("paid", 3, None))
        self.assertEqual(Invoice.objects.get(payment=p).receipt, "verified")

    def test_late_response_cannot_complete_a_renewed_capture(self):
        def delayed(key):
            self._renew_capture(key)
            return "late"

        with self.assertRaises(ConcurrentTransition):
            self.payment.capture(delayed)
        self._assert_renewed_capture(self.payment.state_key)

    def test_stale_retry_cannot_send_after_renewal(self):
        with self.assertRaises(TimeoutError):
            self.payment.capture(Mock(side_effect=TimeoutError))
        key = self.payment.state_key
        self._renew_capture(key)
        provider = Mock(return_value="late")
        with self.assertRaises(ConcurrentTransition):
            self.payment.capture.retry(key, provider)
        provider.assert_not_called()
        self._assert_renewed_capture(key)

    def test_stale_reconcile_cannot_complete_a_renewed_capture(self):
        with self.assertRaises(TimeoutError):
            self.payment.capture(Mock(side_effect=TimeoutError))
        key = self.payment.state_key
        self._renew_capture(key)
        self.payment.receipt = "late"
        with self.assertRaises(ConcurrentTransition):
            self.payment.capture.reconcile(key)
        self._assert_renewed_capture(key)

    def test_state_only_transition_ignores_all_business_fields(self):
        p = self.payment
        p.amount = 999
        Payment.objects.update(notes={"other": True}, amount=50)
        with CaptureQueriesContext(connection) as queries:
            p.ship()
        updates = [q["sql"] for q in queries if q["sql"].startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        for name in ("amount", "notes", "receipt", "state_version"):
            self.assertNotIn(f'"{name}"', updates[0])
        p.refresh_from_db()
        self.assertEqual((p.shipping, p.notes, p.amount), ("sent", {"other": True}, 50))

    def test_refresh_does_not_replace_input_during_charge(self):
        p = self.payment

        def charge(amount, *, key):
            Payment.objects.filter(pk=p.pk).update(amount=amount + 1)
            p.refresh_from_db(fields=["amount"])
            return "old amount"

        with self.assertRaises(ConcurrentTransition):
            p.charge(charge)
        p.refresh_from_db()
        self.assertEqual((p.amount, p.receipt, p.state), (101, "", "pending"))
        self.assertTrue(p.state_key)

    def test_only_selected_columns_are_copied_at_transition_start(self):
        with patch("django_fsm.fields.deepcopy", wraps=lambda v: v) as snapshot:
            p = Payment.objects.get()
            p.refresh_from_db()
            p.save()
            snapshot.assert_not_called()
            p.capture(lambda key: "receipt")
        snapshot.assert_called_once_with(100)

    def test_stale_save_and_assignment(self):
        stale = Payment.objects.get()
        self.payment.charge(lambda *a, **kw: "receipt")
        with self.assertRaises(AttributeError):
            stale.state = "failed"
        stale.notes["saved"] = True
        with self.assertRaises(ValueError):
            stale.save(update_fields=["notes", "state_key"])
        stale.save(update_fields=["notes"])
        stale.refresh_from_db()
        self.assertEqual(
            (stale.state, stale.receipt, stale.state_version), ("paid", "receipt", 2)
        )
        self.assertEqual(stale.notes, {"saved": True})

    def test_ordinary_save_preserves_only_workflow_columns(self):
        stale = Payment.objects.get()
        self.payment.charge(lambda *a, **kw: "receipt")
        stale.receipt = "ordinary edit"
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(
            (stale.state, stale.state_version, stale.receipt),
            ("paid", 2, "ordinary edit"),
        )

    def test_update_or_create_preserves_active_claim(self):
        p = self.payment
        with self.assertRaises(TimeoutError):
            p.charge(Mock(side_effect=TimeoutError))
        edited, created = Payment.objects.update_or_create(
            pk=p.pk, defaults={"notes": {"review": True}}
        )
        self.assertFalse(created)
        edited.refresh_from_db()
        self.assertEqual((edited.state_key, edited.state_version), (p.state_key, 1))
        self.assertEqual(edited.notes, {"review": True})

    def test_ordinary_save_preserves_active_claim(self):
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

    def test_loaddata_only_sets_workflow_columns_on_insert(self):
        payment = self.payment
        with self.assertRaises(TimeoutError):
            payment.charge(Mock(side_effect=TimeoutError))
        new_pk = payment.pk + 1
        rows = [
            Payment(pk=pk, state="paid", state_version=2, receipt="fixture")
            for pk in (payment.pk, new_pk)
        ]
        with patch("sys.stdin", StringIO(serialize("json", rows))):
            call_command("loaddata", "-", format="json", verbosity=0)

        saved = Payment.objects.order_by("pk").values_list(
            "state", "state_version", "state_key", "state_transition", "receipt"
        )
        self.assertEqual(
            list(saved),
            [
                ("pending", 1, payment.state_key, "charge", "fixture"),
                ("paid", 2, None, None, "fixture"),
            ],
        )

    def test_saved_json_used_by_next_transition(self):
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

    def test_refresh_before_transition_on_commit(self):
        payment = self.payment
        with transaction.atomic():
            payment.amount = 250
            payment.save()
            Payment.objects.update(amount=999)
            payment.refresh_from_db()
            transaction.on_commit(payment.fail)
        self.assertEqual(payment.amount, 999)
        self.assertEqual(Payment.objects.get().state, "failed")

    def test_partial_refresh_before_next_save(self):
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

    def test_ordinary_saves_on_different_connections(self):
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
        payment = Payment.objects.only("pk", "amount", "state", "state_key").get()
        with self.assertRaises(TimeoutError):
            self.payment.charge(Mock(side_effect=TimeoutError))
        payment.notes = {"ok": True}
        with self.assertNumQueries(1):
            payment.save()
        saved = Payment.objects.get()
        self.assertEqual(saved.notes, {"ok": True})
        self.assertEqual(saved.state_key, self.payment.state_key)
        self.assertEqual((saved.state_transition, saved.state_version), ("charge", 1))

    def test_ordinary_save_sends_signals_even_without_edits(self):
        before, after = Mock(), Mock()
        for signal, receiver in (
            (models.signals.pre_save, before),
            (models.signals.post_save, after),
        ):
            signal.connect(receiver, sender=Payment)
            self.addCleanup(signal.disconnect, receiver, sender=Payment)
        self.payment.save()
        for receiver in (before, after):
            receiver.assert_called_once()
            self.assertIs(receiver.call_args.kwargs["instance"], self.payment)
            self.assertIsNone(receiver.call_args.kwargs["update_fields"])
        self.assertFalse(after.call_args.kwargs["created"])

    def test_deferred_custom_save_accepts_foreign_key_name(self):
        Refund.objects.create(payment=self.payment)
        refund = Refund.objects.defer("state").get()
        other = Payment.objects.create()
        refund.payment = other
        refund.note = "unsaved"
        refund.save()
        saved = Refund.objects.get()
        self.assertEqual((saved.payment_id, saved.note), (other.pk, ""))

    def test_explicit_business_save_during_transition_remains_independent(self):
        def charge(amount, *, key):
            self.payment.notes = {"started": True}
            self.payment.save(update_fields=["notes"])
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.payment.charge(charge)
        stored = Payment.objects.get()
        self.assertEqual(stored.notes, {"started": True})
        self.assertEqual(stored.receipt, "")
        self.assertTrue(stored.state_key)

    def test_no_io_on_deferred_unsaved_nested_or_invalid(self):
        provider = Mock()
        with self.assertRaises(ValueError):
            Payment().charge(provider)
        with transaction.atomic(), self.assertRaises(RuntimeError):
            self.payment.charge(provider)
        partial = Payment.objects.defer("amount").get()
        with self.assertRaisesRegex(ValueError, "amount"):
            partial.charge(provider)
        with self.assertRaisesRegex(ValueError, "user__id"):
            self.payment.invalid()
        provider.assert_not_called()
        partial.ship()

    def test_load_from_write_database(self):
        provider = Mock()
        with patch("django.db.router.db_for_write", return_value="secondary"):
            with self.assertRaisesRegex(ValueError, "write database"):
                self.payment.charge(provider)
        provider.assert_not_called()

    async def test_async_local_transition(self):
        await self.payment.async_ship()
        await self.payment.arefresh_from_db()
        self.assertEqual(self.payment.shipping, "sent")
        self.assertEqual(self.payment.shipping_version, 1)

    def test_unsupported_transition_modes(self):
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
    def test_preparation_does_not_leave_model_signal_receivers(self):
        from django_fsm.fields import _prepare_durable_model

        class Base(models.Model):
            state = FSMField(default="new", durable=True)

            class Meta:
                abstract = True

        class Job(Base):
            delivery = FSMField(default="new", durable=True)

        self.assertIn("state_version", Job._fsm_columns)
        self.assertIn("delivery_version", Job._fsm_columns)
        state = ProjectState()
        state.add_model(ModelState.from_model(Job))
        historical = state.apps.get_model("testapp", "Job")
        for model in (Base, Job, historical):
            with self.subTest(model=model):
                self.assertFalse(
                    class_prepared.disconnect(_prepare_durable_model, sender=model)
                )

        class Plain(FSMModelMixin, models.Model):
            state = FSMField(default="new", protected=True)

        # Simulate a stale receiver matching a reused sender ID on Django 5.2.
        _prepare_durable_model(Plain)
        self.assertFalse(hasattr(Plain, "_fsm_columns"))
        self.assertIs(Plain.save, models.Model.save)
        self.assertIs(Plain.refresh_from_db, FSMModelMixin.refresh_from_db)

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
