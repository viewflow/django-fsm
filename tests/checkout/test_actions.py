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
from django_fsm.admin import FlowAdminMixin

from tests.example_support import ExampleTestCase
from .models import Checkout


class CheckoutActions:
    flow_state = Checkout.state

    def get_transition_fields(self, request, obj, slug):
        return ["note"] if slug == "reserve" else []


class CheckoutAdmin(CheckoutActions, FlowAdminMixin, admin.ModelAdmin):
    pass


site = admin.AdminSite()
site.register(Checkout, CheckoutAdmin)
urlpatterns = [path("admin/", site.urls)]


@override_settings(ROOT_URLCONF=__name__)
class ActionTests(ExampleTestCase):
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

    @skipUnless(find_spec("viewflow"), "requires Viewflow admin templates")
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

    def test_rollback_cancels_action(self):
        with transaction.atomic():
            self.client.post(self.reserve, {"note": "gift"})
            self.assertFalse(self.remote.calls("reserve"))
            transaction.set_rollback(True)
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.note), ("new", ""))
        self.assertFalse(self.remote.calls("reserve"))

    def test_timeout_keeps_edits_and_prevents_duplicate_submit(self):
        self.remote.timeout = "reserve"
        with self.assertRaises(TimeoutError):
            self.client.post(self.reserve, {"note": "gift"})
        response = self.client.post(self.reserve, {"note": "changed"})
        self.assertEqual(response.status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.note, "gift")
        self.assertEqual(self.remote.calls("reserve"), [self.order.state_key])

    @skipUnless(find_spec("viewflow"), "requires django-viewflow")
    def test_viewset_hides_active_claim_and_rejects_repeated_post(self):
        from django_fsm.viewset import FlowViewsMixin
        from viewflow.urls import DetailViewMixin, ModelViewset

        class Orders(CheckoutActions, FlowViewsMixin, DetailViewMixin, ModelViewset):
            model = Checkout

        views = Orders()
        view = views.transition_view_class.as_view(
            model=Checkout, viewset=views, success_url="/"
        )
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
