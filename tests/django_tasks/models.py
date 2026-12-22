from __future__ import annotations

from django.db import models

from django_fsm import FSMField, RecoveryConflict

from .services import charge_card, lookup_charge


class Payment(models.Model):
    state_key: str | None
    state = FSMField(default="pending", durable=True)
    amount: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    receipt: models.CharField[str, str] = models.CharField(max_length=100, default="")

    @state.transition(source="pending", target="paid", results=["receipt"])
    def charge(self) -> None:
        self.receipt = charge_card(self.charge.key, amount=self.amount)

    def confirm_charge(self) -> None:
        """Only after the previous worker has stopped."""
        key = self.state_key
        if key is None:
            raise RecoveryConflict("No interrupted charge to confirm")
        self.receipt = lookup_charge(key, amount=self.amount)
        self.charge.reconcile(key)
