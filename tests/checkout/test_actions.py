"""The same checkout actions from Django admin and a Viewflow detail page."""

from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.test import RequestFactory, override_settings
from django.urls import path, reverse
from django_fsm import ConcurrentTransition
from django_fsm.admin import FlowAdminMixin

from tests.example_support import ExampleTestCase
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


class CheckoutRouter:
    def db_for_read(self, model, **hints):
        if model is Checkout:
            return "replica"

    def db_for_write(self, model, **hints):
        if model is Checkout:
            return "default"


site = admin.AdminSite()
site.register(Checkout, CheckoutAdmin)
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

    def test_claim_after_validation_blocks_stale_form_save(self):
        model_admin = site.get_model_admin(Checkout)
        submit = model_admin._submit_durable
        self.remote.timeout = "reserve"

        def competing_claim(*args):
            with self.assertRaises(TimeoutError):
                self.order.reserve()
            return submit(*args)

        with patch.object(model_admin, "_submit_durable", competing_claim):
            with self.assertRaises(ConcurrentTransition):
                self.client.post(self.reserve, {"note": "too late"})
        row = Checkout.objects.get()
        self.assertEqual((row.note, row.state_key), ("", self.order.state_key))
        self.assertEqual(self.remote.calls("reserve"), [row.state_key])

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

    def checkout_views(self):
        from django_fsm.viewset import FlowViewsMixin
        from viewflow.urls import DetailViewMixin, ModelViewset

        class Orders(CheckoutActions, FlowViewsMixin, DetailViewMixin, ModelViewset):
            model = Checkout

            def get_success_url(self, request, obj):
                return "/"

        views = Orders()
        return views, views.transition_view_class.as_view(model=Checkout, viewset=views)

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
