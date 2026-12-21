"""The same checkout actions from Django admin and a Viewflow detail page."""

from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.db import connection, models, transaction
from django.test import RequestFactory, override_settings
from django.urls import path, reverse
from django_fsm import (
    FSMField,
    State,
    StateData,
    TransitionNotAllowed,
    chart,
    transition,
)
from django_fsm.admin import FlowAdminMixin

from tests.example_support import ExampleTestCase
from .admin import VersionCheckedForm
from .models import Checkout

requires_viewflow = skipUnless(
    find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
)


class CheckoutActions:
    flow_state = Checkout.state

    def get_transition_fields(self, request, obj, slug):
        return ["note"] if slug == "reserve" else []


class CheckoutAdmin(CheckoutActions, FlowAdminMixin, admin.ModelAdmin):
    pass


class Approval(models.Model):
    state = FSMField(default="new", durable=True)
    note = models.CharField(max_length=80, blank=True)

    @transition(
        field=state,
        source="+",
        target="approved",
        conditions=[lambda obj: obj.note != "blocked"],
        permission=lambda obj, user: obj.note != "restricted",
    )
    def approve(self):
        pass


class Publication(models.Model):
    class Status(models.TextChoices):
        NEW = "new", "New article"
        DRAFT = "draft", "Draft article"
        HIDDEN = "hidden", "Hidden article"
        REMOVED = "removed", "Removed article"

    state = FSMField(default=Status.NEW, choices=Status.choices, durable=True)

    @transition(field=state, source="*", target=Status.HIDDEN)
    def hide(self):
        pass

    @transition(field=state, source="+", target=Status.REMOVED)
    def remove(self):
        pass


class ApprovalProxy(Approval):
    class Meta:
        proxy = True


class ApprovalChild(Approval):
    pass


class ApprovalActions:
    def get_flow_state(self, request):
        return Approval.state

    def get_transition_fields(self, request, obj, slug):
        return ["note"]


class ApprovalAdmin(ApprovalActions, FlowAdminMixin, admin.ModelAdmin):
    pass


class CheckoutRouter:
    def db_for_read(self, model, **hints):
        if model is Checkout:
            return "replica"

    def db_for_write(self, model, **hints):
        if model is Checkout:
            return "default"


site = admin.AdminSite()
site.register(Checkout, CheckoutAdmin)
site.register([Approval, ApprovalProxy, ApprovalChild], ApprovalAdmin)
urlpatterns = [path("admin/", site.urls)]


@override_settings(ROOT_URLCONF=__name__)
class ActionTests(ExampleTestCase):
    databases = {"default", "replica"}

    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_superuser(username="staff")
        self.client.force_login(self.staff)
        self.order = Checkout.objects.create()
        self.reserve = reverse(
            "admin:checkout_checkout_transition", args=[self.order.pk, "reserve"]
        )

    def test_admin_commits_allowed_edits_before_the_call(self):
        from .services import reserve_stock

        def reserve(key, *, order):
            self.assertTrue(transaction.get_autocommit())
            row = Checkout.objects.get(pk=order)
            self.assertEqual((row.note, row.receipt, row.state_key), ("gift", "", key))
            return reserve_stock(key, order=order)

        with patch("tests.checkout.models.reserve_stock", reserve):
            response = self.client.post(
                self.reserve, {"note": "gift", "receipt": "bogus"}
            )
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "reserved")
        pay = reverse("admin:checkout_checkout_transition", args=[self.order.pk, "pay"])
        self.assertEqual(self.client.post(pay, {}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "paid")
        self.assertEqual(self.order.note, "gift")

    def test_admin_validates_version_inside_the_form_transaction(self):
        class CheckedForm(VersionCheckedForm):
            def clean(form):
                self.assertTrue(connection.in_atomic_block)
                return super().clean()

        with (
            patch.object(site.get_model_admin(Checkout), "form", CheckedForm),
            patch.object(
                connection.features, "supports_select_for_update_with_limit", False
            ),
        ):
            response = self.client.post(
                self.reserve, {"note": "gift", "seen_version": 0}
            )
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("reserved", "gift"))

    @requires_viewflow
    def test_admin_renders_version_and_rejects_a_stale_form(self):
        apps = list(settings.INSTALLED_APPS)
        if "viewflow" not in apps:
            apps.append("viewflow")
        with (
            self.settings(INSTALLED_APPS=apps),
            patch.object(site.get_model_admin(Checkout), "form", VersionCheckedForm),
        ):
            self.assertContains(self.client.get(self.reserve), 'name="seen_version"')
            response = self.client.post(
                self.reserve, {"note": "gift", "seen_version": 99}
            )
            self.assertContains(response, "Order changed. Reload before saving.")
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("new", ""))
        self.assertFalse(self.remote.calls("reserve"))

    def test_admin_requires_object_change_permission_even_for_open_transitions(self):
        obj = Approval.objects.create()
        url = reverse("admin:checkout_approval_transition", args=[obj.pk, "approve"])
        staff = User.objects.create_user(username="viewer", is_staff=True)
        self.assertTrue(obj.approve.has_perm(staff))
        self.client.force_login(staff)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"note": "edited"}).status_code, 403)
        self.client.force_login(self.staff)
        model_admin = site.get_model_admin(Approval)
        with patch.object(
            model_admin, "has_change_permission", return_value=False
        ) as check:
            self.assertEqual(self.client.post(url, {"note": "edited"}).status_code, 403)
            self.assertEqual(check.call_args.args[1], obj)
        obj.refresh_from_db()
        self.assertEqual((obj.state, obj.note), ("new", ""))

    def test_admin_rechecks_conditions_and_permission_before_committing(self):
        obj = Approval.objects.create()
        url = reverse("admin:checkout_approval_transition", args=[obj.pk, "approve"])
        for note in ("blocked", "restricted"):
            self.assertEqual(self.client.post(url, {"note": note}).status_code, 403)
            obj.refresh_from_db()
            self.assertEqual((obj.state, obj.state_version, obj.note), ("new", 0, ""))
        self.assertEqual(self.client.post(url, {"note": "ok"}).status_code, 302)
        obj.refresh_from_db()
        self.assertEqual((obj.state, obj.note), ("approved", "ok"))

    def test_admin_lists_plus_until_its_target_is_reached(self):
        obj = Approval.objects.create()
        model_admin = site.get_model_admin(Approval)
        state = model_admin._state_descriptor(None)
        actions = model_admin._transition_actions(state, obj, self.staff)
        self.assertEqual([rule.slug for rule, _, _ in actions], ["approve"])
        obj.approve()
        self.assertEqual(model_admin._transition_actions(state, obj, self.staff), [])

    def test_unsupported_models_cannot_submit_durable_edits(self):
        for model in (ApprovalProxy, ApprovalChild):
            with self.subTest(model=model):
                obj = model.objects.create()
                self.assertFalse(obj.approve.can_proceed())
                self.assertEqual(list(obj.get_available_state_transitions()), [])
                model_admin = site.get_model_admin(model)
                state = model_admin._state_descriptor(None)
                self.assertEqual(
                    model_admin._transition_actions(state, obj, self.staff), []
                )
                url = reverse(
                    f"admin:checkout_{model._meta.model_name}_transition",
                    args=[obj.pk, "approve"],
                )
                response = self.client.post(url, {"note": "edited"})
                self.assertEqual(response.status_code, 403)
                obj.refresh_from_db()
                self.assertEqual((obj.state, obj.note), ("new", ""))

    def test_chart_expands_plus_for_a_field_and_its_admin_descriptor(self):
        state = site.get_model_admin(Approval)._state_descriptor(None)
        for source in (Approval.state, state):
            with self.subTest(source=source):
                graph = chart(source)
                self.assertIn('"new" -> "approved"', graph)
                self.assertNotIn('"+"', graph)
                self.assertNotIn('"approved" -> "approved"', graph)

    def test_wildcards_keep_target_and_choice_only_labels(self):
        graph = chart(Publication.state)
        self.assertIn('"draft" -> "hidden"', graph)
        self.assertIn('"draft" -> "removed"', graph)
        for value, label in Publication.Status.choices:
            self.assertIn(f'"{value}" [label="{label}"]', graph)

    @requires_viewflow
    def test_standalone_chart_view_accepts_a_model_field(self):
        from django_fsm.views import FSMChartView

        class Chart(FSMChartView):
            flow_state = Publication.state

        self.assertEqual(
            Chart().get_context_data()["flow_chart"], chart(Publication.state)
        )

    def test_unchanged_form_does_not_save_the_model(self):
        model_admin = site.get_model_admin(Checkout)
        with patch.object(model_admin, "save_model") as save:
            self.assertEqual(
                self.client.post(self.reserve, {"note": ""}).status_code, 302
            )
            save.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "reserved")

    @requires_viewflow
    def test_admin_button_validation_and_permissions(self):
        change = reverse("admin:checkout_checkout_change", args=[self.order.pk])
        apps = list(settings.INSTALLED_APPS)
        if "viewflow" not in apps:
            apps.append("viewflow")
        with self.settings(INSTALLED_APPS=apps):
            self.assertContains(self.client.get(change), self.reserve)
            self.assertContains(self.client.get(self.reserve), 'name="note"')
            invalid = self.client.post(self.reserve, {"note": "x" * 201})
            self.assertContains(invalid, "errorlist")
            self.assertFalse(self.remote.calls("reserve"))
            self.client.post(self.reserve, {"note": "gift"})
            self.assertNotContains(self.client.get(change), self.reserve)
            # decline() is a local recovery step, with no UI permission.
            decline = reverse(
                "admin:checkout_checkout_transition", args=[self.order.pk, "decline"]
            )
            self.assertEqual(self.client.post(decline, {}).status_code, 403)
            self.order.refresh_from_db()
            self.assertEqual(self.order.state, "reserved")

    def test_claim_after_loading_blocks_stale_form_save(self):
        model_admin = site.get_model_admin(Checkout)
        submit = model_admin._submit_durable
        self.remote.timeout = "reserve"

        def competing_claim(*args):
            with self.assertRaises(TimeoutError):
                self.order.reserve()
            return submit(*args)

        with patch.object(model_admin, "_submit_durable", competing_claim):
            response = self.client.post(self.reserve, {"note": "too late"})
        self.assertContains(response, "Reload", status_code=409)
        row = Checkout.objects.get()
        self.assertEqual((row.note, row.state_key), ("", self.order.state_key))
        self.assertEqual(self.remote.calls("reserve"), [row.state_key])

    def test_external_getter_cannot_rebase_the_form_onto_a_new_version(self):
        # The getter reads a separate store, even on an old model instance.
        class Flow:
            state = State(str, durable=True)

            def __init__(self, order):
                self.order = order

            @state.getter()
            def read(self):
                return record

            @state.setter()
            def write(self, previous, current, transition):
                nonlocal record
                assert previous == record
                record = current

            @state.transition(source="new", target="new", permission=None)
            def reserve(self):
                calls.append(self.reserve.key)

        model_admin = site.get_model_admin(Checkout)
        submit = model_admin._submit_durable
        save = model_admin.save_model

        def compete_before_save(*args):
            Flow(self.order).reserve()
            return submit(*args)

        def compete_after_save(*args, **kwargs):
            save(*args, **kwargs)
            transaction.on_commit(Flow(self.order).reserve)

        for hook, compete, note, saved in (
            ("_submit_durable", compete_before_save, "stale", ""),
            ("_submit_durable", compete_before_save, "", ""),
            ("save_model", compete_after_save, "committed", "committed"),
        ):
            record = StateData("new")
            calls = []
            with (
                self.subTest(hook=hook, note=note),
                patch.object(model_admin, "get_flow_state", return_value=Flow.state),
                patch.object(model_admin, hook, compete),
            ):
                response = self.client.post(self.reserve, {"note": note})
                self.assertContains(response, "Reload", status_code=409)
                self.assertEqual((record.version, len(calls)), (2, 1))
                self.assertEqual(Checkout.objects.get().note, saved)

    def test_late_condition_failure_is_a_conflict_even_after_commit(self):
        model_admin = site.get_model_admin(Checkout)
        save = model_admin.save_model
        rule = next(iter(Checkout.reserve.get_transitions()))

        def save_then_revoke(*args, **kwargs):
            save(*args, **kwargs)
            transaction.on_commit(lambda: allowed.clear())

        for deferred in (False, True):
            allowed = [True]
            note = "deferred" if deferred else "immediate"
            with (
                self.subTest(deferred=deferred),
                patch.object(rule, "conditions", [lambda obj: bool(allowed)]),
                patch.object(model_admin, "save_model", save_then_revoke),
                patch.dict(connection.settings_dict, ATOMIC_REQUESTS=deferred),
            ):
                response = self.client.post(self.reserve, {"note": note})
                if deferred:
                    self.assertEqual(response.status_code, 302)
                    [warning] = get_messages(response.wsgi_request)
                    self.assertIn("Reload", str(warning))
                else:
                    self.assertContains(response, "Reload", status_code=409)
                self.order.refresh_from_db()
                self.assertEqual((self.order.note, self.order.state), (note, "new"))
                self.assertFalse(self.remote.calls("reserve"))

    def test_transition_body_errors_are_not_reported_as_form_conflicts(self):
        with (
            patch(
                "tests.checkout.models.reserve_stock", side_effect=TransitionNotAllowed
            ),
            self.assertRaises(TransitionNotAllowed),
        ):
            self.client.post(self.reserve, {"note": "gift"})

    def test_deferred_conflict_warns_after_the_form_commit(self):
        model_admin = site.get_model_admin(Checkout)
        submit = model_admin._submit_durable

        def compete_after_commit(*args):
            transaction.on_commit(self.order.reserve)
            return submit(*args)

        with (
            patch.dict(connection.settings_dict, ATOMIC_REQUESTS=True),
            patch.object(model_admin, "_submit_durable", compete_after_commit),
        ):
            response = self.client.post(self.reserve, {"note": "gift"})
        self.assertEqual(response.status_code, 302)
        messages = list(get_messages(response.wsgi_request))
        self.assertEqual(len(messages), 1)
        self.assertIn("Reload", str(messages[0]))
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("reserved", "gift"))
        self.assertEqual(len(self.remote.calls("reserve")), 1)

    def test_rollback_cancels_action(self):
        with transaction.atomic():
            self.client.post(self.reserve, {"note": "gift"})
            self.assertFalse(self.remote.calls("reserve"))
            transaction.set_rollback(True)
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("new", ""))
        self.assertFalse(self.remote.calls("reserve"))

    def check_routed_actions(self, submit):
        # The replica has the old reservation and never sees the first transition.
        Checkout.objects.using("replica").create(pk=self.order.pk, reservation="old")
        with self.settings(DATABASE_ROUTERS=[CheckoutRouter()]):
            with self.assertNumQueries(0, using="replica"):
                self.assertEqual(submit("reserve", {"note": "gift"}).status_code, 302)
                self.assertEqual(submit("pay", {}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("paid", "gift"))

    def test_admin_actions_load_from_write_database(self):
        def submit(slug, data):
            url = reverse(
                "admin:checkout_checkout_transition", args=[self.order.pk, slug]
            )
            return self.client.post(url, data)

        self.check_routed_actions(submit)
        with self.settings(DATABASE_ROUTERS=[CheckoutRouter()]):
            request = RequestFactory().get("/")
            queryset = site.get_model_admin(Checkout).get_queryset(request)
            self.assertEqual(queryset.db, "replica")

    def checkout_views(self, actions=CheckoutActions, model_class=Checkout):
        from django_fsm.viewset import FlowViewsMixin
        from viewflow.urls import DetailViewMixin, ModelViewset

        class Orders(actions, FlowViewsMixin, DetailViewMixin, ModelViewset):
            model = model_class

            def get_success_url(self, request, obj):
                return "/"

        views = Orders()
        return views, views.transition_view_class.as_view(
            model=model_class, viewset=views
        )

    @requires_viewflow
    def test_viewset_lists_plus_and_rolls_back_disallowed_edits(self):
        views, view = self.checkout_views(ApprovalActions, Approval)
        obj = Approval.objects.create()
        for note in ("blocked", "restricted"):
            request = RequestFactory().post("/", {"note": note})
            request.user = self.staff
            with patch.object(views, "reverse", return_value="/"):
                self.assertEqual(
                    len(views.get_detail_page_object_actions(request, obj)), 1
                )
            with self.assertRaises(PermissionDenied):
                view(request, pk=str(obj.pk), slug="approve")
            obj.refresh_from_db()
            self.assertEqual((obj.state, obj.note), ("new", ""))

    @requires_viewflow
    def test_viewset_validates_and_saves_under_the_same_lock(self):
        class CheckedForm(VersionCheckedForm):
            class Meta:
                model = Checkout
                fields = ["note"]

            def clean(form):
                self.assertTrue(connection.in_atomic_block)
                return super().clean()

        views, _ = self.checkout_views()
        view = views.transition_view_class.as_view(
            model=Checkout, viewset=views, form_class=CheckedForm
        )
        for version, status in ((1, 200), (0, 302)):
            request = RequestFactory().post(
                "/", {"note": "gift", "seen_version": version}
            )
            request.user = self.staff
            response = view(request, pk=str(self.order.pk), slug="reserve")
            self.assertEqual(response.status_code, status)
            if status == 200:
                self.assertTrue(response.context_data["form"].non_field_errors())
                self.assertFalse(self.remote.calls("reserve"))
        self.order.refresh_from_db()
        self.assertEqual((self.order.note, self.order.state), ("gift", "reserved"))

    @requires_viewflow
    def test_viewset_form_valid_can_reject_before_save_and_claim(self):
        views, _ = self.checkout_views()

        class Review(views.transition_view_class):
            def form_valid(self, form):
                form.add_error(None, "Review required")
                return self.form_invalid(form)

        view = Review.as_view(model=Checkout, viewset=views)
        request = RequestFactory().post("/", {"note": "gift"})
        request.user = self.staff
        response = view(request, pk=str(self.order.pk), slug="reserve")
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual((self.order.note, self.order.state), ("", "new"))
        self.assertFalse(self.remote.calls("reserve"))

    @requires_viewflow
    def test_viewset_reports_a_conflict_on_an_unchanged_form(self):
        views, view = self.checkout_views()
        submit = views._submit_durable

        def competing_transition(*args):
            self.order.reserve()
            return submit(*args)

        request = RequestFactory().post("/", {"note": ""})
        request.user = self.staff
        with patch.object(views, "_submit_durable", competing_transition):
            response = view(request, pk=str(self.order.pk), slug="reserve")
        self.assertContains(response, "Reload", status_code=409)
        self.assertEqual(len(self.remote.calls("reserve")), 1)

    @requires_viewflow
    def test_viewset_hides_unsupported_actions_and_rejects_the_post(self):
        views, view = self.checkout_views(ApprovalActions, ApprovalChild)
        obj = ApprovalChild.objects.create()
        request = RequestFactory().post("/", {"note": "edited"})
        request.user = self.staff
        with patch.object(views, "reverse", return_value="/"):
            self.assertEqual(views.get_detail_page_object_actions(request, obj), ())
        with self.assertRaises(PermissionDenied):
            view(request, pk=str(obj.pk), slug="approve")
        obj.refresh_from_db()
        self.assertEqual((obj.state, obj.note), ("new", ""))

    @requires_viewflow
    def test_viewset_actions_load_from_write_database(self):
        _, view = self.checkout_views()

        def submit(slug, data):
            request = RequestFactory().post("/", data)
            request.user = self.staff
            return view(request, pk=str(self.order.pk), slug=slug)

        self.check_routed_actions(submit)

    def test_timeout_keeps_edits_and_prevents_duplicate_submit(self):
        self.remote.timeout = "reserve"
        with self.assertRaises(TimeoutError):
            self.client.post(self.reserve, {"note": "gift"})
        response = self.client.post(self.reserve, {"note": "changed"})
        self.assertEqual(response.status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.note, "gift")
        self.assertEqual(self.remote.calls("reserve"), [self.order.state_key])

    @requires_viewflow
    def test_viewset_hides_active_claim_and_rejects_repeated_post(self):
        views, view = self.checkout_views()
        request = RequestFactory().post("/", {"note": "gift", "receipt": "bogus"})
        request.user = self.staff
        with patch.object(views, "reverse", return_value="/"):
            self.assertEqual(
                len(views.get_detail_page_object_actions(request, self.order)), 1
            )
        self.remote.timeout = "reserve"
        with self.assertRaises(TimeoutError):
            view(request, pk=str(self.order.pk), slug="reserve")
        self.order.refresh_from_db()
        self.assertEqual((self.order.note, self.order.receipt), ("gift", ""))
        self.assertEqual(views.get_detail_page_object_actions(request, self.order), ())
        with self.assertRaises(PermissionDenied):
            view(request, pk=str(self.order.pk), slug="reserve")
        self.assertEqual(self.remote.calls("reserve"), [self.order.state_key])
