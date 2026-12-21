from django import forms
from django.contrib import admin

from .models import Checkout


class VersionCheckedForm(forms.ModelForm):
    """Optional for edits that need review after any workflow change."""

    seen_version = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["seen_version"] = self.instance.state_version

    def clean(self):
        data = super().clean()
        if self.instance.pk is None:
            return data
        # The admin's POST transaction holds this lock through save_model().
        orders = Checkout.objects.select_for_update().values("pk")
        if not orders.filter(
            pk=self.instance.pk, state_version=data.get("seen_version")
        ):
            raise forms.ValidationError("Order changed. Reload before saving.")
        return data


# Pass form=VersionCheckedForm here to reject stale forms.
admin.site.register(Checkout)
