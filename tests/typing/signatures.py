# mypy: warn-unused-ignores
# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Static consumer checks. An unused ignore means an invalid call was accepted."""

from typing import Any, assert_type

from django_fsm import State, can_proceed


class Flow:
    state = State(str, default="new")

    @state.transition(source="new", target="done")
    @state.transition(source="open", target="done")
    def finish(self, count: int, /, label: str = "", *, force: bool) -> str:
        return label * count

    @state.transition(source="new", target="open")
    async def start(self, count: int) -> int:
        return count


class Child(Flow):
    @Flow.state.super()
    def finish(self, count: int, /, label: str = "", *, force: bool) -> str:
        return super().finish.original(count, label, force=force)


class Payment:
    state = State(str, default="new", durable=True)

    @state.transition(source="new", target="paid")
    @state.transition(source="open", target="paid")
    def charge(self, amount: int, *, currency: str = "USD") -> str:
        return self.charge.key

    @state.transition(source="new", target="failed")
    def fail(self) -> None:
        pass

    @state.transition(source="new", target="failed")
    def explain(self, reason: str) -> None:
        pass

    @state.transition(source="new", target="failed")
    def reject(self, *, reason: str = "") -> None:
        pass

    @state.transition(source="new", target=State.RETURN_VALUE("paid", "failed"))
    def decide(self, *, key: int) -> str:
        return "paid"


class ChildPayment(Payment):
    @Payment.state.super()
    def charge(self, amount: int, *, currency: str = "USD") -> str:
        return super().charge.original(amount, currency=currency)


async def ordinary(flow: Flow, child: Child) -> None:
    assert_type(flow.finish(2, force=True), str)
    assert_type(flow.finish(2, label="x", force=False), str)
    assert_type(flow.finish.can_proceed(), bool)
    assert_type(Flow.finish.slug, str)
    assert_type(child.finish(1, force=False), str)
    assert_type(await flow.start(count=2), int)
    can_proceed(child.finish)
    Flow.state.get_outgoing_transitions("new")
    flow.finish(count=1, force=True)  # type: ignore[call-arg]
    flow.finish(1, "", True)  # type: ignore[call-arg]
    flow.finish(1)  # type: ignore[call-arg]
    child.finish("bad", force=False)  # type: ignore[arg-type]
    await flow.start("bad")  # type: ignore[arg-type]
    flow.finish.key  # type: ignore[attr-defined]
    flow.finish.retry("k")  # type: ignore[attr-defined]
    flow.finish.reconcile("k")  # type: ignore[attr-defined]
    flow.finish.typo()  # type: ignore[attr-defined]


def recover(p: Payment, key: str) -> None:
    assert_type(p.charge.key, str)
    assert_type(p.charge(amount=1), str)
    assert_type(p.charge.retry(key, 1, currency="EUR"), str)
    assert_type(p.decide.retry(key, key=42), str)
    assert_type(p.charge.reconcile(key, via=p.fail), None)
    assert_type(ChildPayment().charge.retry(key, 1), str)
    p.charge.reconcile(key, via=p.reject)
    p.decide.reconcile(key, "paid")
    p.charge("oops")  # type: ignore[arg-type]
    wrong: int = p.charge(1)  # type: ignore[assignment]
    wrong_retry: int = p.charge.retry(key, 1)  # type: ignore[assignment]
    invalid_key: int = p.charge.key  # type: ignore[assignment]
    p.charge.retry(5, 1)  # type: ignore[arg-type]
    p.charge.retry(key, "oops")  # type: ignore[arg-type]
    p.charge.retry(key, 1, currency=42)  # type: ignore[arg-type]
    p.charge.retry(key=key, amount=2)  # type: ignore[call-arg]
    p.charge.reconcile(1)  # type: ignore[arg-type]
    p.charge.reconcile(key, via=42)  # type: ignore[arg-type]
    p.charge.reconcile(key, via=lambda: None)  # type: ignore[arg-type]
    p.charge.reconcile(key, via=p.explain)  # type: ignore[arg-type]
    p.charge.reconcile(key, "paid", p.fail)  # type: ignore[call-arg]
    p.charge.typo()  # type: ignore[attr-defined]


class AsyncPayment:
    state = State(str, default="new", durable=True)

    @state.transition(source="new", target="paid")
    async def charge(self, amount: int, *, currency: str = "USD") -> str:
        return await self.charge.akey()

    @state.transition(source="new", target="failed")
    async def fail(self) -> None:
        pass

    @state.transition(source="new", target="authorized")
    async def authorize(self, amount: int) -> Any:
        return await self.authorize.akey()

    @state.transition(source="paid", target="refunded")
    def refund(self, amount: int) -> Any:
        return self.refund.key

    @state.transition(source="new", target="pending")
    def schedule(self, delay: int):
        return delay

    @state.transition(source="new", target="held")
    def hold(self) -> None:
        pass


async def async_recover(p: AsyncPayment, key: str) -> None:
    assert_type(await p.charge(1), str)
    assert_type(await p.charge.akey(), str)
    assert_type(await p.charge.ahas_perm(object()), bool)
    assert_type(await p.charge.alabel(), str)
    assert_type(await p.authorize.akey(), str)
    assert_type(await p.authorize.aretry(key, 1), Any)
    await p.authorize.aretry(key, "oops")  # type: ignore[arg-type]
    assert_type(await p.charge.aretry(key, 2, currency="EUR"), str)
    assert_type(await p.charge.areconcile(key, via=p.fail), None)
    await p.charge.areconcile(key, via=p.hold)
    await AsyncPayment.state.aget(p)
    await p.charge.aretry(key, "oops")  # type: ignore[arg-type]
    await p.charge.aretry(key, 1, currency=42)  # type: ignore[arg-type]
    await p.charge.areconcile(key, via=p.charge)  # type: ignore[arg-type]
    p.charge.key  # type: ignore[attr-defined]
    p.charge.retry(key, 1)  # type: ignore[attr-defined]
    await p.hold.akey()  # type: ignore[attr-defined]
    p.hold.reconcile(key, via=p.fail)  # type: ignore[arg-type]


def partial_annotations(p: AsyncPayment, key: str) -> None:
    assert_type(p.refund.key, str)
    assert_type(p.refund.retry(key, 1), Any)
    assert_type(p.schedule.key, str)
    p.refund("oops")  # type: ignore[arg-type]
    p.refund.retry(key, "oops")  # type: ignore[arg-type]
    p.schedule("oops")  # type: ignore[arg-type]
    p.schedule.retry(key)  # type: ignore[call-arg]
