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
        durable=True,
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

    def can_capture(self):
        return (
            not self.charge_id
            and bool(self.shares)
            and all(type(n) is int and n > 0 for n in self.shares.values())
        )

    def uncaptured(self):
        return models.Exists(
            Order.objects.filter(
                pk=models.OuterRef("pk"), charge_id="", shares=allocation(self.shares)
            )
        )

    @state.transition(
        source=Status.AUTHORIZED,
        target=Status.PAID,
        conditions=[can_capture],
        inputs=["intent"],
        guards=[uncaptured],
        results=["charge_id"],
    )
    def capture(self, stripe):
        self.charge_id = stripe.capture(self.capture.key, **self.inputs())

    @capture.commit
    def check_charge(self):
        reference(self.charge_id)

    def verify(self, stripe):
        """Apply an already confirmed capture without sending it again."""
        if (
            self.state != self.Status.AUTHORIZED
            or not self.can_capture()
            or self.state_transition != "capture"
            or not self.state_key
        ):
            raise RecoveryConflict("No authorized capture to verify")
        self.charge_id = stripe.capture.lookup(self.state_key, self.inputs())
        self.capture.reconcile(self.state_key)

    @state.transition(source=Status.PAID, target=Status.SETTLING, inputs=["charge_id"])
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
        source=Status.SETTLING,
        target=Status.SETTLED,
        conditions=[all_paid],
        inputs=["charge_id"],
    )
    def complete(self):
        pass


class Payout(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        TRANSFERRED = "transferred"

    state = FSMField(
        durable=True, max_length=20, choices=Status.choices, default=Status.PENDING
    )
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payouts")
    seller = models.CharField(max_length=100)
    amount = models.PositiveIntegerField()
    transfer_id = models.CharField(max_length=100, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    def authorized(self):
        return (
            bool(self.order.charge_id)
            and self.order.shares.get(self.seller) == self.amount
        )

    def can_transfer(self):
        return not self.transfer_id and self.authorized()

    def captured_charge(self):
        return models.Exists(
            Order.objects.filter(
                pk=models.OuterRef("order_id"),
                charge_id=self.order.charge_id,
                shares=allocation(self.order.shares),
            )
        )

    @state.transition(
        source=Status.PENDING,
        target=Status.TRANSFERRED,
        conditions=[can_transfer],
        guards=[captured_charge],
        inputs=["order_id", "seller", "amount"],
        results=["transfer_id"],
    )
    def transfer(self, stripe):
        self.transfer_id = stripe.transfer(
            self.transfer.key,
            seller=self.seller,
            amount=self.amount,
            charge_id=self.order.charge_id,
        )

    @transfer.commit
    def check_transfer(self):
        # Reconciliation skips admission conditions.
        if not self.authorized():
            raise RecoveryConflict("No matching authorized payout")
        reference(self.transfer_id)

    def verify(self, stripe):
        """The receiver must verify the reference and exact request, or raise."""
        if (
            self.state != self.Status.PENDING
            or not self.can_transfer()
            or self.state_transition != "transfer"
            or not self.state_key
        ):
            raise RecoveryConflict("No pending transfer to verify")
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
