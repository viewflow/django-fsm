from django.db import models

from django_fsm import FSMField

from .services import charge_card, ship_order


class Order(models.Model):
    state = FSMField(default="confirmed", durable=True)
    receipt = models.CharField(max_length=100, default="")
    shipment = models.CharField(max_length=100, default="")

    @state.transition(source="confirmed", target="paid", results=["receipt"])
    def charge(self):
        self.receipt = charge_card(self.charge.key, order=self.pk)

    @state.transition(
        source="paid", target="shipped", inputs=["receipt"], results=["shipment"]
    )
    def ship(self):
        self.shipment = ship_order(self.ship.key, order=self.pk, receipt=self.receipt)
