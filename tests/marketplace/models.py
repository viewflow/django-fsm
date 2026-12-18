"""Django example. One order captures a payment, one payout pays one seller.

Treat the authorized order (including its allocation in USD cents) as immutable.
All writers use conditional updates. Discard stale instances after a conflict.
"""

from django.db import models, transaction

from django_fsm import ConcurrentTransition, RecoveryConflict, State, StateData


class Operation(models.Model):
    """Map StateData to searchable columns and a small JSON identity."""

    version = models.PositiveIntegerField(default=0)
    operation = models.JSONField(default=dict)
    fsm = State(None, persistent=True)

    class Meta:
        abstract = True

    @fsm.getter()
    def read(self):
        return StateData(self.state, self.version, **self.operation)

    @fsm.setter()
    def save_state(self, previous, current, transition):
        if not transaction.get_autocommit():
            raise RuntimeError("Run the worker outside a database transaction")
        rows = self.matching_rows().filter(
            pk=self.pk, state=previous.value, version=previous.version
        )
        if previous.key:
            rows = rows.filter(operation__key=previous.key)
        else:
            rows = rows.filter(operation__key__isnull=True)
        operation = {}
        if current.key is not None:
            operation = {"key": current.key, "transition": current.transition}
        changes = dict(
            state=current.value, version=current.version, operation=operation
        )
        result = {self.result_field: getattr(self, self.result_field)}
        if transition != self.result_transition:
            # Later transitions depend on the original provider reference.
            rows = rows.filter(**result)
        elif current.key is None:
            changes.update(result)

        # Commit the claim before returning the key. Never span a provider call.
        with transaction.atomic(durable=True):
            if rows.update(**changes) != 1:
                raise ConcurrentTransition
            if current.key is None:
                self.commit_related(transition)
        self.state, self.version, self.operation = (
            current.value,
            current.version,
            operation,
        )

    def commit_related(self, transition):
        pass


class Order(Operation):
    state = models.CharField(max_length=20, default="authorized")
    intent = models.CharField(max_length=100, unique=True)
    shares = models.JSONField()
    charge_id = models.CharField(max_length=100, default="")
    result_transition = "capture"
    result_field = "charge_id"

    def inputs(self):
        return dict(intent=self.intent, shares=self.shares)

    def matching_rows(self):
        return Order.objects.filter(**self.inputs())

    @Operation.fsm.transition(source="authorized", target="paid")
    def capture(self, stripe):
        if not self.shares or any(
            type(n) is not int or n <= 0 for n in self.shares.values()
        ):
            raise ValueError("Expected positive seller allocations")
        self.charge_id = stripe.capture(self.capture.key, **self.inputs())

    def verify(self, stripe):
        """Apply an already confirmed capture without sending it again."""
        record = self.read()
        record.validate()
        if (
            record.value != "authorized"
            or record.transition != "capture"
            or not record.key
        ):
            raise RecoveryConflict("No authorized capture to verify")
        self.charge_id = stripe.capture.lookup(record.key, self.inputs())
        self.capture.reconcile(record.key)

    @Operation.fsm.transition(source="paid", target="settling")
    def prepare_payouts(self):
        self.new_payouts = [
            Payout(order=self, seller=seller, amount=amount)
            for seller, amount in sorted(self.shares.items())
        ]

    def commit_related(self, transition):
        if transition == "prepare_payouts":
            Payout.objects.bulk_create(self.new_payouts)

    def all_paid(self):
        paid = self.payouts.filter(state="transferred").values_list("seller", "amount")
        return bool(self.shares) and dict(paid) == self.shares

    @Operation.fsm.transition(
        source="settling", target="settled", conditions=[all_paid]
    )
    def complete(self):
        pass


class Payout(Operation):
    state = models.CharField(max_length=20, default="pending")
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payouts")
    seller = models.CharField(max_length=100)
    amount = models.PositiveIntegerField()
    transfer_id = models.CharField(max_length=100, default="")
    result_transition = "transfer"
    result_field = "transfer_id"

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    def validate_inputs(self):
        if not self.order.charge_id:
            raise RecoveryConflict("A payout requires a captured charge")
        if self.order.shares.get(self.seller) != self.amount:
            raise RecoveryConflict("Payout differs from the authorized allocation")

    def matching_rows(self):
        self.validate_inputs()
        # A relation join moves the payout version and key into a subquery.
        # Keep those checks on the UPDATE row when competing workers wait.
        charge = Order.objects.filter(
            pk=models.OuterRef("order_id"), charge_id=self.order.charge_id
        )
        return Payout.objects.filter(
            models.Exists(charge),
            order_id=self.order_id,
            seller=self.seller,
            amount=self.amount,
        )

    @Operation.fsm.transition(source="pending", target="transferred")
    def transfer(self, stripe):
        self.transfer_id = stripe.transfer(
            self.transfer.key,
            seller=self.seller,
            amount=self.amount,
            charge_id=self.order.charge_id,
        )

    def verify(self, stripe):
        """The receiver must verify the reference and exact request, or raise."""
        record = self.read()
        record.validate()
        if (
            record.value != "pending"
            or record.transition != "transfer"
            or not record.key
        ):
            raise RecoveryConflict("No pending transfer to verify")
        self.validate_inputs()
        self.transfer_id = stripe.transfer.lookup(
            record.key,
            dict(
                seller=self.seller, amount=self.amount, charge_id=self.order.charge_id
            ),
        )
        self.transfer.reconcile(record.key)


def process_order(order, stripe):
    if order.capture.can_proceed():
        order.capture(stripe)
    if order.prepare_payouts.can_proceed():
        order.prepare_payouts()
    # The related manager gives each payout this cached order. Another worker
    # may have captured and created the payouts since we loaded it.
    order.refresh_from_db()
    if order.state != "settling":
        return
    for payout in order.payouts.filter(
        state="pending", operation__key__isnull=True
    ).order_by("seller"):
        payout.transfer(stripe)
    if order.complete.can_proceed():
        order.complete()
