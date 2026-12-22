# mypy: warn-unused-ignores
# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Consumer examples checked by both mypy and pyright."""

from typing import Any, Callable, assert_type

from django.db import models

from django_fsm import (
    ConcurrentTransition,
    ConcurrentTransitionMixin,
    FSMField,
    FSMIntegerField,
    FSMKeyField,
    FSMModelMixin,
    GET_STATE,
    RETURN_VALUE,
    State,
    StateData,
    can_proceed,
    chart,
    has_transition_perm,
    this,
    transition,
)
from django_fsm.signals import post_transition


class Stage(models.TextChoices):
    NEW = "new", "New"
    DONE = "done", "Done"


class Review:
    state = State(Stage, default=Stage.NEW)

    @state.transition(
        source=Stage.NEW,
        target=Stage.DONE,
        conditions=[this.ready],
        permission=this.can_publish,
    )
    def publish(self) -> str:
        return str(self.state)

    def ready(self) -> bool:
        return True

    def can_publish(self, user: Any) -> bool:
        return bool(user)

    @state.on_success()
    def changed(self, method: Any, source: Any, target: Any) -> None:
        pass


class StoredStage(models.Model):
    name: Any = models.CharField(max_length=50)


class Job(FSMModelMixin, ConcurrentTransitionMixin, models.Model):
    status = FSMField(default="new", protected=True)
    phase = FSMIntegerField(default=0)
    # The Django plugin cannot resolve foreign keys on an unregistered model.
    key: FSMKeyField = FSMKeyField(StoredStage, null=True, on_delete=models.PROTECT)

    @transition(
        field=status, source="new", target="running", permission="app.start_job"
    )
    def start(self, value: int = 0) -> int:
        return value

    @transition(field="status", source="running", target="done", on_error="failed")
    def finish(self) -> None:
        pass

    @phase.transition(
        source=0, target=RETURN_VALUE(1, 2), conditions=[lambda job: bool(job.pk)]
    )
    def advance(self, value: int) -> int:
        return value

    @phase.transition(
        source=1, target=GET_STATE(lambda job, value: value, states=[0, 2])
    )
    def select(self, value: int) -> None:
        pass


def use(review: Review, job: Job, user: Any) -> None:
    if review.publish.can_proceed() and review.publish.has_perm(user):
        review.publish()
    chart(Review.state)
    chart(Job.status)
    assert_type(Job.phase, FSMIntegerField)
    assert_type(Job.key, FSMKeyField)
    if can_proceed(job.start) and has_transition_perm(job.start, user):
        job.start(1)
    for item in job.get_available_status_transitions():
        print(item.name, item.target)
    try:
        job.save(update_fields=["status"])
    except ConcurrentTransition:
        job.refresh_from_db(fields=["phase"])


def receiver(
    sender: Any, instance: Job, source: Any, target: Any, **kwargs: Any
) -> None:
    pass


post_transition.connect(receiver, sender=Job)


# AC7. Typed consumers may combine ordinary and asynchronous predicates.
async def ready(job: Job) -> bool:
    return bool(job.pk)


async def allowed(job: Job, user: Any) -> bool:
    return bool(user)


class AsyncJob(Job):
    @transition(
        field="status",
        source="new",
        target="done",
        conditions=[lambda job: True, ready],
        permission=allowed,
    )
    async def complete(self) -> int:
        return 42


async def use_async(job: AsyncJob, user: Any) -> int:
    from django_fsm import acan_proceed, ahas_transition_perm

    if await acan_proceed(job.complete) and await ahas_transition_perm(
        job.complete, user
    ):
        return assert_type(await job.complete(), int)
    return 0


class DurablePayment(models.Model):
    state = FSMField(default=Stage.NEW, durable=True)
    receipt: Any = models.CharField(max_length=100, default="")

    @state.transition(source=Stage.NEW, target=Stage.DONE, results=["receipt"])
    def charge(self, provider: Callable[[str], str]) -> None:
        key: str = self.charge.key
        self.receipt = provider(key)

    @transition(field=state, source=Stage.NEW, target=Stage.NEW)
    def cancel(self, *, reason: str = "") -> bool:
        return bool(reason)

    @transition(field=state, source=Stage.DONE, target=Stage.NEW)
    def refund(self, amount: int) -> Any:
        return self.refund.key

    @charge.commit
    def verify_receipt(self) -> None:
        if not self.receipt:
            raise ValueError("Missing receipt")


def ready_payments() -> models.Q:
    return DurablePayment.state.ready(Stage.NEW)


def recover_payment(
    payment: DurablePayment,
    key: str,
    provider: Callable[[str], str],
    receipt: str | None,
) -> None:
    if receipt is None:
        payment.charge.retry(key, provider)
    else:
        payment.receipt = receipt
        payment.charge.reconcile(key)


class Durable:
    state = State(Stage, default=Stage.NEW, durable=True)
    record = StateData(Stage.NEW)

    @state.getter()
    def load(self) -> StateData:
        return self.record

    @state.setter()
    def save(self, previous: StateData, current: StateData, transition: str) -> None:
        assert current.version == previous.version + 1
        self.record = current

    @state.transition(source=Stage.NEW, target=Stage.DONE)
    def charge(self, provider: Any) -> str:
        key: str = self.charge.key
        return str(provider(key))

    @state.transition(source=Stage.NEW, target=Stage.NEW)
    def fail(self) -> None:
        pass


def recover_durable(job: Durable, provider: Any, confirmed: bool) -> None:
    key = job.record.key
    if key is None:
        return
    if confirmed:
        job.charge.reconcile(key)
    else:
        job.charge.reconcile(key, via=job.fail)
    job.charge.retry(key, provider)


def django_signatures(
    job: Job, payment: DurablePayment, provider: Callable[[str], str]
) -> None:
    assert_type(job.start(value=1), int)
    assert_type(job.finish(), None)
    assert_type(payment.charge.retry("k", provider), None)
    assert_type(payment.cancel.retry("k", reason="duplicate"), bool)
    assert_type(payment.charge.reconcile("k", via=payment.cancel), None)
    assert_type(payment.verify_receipt(), None)
    assert_type(job.advance(1), int)
    assert_type(payment.charge.key, str)
    assert_type(payment.refund.key, str)
    assert_type(payment.refund.retry("k", 1), Any)
    payment.refund("wrong")  # type: ignore[arg-type]
    payment.refund.retry("k", "wrong")  # type: ignore[arg-type]
    job.start("wrong")  # type: ignore[arg-type]
    job.finish(1)  # type: ignore[call-arg]
    job.advance("wrong")  # type: ignore[arg-type]
    job.finish.key  # type: ignore[attr-defined]
    job.start.retry("k")  # type: ignore[attr-defined]
    payment.cancel.retry("k", reason=1)  # type: ignore[arg-type]
    payment.charge(42)  # type: ignore[arg-type]
    payment.charge.retry("k", 42)  # type: ignore[arg-type]
    payment.charge.retry(1, provider)  # type: ignore[arg-type]
    payment.charge.reconcile("k", via=job.finish)  # type: ignore[arg-type]
