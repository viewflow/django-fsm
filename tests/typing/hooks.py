# mypy: disallow-untyped-decorators, warn-unused-ignores
# pyright: strict, reportUnnecessaryTypeIgnoreComment=true
"""Strict consumer checks for state hooks and inherited Django fields."""

from typing import assert_type

from django.db import models

from django_fsm import FSMField, State, transition


class Flow:
    value = "new"
    state = State(str, default="new")

    @state.getter()
    def load(self) -> str:
        return self.value

    @state.setter()
    def save(self, value: str) -> None:
        self.value = value

    @state.on_success()
    def changed(self, method: object, source: str, target: str) -> None:
        pass

    @state.transition(source="new", target="done", custom={"priority": 1})
    def finish(self) -> None:
        pass


class BasePayment(models.Model):
    state = FSMField(default="pending", durable=True)

    class Meta:
        abstract = True


class Payment(BasePayment):
    @BasePayment.state.transition(source="pending", target="paid")
    def charge(self, amount: int) -> str:
        return self.charge.key

    @charge.commit
    def invoice(self, *, copy: bool = False) -> None:
        pass

    @transition(field=BasePayment.state, source="pending", target="failed")
    def fail(self, code: int = 0) -> None:
        pass

    @fail.commit  # type: ignore[type-var]
    def missing_argument(self, reason: str) -> None:
        pass

    @transition(field="state", source="pending", target="cancelled")
    def cancel(self) -> None:
        pass

    @cancel.commit
    def release(self) -> None:
        pass


def check_hooks(flow: Flow, payment: Payment) -> None:
    assert_type(flow.load(), str)
    assert_type(flow.save("new"), None)
    assert_type(flow.changed(flow.finish, "new", "done"), None)
    flow.load(1)  # type: ignore[call-arg]
    flow.save(1)  # type: ignore[arg-type]
    flow.changed(flow.finish, "new")  # type: ignore[call-arg]
    assert_type(payment.invoice(copy=True), None)
    assert_type(payment.release(), None)
    payment.invoice(copy="yes")  # type: ignore[arg-type]


def check_inheritance(payment: Payment) -> None:
    assert_type(BasePayment.state.ready("pending"), models.Q)
    assert_type(Payment.state.ready("pending"), models.Q)
    assert_type(payment.charge(1), str)
    assert_type(payment.charge.retry("key", amount=1), str)
    assert_type(payment.charge.reconcile("key", via=payment.fail), None)
    assert_type(payment.fail.retry("key", code=403), None)
    payment.charge("1")  # type: ignore[arg-type]
    payment.charge.retry("key", "1")  # type: ignore[arg-type]
    payment.fail("declined")  # type: ignore[arg-type]
    payment.fail.reconcile(1)  # type: ignore[arg-type]


class AsyncPayment(BasePayment):
    @BasePayment.state.transition(source="pending", target="paid")
    async def capture(self, amount: int, *, currency: str = "USD") -> str:
        return await self.capture.akey()

    @capture.commit
    def invoice(self) -> None:
        pass

    @transition(field=BasePayment.state, source="pending", target="failed")
    async def decline(self) -> None:
        pass


async def async_recovery(payment: AsyncPayment) -> None:
    assert_type(await payment.capture(10), str)
    assert_type(await payment.capture.akey(), str)
    assert_type(await payment.capture.ahas_perm(object()), bool)
    assert_type(await payment.capture.alabel(), str)
    assert_type(await payment.capture.aretry("k", 12, currency="EUR"), str)
    assert_type(await payment.capture.areconcile("k", via=payment.decline), None)
    assert_type(payment.invoice(), None)
    await payment.capture.aretry("k", "oops")  # type: ignore[arg-type]
    await payment.capture.aretry("k", 10, currency=1)  # type: ignore[arg-type]
    await payment.capture.areconcile("k", via=payment.capture)  # type: ignore[arg-type]
    payment.capture.key  # type: ignore[attr-defined]
