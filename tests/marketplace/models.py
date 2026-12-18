"""Django example. One order captures a payment, one payout pays one seller.

Treat the authorized order (including its allocation in USD cents) as immutable.
All writers use conditional updates. Discard stale instances after a conflict.
"""

import logging

from django.db import models, transaction

from django_fsm import ConcurrentTransition, RecoveryConflict, State, StateData

logger = logging.getLogger(__name__)


def allocation(shares):
    """SQLite compares JSON as text, so store and match one key order."""
    return dict(sorted(shares.items()))


def reference(value):
    """Commit only a usable provider reference. Otherwise the claim stays open."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The provider returned no reference")
    return value


class Operation(models.Model):
    """Map StateData to searchable columns and a small JSON identity."""

    version = models.PositiveIntegerField(default=0)
    operation = models.JSONField(default=dict)

    class Meta:
        abstract = True

    def commit_state(self, previous, current, transition, *, writes_result, **result):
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
        if not writes_result:
            # Later transitions depend on the original provider reference.
            rows = rows.filter(**result)
        else:
            # Only this operation sets the reference. Never overwrite one.
            rows = rows.filter(**{name: "" for name in result})
            if current.key is None:
                # The body, retry and reconcile all complete here. Commit only
                # a usable provider reference. Otherwise the claim stays open.
                for value in result.values():
                    reference(value)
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
    class Status(models.TextChoices):
        AUTHORIZED = "authorized"
        PAID = "paid"
        SETTLING = "settling"
        SETTLED = "settled"

    state = models.CharField(
        max_length=20, choices=Status.choices, default=Status.AUTHORIZED
    )
    fsm = State(Status, persistent=True)
    intent = models.CharField(max_length=100, unique=True)
    shares = models.JSONField()
    charge_id = models.CharField(max_length=100, default="")

    @fsm.getter()
    def read(self):
        return StateData(self.Status(self.state), self.version, **self.operation)

    @fsm.setter()
    def save_state(self, previous, current, transition):
        self.commit_state(
            previous,
            current,
            transition,
            writes_result=transition == "capture",
            charge_id=self.charge_id,
        )

    def save(self, *args, **kwargs):
        self.shares = allocation(self.shares)
        super().save(*args, **kwargs)

    def inputs(self):
        return dict(intent=self.intent, shares=allocation(self.shares))

    def matching_rows(self):
        return Order.objects.filter(**self.inputs())

    @fsm.transition(source=Status.AUTHORIZED, target=Status.PAID)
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
            record.value != self.Status.AUTHORIZED
            or record.transition != "capture"
            or not record.key
        ):
            raise RecoveryConflict("No authorized capture to verify")
        self.charge_id = stripe.capture.lookup(record.key, self.inputs())
        self.capture.reconcile(record.key)

    @fsm.transition(source=Status.PAID, target=Status.SETTLING)
    def prepare_payouts(self):
        self.new_payouts = [
            Payout(order=self, seller=seller, amount=amount)
            for seller, amount in sorted(self.shares.items())
        ]

    def commit_related(self, transition):
        if transition == "prepare_payouts":
            Payout.objects.bulk_create(self.new_payouts)

    def all_paid(self):
        paid = self.payouts.filter(state=Payout.Status.TRANSFERRED).values_list(
            "seller", "amount"
        )
        return bool(self.shares) and dict(paid) == self.shares

    @fsm.transition(
        source=Status.SETTLING, target=Status.SETTLED, conditions=[all_paid]
    )
    def complete(self):
        pass


class Payout(Operation):
    class Status(models.TextChoices):
        PENDING = "pending"
        TRANSFERRED = "transferred"

    state = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    fsm = State(Status, persistent=True)
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payouts")
    seller = models.CharField(max_length=100)
    amount = models.PositiveIntegerField()
    transfer_id = models.CharField(max_length=100, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    @fsm.getter()
    def read(self):
        return StateData(self.Status(self.state), self.version, **self.operation)

    @fsm.setter()
    def save_state(self, previous, current, transition):
        self.commit_state(
            previous,
            current,
            transition,
            writes_result=transition == "transfer",
            transfer_id=self.transfer_id,
        )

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

    @fsm.transition(source=Status.PENDING, target=Status.TRANSFERRED)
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
            record.value != self.Status.PENDING
            or record.transition != "transfer"
            or not record.key
        ):
            raise RecoveryConflict("No pending transfer to verify")
        self.validate_inputs()
        self.transfer_id = stripe.transfer.lookup(
            record.key,
            dict(
                seller=self.seller,
                amount=self.amount,
                charge_id=self.order.charge_id,
            ),
        )
        self.transfer.reconcile(record.key)


def process_order(order, stripe):
    try:
        if order.capture.can_proceed():
            order.capture(stripe)
        if order.prepare_payouts.can_proceed():
            order.prepare_payouts()
    except ConcurrentTransition:
        pass  # Another worker moved the order. Continue from the stored row.
    # The related manager gives each payout this cached order. Another worker
    # may have captured and created the payouts since we loaded it.
    order.refresh_from_db()
    if order.state != Order.Status.SETTLING:
        return
    failures = []
    for payout in order.payouts.filter(
        state=Payout.Status.PENDING, operation__key__isnull=True
    ).order_by("seller"):
        try:
            payout.transfer(stripe)
        except ConcurrentTransition:
            continue  # Another worker owns it. Drop the stale instance.
        except Exception as error:
            # The claim stays for recovery. Pay the other sellers first.
            logger.exception("Transfer to %s failed", payout.seller)
            failures.append(error)
    if failures:
        raise failures[0]
    if order.complete.can_proceed():
        try:
            order.complete()
        except ConcurrentTransition:
            order.refresh_from_db()  # Another worker settled it.
