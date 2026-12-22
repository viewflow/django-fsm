# mypy: warn-unused-ignores
# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Check the signatures exposed to callers of the runnable examples."""

from typing import assert_type

from django.contrib import admin
from django.http import HttpRequest

from django_fsm.admin import FlowAdminMixin
from tests.checkout.models import Checkout
from tests.durable.durable_payment import Provider
from tests.durable.payment_flow import Payment
from tests.marketplace.demo import Receiver
from tests.marketplace.inbox import Inbox
from tests.marketplace.models import Order, OutboxEvent
from tests.transfer.models import Transfer


class CheckoutAdmin(FlowAdminMixin, admin.ModelAdmin):
    flow_state = Checkout.state

    def get_transition_fields(
        self, request: HttpRequest, obj: Checkout, slug: str
    ) -> list[str]:
        return ["note"] if slug == "reserve" else []


def payment_flow(payment: Payment, provider: Provider, key: str) -> None:
    assert_type(payment.charge(provider), str)
    assert_type(payment.charge.retry(key, provider), str)
    assert_type(payment.charge.reconcile(key, via=payment.fail), None)
    payment.request("1250")  # type: ignore[arg-type]
    payment.charge.retry(key, "bank")  # type: ignore[arg-type]
    payment.charge.reconcile(key, via=payment.notify)  # type: ignore[arg-type]


def django_flows(order: Order, bank: Receiver, transfer: Transfer, key: str) -> None:
    assert_type(order.capture.key, str)
    assert_type(order.capture.retry(key, bank), None)
    assert_type(transfer.credit.reconcile(key, via=transfer.reject), None)
    order.capture.retry(key)  # type: ignore[call-arg]
    order.capture("bank")  # type: ignore[arg-type]
    transfer.credit.reconcile(transfer.state_key)  # type: ignore[arg-type]


def deliver_event(event: OutboxEvent, inbox: Inbox, key: str) -> None:
    assert_type(event.deliver(inbox), None)
    assert_type(event.deliver.retry(key, inbox), None)
    assert_type(event.deliver.reconcile(key, via=event.reject), None)
    event.deliver.retry(key)  # type: ignore[call-arg]
    event.deliver.reconcile(key, via=event.deliver)  # type: ignore[arg-type]
