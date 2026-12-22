from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.forms import modelform_factory
from django.urls import reverse

from tests.example_support import ExampleTestCase
from .admin import VersionCheckedForm
from .models import Checkout


class CheckoutEditTests(ExampleTestCase):
    def test_admin_edit_across_payment(self):
        self.client.force_login(User.objects.create_superuser(username="staff"))
        response = self.client.post(
            reverse("admin:checkout_checkout_add"), {"note": "new"}
        )
        self.assertEqual(response.status_code, 302)
        order = Checkout.objects.get()
        url = reverse("admin:checkout_checkout_change", args=[order.pk])
        form = self.client.get(url).context["adminform"].form
        self.assertEqual(list(form.fields), ["note"])

        order.reserve()
        order.pay()
        response = self.client.post(
            url, {"note": "gift", "state": "new", "receipt": ""}
        )
        self.assertEqual(response.status_code, 302)
        saved = Checkout.objects.get()
        self.assertEqual(saved.note, "gift")
        self.assertEqual((saved.state, saved.state_version), ("paid", 4))
        self.assertEqual(saved.receipt, order.receipt)
        saved.dispatch()

    def test_optional_version_check_rejects_stale_form(self):
        self.client.force_login(User.objects.create_superuser(username="staff"))
        order = Checkout.objects.create()
        url = reverse("admin:checkout_checkout_change", args=[order.pk])
        model_admin = admin.site.get_model_admin(Checkout)
        with patch.object(model_admin, "form", VersionCheckedForm):
            form = self.client.get(url).context["adminform"].form
            order.reserve()
            data = {"note": "gift", "seen_version": form["seen_version"].value()}
            response = self.client.post(url, data)
            self.assertContains(response, "Order changed. Reload before saving.")
            self.assertEqual(Checkout.objects.get().note, "")
            data["seen_version"] = order.state_version
            self.assertEqual(self.client.post(url, data).status_code, 302)
            self.assertEqual(Checkout.objects.get().note, "gift")

    def test_payment_between_form_validation_and_save(self):
        order = Checkout.objects.create()
        form_class = modelform_factory(Checkout, fields="__all__")
        form = form_class({"note": "gift"}, instance=Checkout.objects.get())
        self.assertTrue(form.is_valid(), form.errors)
        order.reserve()
        order.pay()
        form.save(commit=False).save(update_fields=["note"])
        saved = Checkout.objects.get()
        self.assertEqual((saved.note, saved.receipt), ("gift", order.receipt))
        self.assertEqual(saved.state, "paid")

    @skipUnless(find_spec("rest_framework"), "requires Django REST framework")
    def test_serializer_edits_only_the_note(self):
        from rest_framework import serializers

        class CheckoutSerializer(serializers.ModelSerializer):
            class Meta:
                model = Checkout
                fields = "__all__"

            def update(self, instance, validated_data):
                instance.note = validated_data["note"]
                instance.save(update_fields=["note"])
                return instance

        order = Checkout.objects.create()
        serializer = CheckoutSerializer(
            order, data={"note": "gift", "state": "sent"}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        Checkout.objects.get().reserve()
        serializer.save()
        saved = Checkout.objects.get()
        self.assertEqual((saved.note, saved.state), ("gift", "reserved"))
        self.assertTrue(saved.reservation)
