from django.db import models

from django_fsm import FSMField


class Checkout(models.Model):
    state = FSMField(default="new", persistent=True)
    reservation = models.CharField(max_length=100, default="")
    receipt = models.CharField(max_length=100, default="")

    @state.transition(source="new", target="reserved")
    def reserve(self, warehouse):
        self.reservation = warehouse(self.reserve.key, order=self.pk)

    @state.transition(source="reserved", target="paid")
    def pay(self, bank):
        self.receipt = bank(self.pay.key, order=self.pk)

    @state.transition(source="paid", target="sent")
    def dispatch(self, shipper):
        shipper(self.dispatch.key, reservation=self.reservation, receipt=self.receipt)

    @state.transition(source="reserved", target="declined")
    def decline(self):
        pass

    @state.transition(source="declined", target="cancelled")
    def release(self, warehouse):
        warehouse(self.release.key, reservation=self.reservation)
