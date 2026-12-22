# mypy: disallow-any-generics, warn-unused-ignores
# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Check bare field annotations, ordinary subclasses and durable subclasses."""

from typing import assert_type

from django.db import models

from django_fsm import FSMField, FSMFieldMixin, State, transition
from django_fsm.transitions import DurableFieldDecorator


class CustomState(State):
    pass


class CustomField(FSMField):
    pass


class CustomTextField(FSMFieldMixin, models.CharField):
    pass


class PaymentField(FSMField[DurableFieldDecorator]):
    pass


class Flow:
    state = CustomState(str, default="new")

    @state.transition(source="new", target="done")
    def finish(self, count: int) -> str:
        return str(count)


class Order(models.Model):
    state = CustomField(default="new")
    review = CustomTextField(default="new", max_length=32)

    @review.transition(source="new", target="reviewed")
    def inspect(self, count: int) -> str:
        return str(count)

    @state.transition(source="new", target="approved")
    def approve(self, count: int) -> str:
        return str(count)

    @approve.commit  # type: ignore[attr-defined]
    def approve_hook(self) -> None:
        pass

    @transition(field=state, source="approved", target="sent")
    def ship(self, tracking: str) -> None:
        pass

    @ship.commit  # type: ignore[attr-defined]
    def ship_hook(self) -> None:
        pass


class Payment(models.Model):
    state = PaymentField(default="pending", durable=True)

    @state.transition(source="pending", target="paid")
    def charge(self, amount: int) -> str:
        return self.charge.key

    @transition(field="state", source="pending", target="cancelled")
    def cancel(self) -> None:
        pass


def accept_fields(state: State, field: FSMField) -> None:
    pass


def check(flow: Flow, order: Order) -> None:
    accept_fields(State(str, durable=True), FSMField(durable=True))
    assert_type(flow.finish(count=1), str)
    assert_type(order.approve(count=1), str)
    assert_type(order.inspect.can_proceed(), bool)
    assert_type(order.inspect.has_perm(None), bool)
    assert_type(order.inspect(1), str)
    assert_type(order.ship("abc"), None)
    flow.finish("1")  # type: ignore[arg-type]
    order.approve("1")  # type: ignore[arg-type]
    order.inspect("1")  # type: ignore[arg-type]
    order.ship(123)  # type: ignore[arg-type]
    order.approve.key  # type: ignore[attr-defined]


def check_recovery(payment: Payment) -> None:
    assert_type(payment.charge.retry("k", amount=1), str)
    payment.charge.retry("k", "1")  # type: ignore[arg-type]
    # The field name alone cannot tell the checker about durable=True.
    assert_type(payment.cancel(), None)
    payment.cancel.retry("k")  # type: ignore[attr-defined]
