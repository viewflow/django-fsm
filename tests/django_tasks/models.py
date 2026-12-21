from django.db import models

from django_fsm import FSMField

from .services import charge_card, lookup_charge


class Payment(models.Model):
    state = FSMField(default="pending", durable=True)
    amount = models.PositiveIntegerField()
    receipt = models.CharField(max_length=100, default="")

    @state.transition(
        source="pending", target="paid", inputs=["amount"], results=["receipt"]
    )
    def charge(self):
        self.receipt = charge_card(self.charge.key, amount=self.amount)

    def confirm_charge(self):
        """Only after the previous worker has stopped."""
        key = self.state_key
        self.receipt = lookup_charge(key, amount=self.amount)
        self.charge.reconcile(key)
