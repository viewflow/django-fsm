"""Two Django representations of the same frozen allocation, in USD cents."""

from dataclasses import asdict
from uuid import uuid4

from django.db import models, transaction
from django.utils import timezone

from django_fsm import (
    ConcurrentTransition,
    RecoveryConflict,
    RecoveryRequired,
    State,
    StateData,
)


class Operation(models.Model):
    """One immutable provider request per row. The column is queryable as state."""

    version = models.PositiveIntegerField(default=0)
    key = models.UUIDField(default=uuid4, unique=True, editable=False)
    started_at = models.DateTimeField(null=True)
    request = models.JSONField(null=True)
    fsm = State(None)

    class Meta:
        abstract = True

    @fsm.getter()
    def read(self):
        return StateData(self.state, self.version)

    @fsm.setter()
    def write(self, record):
        self.state, self.version = record.value, record.version

    def current(self, record):
        expected = (
            {"request__isnull": True}
            if self.request is None
            else {"request": self.request}
        )
        return type(self).objects.filter(
            **expected,
            pk=self.pk,
            key=self.key,
            state=record.value,
            version=record.version,
            started_at=self.started_at,
            **self.inputs(),
        )

    @fsm.persist()
    def persist(self, write):
        with transaction.atomic(durable=True):
            if (
                self.current(write.previous).update(
                    state=self.state,
                    version=self.version,
                    **{self.result_field: getattr(self, self.result_field)},
                )
                != 1
            ):
                raise ConcurrentTransition
            self.commit_related(write.transition)

    def commit_related(self, transition):
        pass

    def send(self, adapter, *, retry, recover):
        """Call only in autocommit mode. Retry requires receiver deduplication."""
        if not transaction.get_autocommit():
            raise RuntimeError("Cannot call a provider inside a transaction")
        if retry and recover:
            raise ValueError("Choose one recovery decision")
        params = self.inputs()
        key = str(self.key)
        if self.request is not None and self.request != params:
            raise RecoveryConflict("Frozen request changed")
        if self.started_at:
            if self.request is None:
                raise RecoveryConflict("Missing original request")
            if recover:
                return adapter.lookup(key, params)
            if not retry:
                raise RecoveryRequired("Verify the outstanding request")
        elif retry or recover:
            raise RecoveryConflict("No previous attempt")
        now = timezone.now()
        if self.current(self.read()).update(started_at=now, request=params) != 1:
            raise ConcurrentTransition
        self.started_at, self.request = now, params
        return adapter(key, **params)


class Order(Operation):
    state = models.CharField(max_length=20, default="authorized")
    intent = models.CharField(max_length=100, unique=True)
    shares = models.JSONField()
    charge_id = models.CharField(max_length=100, default="")
    result_field = "charge_id"

    def inputs(self):
        return dict(intent=self.intent, shares=self.shares)

    @Operation.fsm.transition(source="authorized", target="paid")
    def capture(self, stripe, *, retry=False, recover=False):
        if not self.shares or any(
            type(n) is not int or n <= 0 for n in self.shares.values()
        ):
            raise ValueError("Expected positive seller allocations")
        self.charge_id = self.send(stripe.capture, retry=retry, recover=recover)

    @Operation.fsm.transition(source="paid", target="settling")
    def prepare_payouts(self):
        if self.inputs() != self.request:
            raise RecoveryConflict("Allocation changed after capture")
        self.new_payouts = []
        for seller, amount in sorted(self.shares.items()):
            payout = Payout(
                order=self, seller=seller, amount=amount, charge_id=self.charge_id
            )
            payout.request = payout.inputs()
            self.new_payouts.append(payout)

    def commit_related(self, transition):
        if transition == "prepare_payouts":
            Payout.objects.bulk_create(self.new_payouts)

    def all_paid(self):
        paid = self.payouts.filter(
            state="transferred", charge_id=self.charge_id
        ).values_list("seller", "amount")
        return (
            bool(self.shares)
            and self.inputs() == self.request
            and dict(paid) == self.shares
        )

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
    charge_id = models.CharField(max_length=100)
    transfer_id = models.CharField(max_length=100, default="")
    result_field = "transfer_id"

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "seller"], name="one_per_seller")
        ]

    def inputs(self):
        return dict(seller=self.seller, amount=self.amount, charge_id=self.charge_id)

    @Operation.fsm.transition(source="pending", target="transferred")
    def transfer(self, stripe, *, retry=False, recover=False):
        if self.request is None:
            raise RecoveryConflict("Missing payout allocation")
        self.transfer_id = self.send(stripe.transfer, retry=retry, recover=recover)


def process_order(order, stripe):
    if order.capture.can_proceed() and not order.started_at:
        order.capture(stripe)
    if order.prepare_payouts.can_proceed():
        order.prepare_payouts()
    for payout in order.payouts.filter(state="pending", started_at=None).order_by(
        "seller"
    ):
        payout.transfer(stripe)
    if order.complete.can_proceed():
        order.complete()


class Batch(models.Model):
    """#313 payout phase only. Treat shares and charge_id as immutable after capture."""

    shares = models.JSONField()
    charge_id = models.CharField(max_length=100)
    record = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=0)
    transfers = models.JSONField(default=dict)
    state = State(None)

    @state.getter()
    def read(self):
        return StateData(**self.record) if self.record else StateData("paid")

    @state.setter()
    def write(self, record):
        self.record = asdict(record)
        self.version = record.version

    @state.persist()
    def persist(self, write):
        changes = dict(record=self.record, version=self.version)
        if write.phase == "complete":
            changes["transfers"] = self.transfers
        with transaction.atomic(durable=True):
            if (
                Batch.objects.filter(
                    pk=self.pk,
                    version=write.previous.version,
                    shares=self.shares,
                    charge_id=self.charge_id,
                ).update(**changes)
                != 1
            ):
                raise ConcurrentTransition

    @state.transition(source="paid", target="settled", revision=1)
    def settle(self, stripe):
        self.transfers = {
            seller: self.settle.step(
                seller,
                stripe.transfer,
                seller=seller,
                amount=amount,
                charge_id=self.charge_id,
            )
            for seller, amount in sorted(self.shares.items())
        }
