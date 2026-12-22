"""Django example. One order captures a payment, one payout pays one seller.

Treat the authorized order (including its allocation in USD cents) as immutable.
All writers use conditional updates. Discard stale instances after a conflict.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID, uuid4

from django.db import models
from django.db.models.expressions import NegatedExpression

from django_fsm import (
    ConcurrentTransition,
    FSMField,
    RecoveryConflict,
    RecoveryRequired,
)

if TYPE_CHECKING:
    from .demo import Receiver
    from .inbox import Inbox

logger = logging.getLogger(__name__)


class Declined(Exception):
    """The bank confirmed that it declined this exact request."""


class CaptureInputs(TypedDict):
    intent: str
    shares: dict[str, int]


def allocation(shares: dict[str, int]) -> dict[str, int]:
    """SQLite compares JSON as text, so store and match one key order."""
    return dict(sorted(shares.items()))


def reference(value: object) -> str:
    """Commit only a usable provider reference. Otherwise the claim stays open."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The provider returned no reference")
    return value


class Order(models.Model):
    class Status(models.TextChoices):
        AUTHORIZED = "authorized"
        FAILED = "failed"
        PAID = "paid"
        SETTLING = "settling"
        SETTLED = "settled"

    state_key: str | None
    state_transition: str | None
    state = FSMField(
        durable=True,
        max_length=20,
        choices=Status.choices,
        default=Status.AUTHORIZED,
    )
    intent: models.CharField[str, str] = models.CharField(max_length=100, unique=True)
    shares: models.JSONField[dict[str, int], dict[str, int]] = models.JSONField()
    payouts: models.Manager[Payout]
    charge_id: models.CharField[str, str] = models.CharField(max_length=100, default="")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.shares = allocation(self.shares)
        super().save(*args, **kwargs)

    def inputs(self) -> CaptureInputs:
        return {"intent": self.intent, "shares": allocation(self.shares)}

    def can_capture(self) -> bool:
        return (
            not self.charge_id
            and bool(self.shares)
            and all(type(n) is int and n > 0 for n in self.shares.values())
        )

    def uncaptured(self) -> models.Exists:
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
    def capture(self, stripe: Receiver) -> None:
        self.charge_id = stripe.capture(self.capture.key, **self.inputs())

    @capture.commit
    def check_charge(self) -> None:
        reference(self.charge_id)
        self.record_event()

    @state.transition(
        source=Status.AUTHORIZED,
        target=Status.FAILED,
        inputs=["intent"],
        guards=[uncaptured],
    )
    def fail(self) -> None:
        if self.state_transition != "capture":
            raise RecoveryConflict("No capture to resolve")

    @fail.commit
    def record_failure(self) -> None:
        self.record_event()

    def verify(self, stripe: Receiver) -> None:
        """Apply an already confirmed capture without sending it again."""
        if (
            self.state != self.Status.AUTHORIZED
            or not self.can_capture()
            or self.state_transition != "capture"
            or not self.state_key
        ):
            raise RecoveryConflict("No authorized capture to verify")
        key = self.state_key
        try:
            self.charge_id = stripe.capture.lookup(key, self.inputs())
        except Declined:
            self.capture.reconcile(key, via=self.fail)
        else:
            self.capture.reconcile(key)

    @state.transition(source=Status.PAID, target=Status.SETTLING, inputs=["charge_id"])
    def prepare_payouts(self) -> None:
        pass

    @prepare_payouts.commit
    def create_payouts(self) -> None:
        Payout.objects.using(self._state.db).bulk_create(
            [
                Payout(order=self, seller=seller, amount=amount)
                for seller, amount in sorted(self.shares.items())
            ]
        )

    def all_paid(self) -> bool:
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
    def complete(self) -> None:
        pass

    @complete.commit
    def record_settlement(self) -> None:
        self.record_event()

    def record_event(self) -> None:
        # The UPDATE has run, but self.state_version syncs only after commit.
        using = self._state.db
        target, version, charge = (
            Order.objects.using(using)
            .values_list("state", "state_version", "charge_id")
            .get(pk=self.pk)
        )
        kinds = {
            self.Status.PAID: "OrderPaid",
            self.Status.FAILED: "OrderFailed",
            self.Status.SETTLED: "OrderSettled",
        }
        OutboxEvent.objects.using(using).create(
            order_id=self.pk, version=version, kind=kinds[target], charge_id=charge
        )


def earlier_pending() -> models.Exists:
    # Include interrupted deliveries. They still block the rest of this order.
    return models.Exists(
        OutboxEvent.objects.filter(
            order_id=models.OuterRef("order_id"),
            version__lt=models.OuterRef("version"),
            state="pending",
        )
    )


class EventQuerySet(models.QuerySet["OutboxEvent"]):
    def update(self, **kwargs: Any) -> int:
        raise ValueError("Outbox messages are immutable")


class OutboxEvent(models.Model):
    """One immutable message with an independently recoverable delivery."""

    order: models.ForeignKey[Order, Order] = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="events"
    )
    order_id: int
    event_id: models.UUIDField[UUID, UUID] = models.UUIDField(
        default=uuid4, unique=True
    )
    version: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    charge_id: models.CharField[str, str] = models.CharField(max_length=100)
    schema_version: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(
        default=1
    )
    state_key: str | None
    state = FSMField(default="pending", durable=True)
    objects = EventQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["order", "version", "kind"], name="one_event_per_outcome"
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding or self.pk is not None:
            raise ValueError("Outbox messages are immutable")
        super().save(*args, **kwargs)

    def message(self) -> dict[str, object]:
        return {
            "event_id": str(self.event_id),
            "order_id": self.order_id,
            "version": self.version,
            "type": self.kind,
            "charge_id": self.charge_id,
            "schema_version": self.schema_version,
        }

    def first_pending(self) -> NegatedExpression[Any]:
        return ~earlier_pending()

    message_fields = (
        "event_id",
        "order_id",
        "version",
        "kind",
        "charge_id",
        "schema_version",
    )

    @state.transition(
        source="pending",
        target="delivered",
        guards=[first_pending],
        inputs=message_fields,
    )
    def deliver(self, inbox: Inbox) -> None:
        inbox.send(self.deliver.key, self.message())

    @state.transition(
        source="pending",
        target="rejected",
        guards=[first_pending],
        inputs=message_fields,
    )
    def reject(self) -> None:
        if not self.state_key:
            raise RecoveryConflict("No delivery to resolve")

    def verify(self, inbox: Inbox) -> None:
        """An alternative to resending when the receiver can confirm the result."""
        key = self.state_key
        if not key:
            raise RecoveryConflict("No interrupted delivery")
        accepted = inbox.lookup(self.message())
        if accepted is None:
            raise RecoveryRequired("No delivery receipt")
        self.deliver.reconcile(key, via=None if accepted else self.reject)


class Payout(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        TRANSFERRED = "transferred"

    state_key: str | None
    state_transition: str | None
    state = FSMField(
        durable=True, max_length=20, choices=Status.choices, default=Status.PENDING
    )
    order: models.ForeignKey[Order, Order] = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="payouts"
    )
    seller: models.CharField[str, str] = models.CharField(max_length=100)
    amount: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    transfer_id: models.CharField[str, str] = models.CharField(
        max_length=100, default=""
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    def authorized(self) -> bool:
        return (
            bool(self.order.charge_id)
            and self.order.shares.get(self.seller) == self.amount
        )

    def can_transfer(self) -> bool:
        return not self.transfer_id and self.authorized()

    def captured_charge(self) -> models.Exists:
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
    def transfer(self, stripe: Receiver) -> None:
        self.transfer_id = stripe.transfer(
            self.transfer.key,
            seller=self.seller,
            amount=self.amount,
            charge_id=self.order.charge_id,
        )

    @transfer.commit
    def check_transfer(self) -> None:
        # Reconciliation skips admission conditions.
        if not self.authorized():
            raise RecoveryConflict("No matching authorized payout")
        reference(self.transfer_id)

    def verify(self, stripe: Receiver) -> None:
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


def process_order(order: Order, stripe: Receiver) -> None:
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
