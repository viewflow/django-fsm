from __future__ import annotations

import os
from uuid import uuid4

from django.db import models
from django_fsm import FSMField

from . import square


class Request(models.Model):
    """One immutable approval per case. A payment can have several approvals."""

    request_id: models.CharField[str, str] = models.CharField(
        primary_key=True, max_length=32
    )
    queue: models.CharField[str, str] = models.CharField(
        max_length=32, default="support"
    )
    marker = models.UUIDField(default=uuid4, unique=True)
    payment_id: models.CharField[str, str] = models.CharField(max_length=192)
    amount: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    refund_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=192, null=True, unique=True
    )
    state = FSMField(default="approved", durable=True)
    state_version: int
    state_key: str | None
    crash = models.BooleanField(default=False)

    @property
    def payload(self) -> dict:
        return {
            "payment_id": self.payment_id,
            "amount_money": {"amount": self.amount, "currency": "USD"},
            "reason": f"Support case {self.pk} / {self.marker.hex}",
        }

    approval_inputs = ("queue", "payment_id", "amount", "marker")

    @state.transition(
        source="approved",
        target="submitted",
        inputs=approval_inputs,
        results=["refund_id"],
    )
    def submit(self) -> str:
        refund = square.submit(self.submit.key, self.payload)
        if Request.objects.filter(pk=self.pk, crash=True).update(crash=False):
            os._exit(17)  # The provider accepted it. Django has not stored the ID.
        self.refund_id = refund["id"]
        return refund["status"]

    @state.transition(source="approved", target="failed", inputs=approval_inputs)
    def reject(self) -> None:
        """The provider refused the request before issuing a refund ID."""

    @state.transition(source="approved", target="approved", inputs=approval_inputs)
    def release(self) -> None:
        """Square denied access before it could use this approval."""

    @state.transition(source="submitted", target="completed", inputs=["refund_id"])
    def complete(self) -> None:
        pass

    @state.transition(source="submitted", target="failed", inputs=["refund_id"])
    def fail(self) -> None:
        pass

    def recover(self) -> None:
        if self.state_key:
            # No second POST, even when the provider cannot find the request.
            refund = square.lookup(self.payload)
            self.refund_id = refund["id"]
            self.submit.reconcile(self.state_key)
        elif self.state == "submitted" and self.refund_id:
            refund = square.read(self.refund_id, self.payload)
        else:
            return
        self.settle(refund["status"])

    def settle(self, status: str) -> None:
        if status == "COMPLETED":
            self.complete()
        elif status in ("REJECTED", "FAILED"):
            self.fail()


class Call(models.Model):
    """Only the method, redacted route and response code go to the desk."""

    created = models.DateTimeField(auto_now_add=True)
    route: models.CharField[str, str] = models.CharField(max_length=64)
    outcome: models.CharField[str, str] = models.CharField(
        max_length=24, default="No reply"
    )
