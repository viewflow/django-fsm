"""Django example. One order captures a payment, one payout pays one seller.

Treat the authorized order (including its allocation in USD cents) as immutable.
All writers use conditional updates. Discard stale instances after a conflict.
"""

import logging

from django.db import models

from django_fsm import ConcurrentTransition, FSMField, RecoveryConflict

logger = logging.getLogger(__name__)


def allocation(shares):
    """SQLite compares JSON as text, so store and match one key order."""
    return dict(sorted(shares.items()))


def reference(value):
    """Commit only a usable provider reference. Otherwise the claim stays open."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The provider returned no reference")
    return value


class Order(models.Model):
    class Status(models.TextChoices):
        AUTHORIZED = "authorized"
        PAID = "paid"
        SETTLING = "settling"
        SETTLED = "settled"

    state = FSMField(
        persistent=True,
        max_length=20,
        choices=Status.choices,
        default=Status.AUTHORIZED,
    )
    intent = models.CharField(max_length=100, unique=True)
    shares = models.JSONField()
    charge_id = models.CharField(max_length=100, default="")

    def save(self, *args, **kwargs):
        self.shares = allocation(self.shares)
        super().save(*args, **kwargs)

    def inputs(self):
        return dict(intent=self.intent, shares=allocation(self.shares))

    @state.transition(
        source=Status.AUTHORIZED, target=Status.PAID, results=["charge_id"]
    )
    def capture(self, stripe):
        if self.charge_id:
            raise RecoveryConflict("Order already has a charge reference")
        if not self.shares or any(
            type(n) is not int or n <= 0 for n in self.shares.values()
        ):
            raise ValueError("Expected positive seller allocations")
        self.charge_id = stripe.capture(self.capture.key, **self.inputs())

    @capture.commit
    def check_charge(self):
        reference(self.charge_id)

    def verify(self, stripe):
        """Apply an already confirmed capture without sending it again."""
        if (
            self.state != self.Status.AUTHORIZED
            or self.charge_id
            or self.state_transition != "capture"
            or not self.state_key
        ):
            raise RecoveryConflict("No authorized capture to verify")
        self.charge_id = stripe.capture.lookup(self.state_key, self.inputs())
        self.capture.reconcile(self.state_key)

    @state.transition(source=Status.PAID, target=Status.SETTLING, results=[])
    def prepare_payouts(self):
        pass

    @prepare_payouts.commit
    def create_payouts(self):
        Payout.objects.using(self._state.db).bulk_create(
            [
                Payout(order=self, seller=seller, amount=amount)
                for seller, amount in sorted(self.shares.items())
            ]
        )

    def all_paid(self):
        paid = self.payouts.filter(state=Payout.Status.TRANSFERRED).values_list(
            "seller", "amount"
        )
        return bool(self.shares) and dict(paid) == self.shares

    @state.transition(
        source=Status.SETTLING, target=Status.SETTLED, conditions=[all_paid], results=[]
    )
    def complete(self):
        pass


class Payout(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        TRANSFERRED = "transferred"

    state = FSMField(
        persistent=True, max_length=20, choices=Status.choices, default=Status.PENDING
    )
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payouts")
    seller = models.CharField(max_length=100)
    amount = models.PositiveIntegerField()
    transfer_id = models.CharField(max_length=100, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    def validate_inputs(self):
        if not self.order.charge_id:
            raise RecoveryConflict("A payout requires a captured charge")
        if self.order.shares.get(self.seller) != self.amount:
            raise RecoveryConflict("Payout differs from the authorized allocation")

    @state.transition(
        source=Status.PENDING, target=Status.TRANSFERRED, results=["transfer_id"]
    )
    def transfer(self, stripe):
        if self.transfer_id:
            raise RecoveryConflict("Payout already has a transfer reference")
        self.transfer_id = stripe.transfer(
            self.transfer.key,
            seller=self.seller,
            amount=self.amount,
            charge_id=self.order.charge_id,
        )

    @transfer.guard
    def captured_charge(self):
        self.validate_inputs()
        return models.Exists(
            Order.objects.filter(
                pk=models.OuterRef("order_id"),
                charge_id=self.order.charge_id,
                shares=allocation(self.order.shares),
            )
        )

    @transfer.commit
    def check_transfer(self):
        reference(self.transfer_id)

    def verify(self, stripe):
        """The receiver must verify the reference and exact request, or raise."""
        if (
            self.state != self.Status.PENDING
            or self.transfer_id
            or self.state_transition != "transfer"
            or not self.state_key
        ):
            raise RecoveryConflict("No pending transfer to verify")
        self.validate_inputs()
        self.transfer_id = stripe.transfer.lookup(
            self.state_key,
            dict(
                seller=self.seller,
                amount=self.amount,
                charge_id=self.order.charge_id,
            ),
        )
        self.transfer.reconcile(self.state_key)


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
        Payout.state.ready(Payout.Status.PENDING)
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
