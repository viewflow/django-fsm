from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models

from django_fsm import FSMField

from .services import charge_card, release_stock, reserve_stock, ship_order


class Checkout(models.Model):
    state_version: int
    state = FSMField(default="new", durable=True)
    note: models.CharField[str, str] = models.CharField(max_length=200, blank=True)
    reservation: models.CharField[str, str] = models.CharField(
        max_length=100, default="", editable=False
    )
    receipt: models.CharField[str, str] = models.CharField(
        max_length=100, default="", editable=False
    )

    @state.transition(
        source="new",
        target="reserved",
        results=["reservation"],
        permission="checkout.change_checkout",
    )
    def reserve(self) -> None:
        self.reservation = reserve_stock(self.reserve.key, order=self.pk)

    @state.transition(
        source="reserved",
        target="paid",
        results=["receipt"],
        permission="checkout.change_checkout",
    )
    def pay(self) -> None:
        self.receipt = charge_card(self.pay.key, order=self.pk)

    @state.transition(source="paid", target="sent", inputs=["reservation", "receipt"])
    def dispatch(self) -> None:
        ship_order(
            self.dispatch.key, reservation=self.reservation, receipt=self.receipt
        )

    @state.transition(source="reserved", target="declined")
    def decline(self) -> None:
        pass

    @state.transition(source="declined", target="cancelled", inputs=["reservation"])
    def release(self) -> None:
        release_stock(self.release.key, reservation=self.reservation)


def edit_note_before_reservation(order_id: int, note: str) -> None:
    """Allow edits until a worker claims the order."""
    editable = Checkout.objects.filter(Checkout.state.ready("new"), pk=order_id)
    if not editable.update(note=note):
        raise ValidationError("Order is no longer editable.")
