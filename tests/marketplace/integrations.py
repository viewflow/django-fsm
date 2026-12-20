"""Four short workflows. Run python -m unittest -v tests.marketplace.test_integrations."""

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


class Transfer(models.Model):
    state = FSMField(default="new", persistent=True)
    amount = models.PositiveIntegerField()
    debit_id = models.CharField(max_length=100, default="")

    @state.transition(source="new", target="debited")
    def debit(self, source):
        self.debit_id = source(self.debit.key, amount=self.amount)

    @state.transition(source="debited", target="credited")
    def credit(self, destination):
        destination(self.credit.key, amount=self.amount, debit=self.debit_id)

    @state.transition(source="debited", target="rejected")
    def reject(self):
        pass

    @state.transition(source="rejected", target="refunded")
    def refund(self, source):
        source(self.refund.key, debit=self.debit_id)


class OrderPaid(models.Model):
    """One independently recoverable delivery per destination and event."""

    state = FSMField(default="pending", persistent=True)
    event = models.CharField(max_length=100)
    destination = models.CharField(max_length=30)

    class Meta:
        unique_together = ("event", "destination")

    @state.transition(source="pending", target="sent")
    def send(self, post):
        post(self.send.key, event=self.event)


class OrderReview(models.Model):
    state = FSMField(default="pending", persistent=True)
    required = {"fraud", "inventory", "details"}

    def all_passed(self):
        passed = self.checks.filter(state="passed").values_list("service", flat=True)
        return set(passed) == self.required

    @state.transition(source="pending", target="approved", conditions=[all_passed])
    def approve(self):
        pass


class Check(models.Model):
    state = FSMField(default="pending", persistent=True)
    review = models.ForeignKey(
        OrderReview, on_delete=models.CASCADE, related_name="checks"
    )
    service = models.CharField(max_length=30)

    class Meta:
        unique_together = ("review", "service")

    @state.transition(source="pending", target="passed")
    def validate(self, check):
        # The adapter must verify a pass. A missing reply leaves the claim open.
        check(self.validate.key, order=self.review_id)

    @state.transition(source="pending", target="failed")
    def reject(self):
        pass
