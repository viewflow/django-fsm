"""Async model transition acceptance tests for #306."""

import asyncio
from contextlib import asynccontextmanager, closing
import gc
from unittest.mock import AsyncMock, Mock, call
import warnings

from django.contrib.auth.models import User
from django.db import models
from django.test import TestCase
from guardian.shortcuts import assign_perm

import django_fsm as fsm
from django_fsm.signals import post_transition, pre_transition

from . import passthrough


class AsyncOrder(models.Model):
    state = fsm.FSMField(default="new", protected=True)

    @fsm.transition(
        field=state, source="new", target="paid", permission="testapp.change_asyncorder"
    )
    @passthrough
    async def pay(self, gateway, *, save=True):
        receipt = await gateway.charge(self.pk, idempotency_key=f"pay-{self.pk}")
        if save:
            await self.asave(update_fields=["state"])
        return receipt


class PaymentTests(TestCase):
    async def test_ac2_receipt_and_explicit_save(self):
        for save in (True, False):
            with self.subTest(save=save):
                pk = (await AsyncOrder.objects.acreate()).pk
                order = await AsyncOrder.objects.aget(pk=pk)
                receipt = object()

                async def charge(*args, **kwargs):
                    self.assertEqual(order.state, "paid")
                    return receipt

                gateway = Mock(charge=AsyncMock(side_effect=charge))
                self.assertIs(await order.pay(gateway, save=save), receipt)
                gateway.charge.assert_awaited_once_with(pk, idempotency_key=f"pay-{pk}")
                self.assertEqual(order.state, "paid")
                fresh = await AsyncOrder.objects.aget(pk=pk)
                self.assertEqual(fresh.state, "paid" if save else "new")

    async def test_ac4_gateway_failure_before_save(self):
        order = await AsyncOrder.objects.acreate()
        error = ValueError("declined")
        gateway = Mock(charge=AsyncMock(side_effect=error))
        with self.assertRaises(ValueError) as caught:
            await order.pay(gateway)
        self.assertIs(caught.exception, error)
        self.assertEqual((await AsyncOrder.objects.aget(pk=order.pk)).state, "new")
        self.assertEqual(order.state, "new")

    async def test_ac5_string_permission_order(self):
        order = AsyncOrder()
        perm = "testapp.change_asyncorder"
        for granted in (True, False):
            with self.subTest(object_grant=granted):
                user = Mock(spec=["has_perm"])
                user.has_perm.side_effect = [granted, True]
                self.assertTrue(await fsm.ahas_transition_perm(order.pay, user))
                expected = [call(perm, order)]
                if granted:
                    self.assertEqual(user.has_perm.call_args_list, expected)
                else:
                    self.assertIn(
                        user.has_perm.call_args_list,
                        (expected + [call(perm)], expected + [call(perm, None)]),
                    )


class GuardianTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.order = AsyncOrder.objects.create()
        cls.other = AsyncOrder.objects.create()
        cls.local = User.objects.create(username="local")
        cls.global_user = User.objects.create(username="global")
        assign_perm("change_asyncorder", cls.local, cls.order)
        assign_perm("testapp.change_asyncorder", cls.global_user)

    async def test_ac5_guardian_object_and_global_grants(self):
        self.assertTrue(await fsm.ahas_transition_perm(self.order.pay, self.local))
        self.assertFalse(await fsm.ahas_transition_perm(self.other.pay, self.local))
        self.assertTrue(
            await fsm.ahas_transition_perm(self.other.pay, self.global_user)
        )


class GuardedJob(models.Model):
    status = fsm.FSMField(default="new")
    review = fsm.FSMField(default="new")

    async def allowed(self, user):
        return user.is_staff

    def ready(self):
        # A regular callable can return a coroutine too.
        return self.check_ready()

    async def check_ready(self):
        return False

    @status.transition(source="new", target="done", conditions=[fsm.this.ready])
    async def start(self):
        raise AssertionError("blocked transition entered body")

    @review.transition(source="new", target="done", permission=fsm.this.allowed)
    async def finish(self):
        pass


class PredicateTests(TestCase):
    async def test_ac5_django_bound_checks(self):
        job = GuardedJob()
        self.assertFalse(await fsm.acan_proceed(job.start))
        self.assertTrue(await fsm.acan_proceed(job.start, check_conditions=False))
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            await job.start()
        self.assertFalse(await fsm.ahas_transition_perm(job.finish, User()))
        self.assertTrue(await fsm.ahas_transition_perm(job.finish, User(is_staff=True)))
        await job.finish()
        self.assertEqual(job.review, "done")

    def test_ac5_sync_helpers_and_listings_reject_awaitables(self):
        job, user = GuardedJob(), User()
        for check, helper in (
            (lambda: fsm.can_proceed(job.start), "acan_proceed"),
            (lambda: fsm.has_transition_perm(job.finish, user), "ahas_transition_perm"),
            (lambda: list(job.get_available_status_transitions()), "acan_proceed"),
            (
                lambda: list(job.get_available_user_review_transitions(user)),
                "ahas_transition_perm",
            ),
        ):
            with (
                self.subTest(helper=helper, check=check),
                warnings.catch_warnings(record=True) as seen,
            ):
                warnings.simplefilter("always", RuntimeWarning)
                with self.assertRaisesRegex(TypeError, helper):
                    check()
                gc.collect()
                self.assertFalse(
                    [str(w.message) for w in seen if "never awaited" in str(w.message)]
                )


async def resolve(job, value, *, token):
    await job.step("resolve", value, token)
    return value


def resolve_sync(job, value, *, token):
    job.events.append(("resolve", value, token))
    return value


class AsyncJob(models.Model):
    status = fsm.FSMField(
        default="new",
        state_choices=[
            ("new", "New", "NewAsyncJob"),
            ("done", "Done", "DoneAsyncJob"),
            ("failed", "Failed", "FailedAsyncJob"),
        ],
    )
    phase = fsm.FSMField(default="a")

    async def step(self, name, *args):
        self.events.append((name, *args))
        if name == self.pause:
            self.entered.set()
            await self.release.wait()
        if name == self.fail_at:
            raise self.error

    async def ready(self):
        await self.step("condition")
        return True

    @status.transition(
        source="new",
        target=fsm.GET_STATE(resolve, states=["done"]),
        conditions=[ready],
        on_error="failed",
    )
    async def compute(self, value, *, token):
        await self.step("body", self.status, type(self))
        return token

    @status.transition(
        source="new", target=fsm.GET_STATE(resolve_sync, states=["done"])
    )
    async def select(self, value, *, token):
        await self.step("body", self.status, type(self))
        return token

    @status.transition(source="new", target=fsm.RETURN_VALUE("done"), on_error="failed")
    async def decide(self, value):
        await self.step("body", self.status, type(self))
        return value

    @status.transition(source="new", target="done", on_error="failed")
    async def finish(self, value, *, token):
        await self.step("body", self.status, type(self))
        return token

    def can_inspect(self):
        self.events.append(("check",))
        return True

    @fsm.transition(field=status, source="*", target=None, conditions=[can_inspect])
    def inspect(self):
        return self.status

    @fsm.transition(field=status, source="*", target=None, conditions=[can_inspect])
    async def probe(self):
        return self.status

    @phase.transition(source="a", target="b")
    async def advance(self):
        return self.phase


class NewAsyncJob(AsyncJob):
    class Meta:
        proxy = True


class DoneAsyncJob(AsyncJob):
    class Meta:
        proxy = True


class FailedAsyncJob(AsyncJob):
    class Meta:
        proxy = True


def new_job(*, pause=None, fail_at=None):
    job = AsyncJob()
    job.events = []
    job.pause = pause
    job.fail_at = fail_at
    job.error = ValueError(fail_at)
    job.entered = asyncio.Event()
    job.release = asyncio.Event()
    return job


@asynccontextmanager
async def suspended(job, pending):
    """Wake on early completion too, and never leave a task behind."""
    task = asyncio.create_task(pending)
    task.add_done_callback(lambda _: job.entered.set())
    try:
        await asyncio.wait_for(job.entered.wait(), 5)
        if task.done():
            await task
            raise AssertionError(f"transition finished before {job.pause}")
        yield task
    finally:
        job.release.set()
        await asyncio.gather(task, return_exceptions=True)


class LifecycleTests(TestCase):
    def listen(self, *, asynchronous=False):
        self.posts = []
        self.payloads = []

        def sync_receiver(signal, sender, instance, **data):
            if isinstance(instance, AsyncJob) and data["field"].name == "status":
                name = "pre" if signal is pre_transition else "post"
                self.payloads.append((name, sender, instance, data))
                instance.events.append((name + "_sync", instance.status))
                if not asynchronous and name == "post":
                    self.posts.append(data)

        async def async_receiver(signal, sender, instance, **data):
            if isinstance(instance, AsyncJob) and data["field"].name == "status":
                name = "pre" if signal is pre_transition else "post"
                if name == "post":
                    self.posts.append(data)
                self.payloads.append((name, sender, instance, data))
                await instance.step(name, instance.status)
                instance.events.append((name + "_end",))

        for signal in (pre_transition, post_transition):
            receivers = (
                [sync_receiver, async_receiver] if asynchronous else [sync_receiver]
            )
            for receiver in receivers:
                signal.connect(receiver, weak=False)
                self.addCleanup(signal.disconnect, receiver)

    async def test_ac1_lazy_call_and_source_check_at_await(self):
        self.listen()
        job = new_job()
        with closing(job.finish(1, token=2)) as pending:
            self.assertEqual((job.status, job.events, self.payloads), ("new", [], []))
            await job.finish(3, token=4)
            events = list(job.events)
            with self.assertRaises(fsm.NoTransition):
                await pending
            self.assertEqual(job.events, events)
            self.assertEqual(len(self.posts), 1)

    async def test_ac3_ac6_phase_boundaries_and_payload(self):
        self.listen(asynchronous=True)
        job = new_job(pause="body")
        token = object()
        async with suspended(job, job.finish(1, token=token)) as task:
            self.assertCountEqual(
                job.events[:-1], [("pre_sync", "new"), ("pre", "new"), ("pre_end",)]
            )
            self.assertEqual(job.events[-1], ("body", "done", DoneAsyncJob))
            self.assertEqual(self.posts, [])
            job.release.set()
            self.assertIs(await task, token)
        self.assertCountEqual(
            job.events[4:], [("post_sync", "done"), ("post", "done"), ("post_end",)]
        )
        self.assertEqual([p[0] for p in self.payloads], ["pre", "pre", "post", "post"])
        for _, sender, instance, data in self.payloads:
            self.assertIs(sender, NewAsyncJob)
            self.assertIs(instance, job)
            self.assertIs(data["field"], AsyncJob._meta.get_field("status"))
            self.assertEqual(data["name"], "finish")
            self.assertEqual((data["source"], data["target"]), ("new", "done"))
            self.assertEqual(data["method_args"], (1,))
            self.assertEqual(data["method_kwargs"], {"token": token})

    async def test_ac3_get_state_sync_and_async_after_pre(self):
        self.listen()
        for method in ("compute", "select"):
            with self.subTest(method=method):
                job = new_job()
                token = object()
                self.assertIs(await getattr(job, method)("done", token=token), token)
                names = [event[0] for event in job.events]
                self.assertEqual(names.count("resolve"), 1)
                self.assertLess(names.index("pre_sync"), names.index("resolve"))
                self.assertEqual(
                    job.events[names.index("resolve") : names.index("body") + 1],
                    [("resolve", "done", token), ("body", "done", DoneAsyncJob)],
                )
                self.assertEqual(self.posts[-1]["target"], "done")

    async def test_ac3_return_value_after_body(self):
        self.listen()
        job = new_job()
        self.assertEqual(await job.decide("done"), "done")
        self.assertIn(("body", "new", NewAsyncJob), job.events)
        self.assertEqual((job.status, self.posts[0]["target"]), ("done", "done"))

    async def test_ac3_ac4_invalid_target_before_or_after_body(self):
        self.listen()
        for method in ("compute", "decide", "select"):
            with self.subTest(method=method):
                self.posts.clear()
                job = new_job()
                kwargs = {} if method == "decide" else {"token": 2}
                with self.assertRaises(fsm.InvalidTargetState) as caught:
                    await getattr(job, method)("invalid", **kwargs)
                self.assertEqual(
                    [e[0] for e in job.events].count("body"), int(method == "decide")
                )
                if method == "compute":
                    self.assertIn(("resolve", "invalid", 2), job.events)
                if method == "select":
                    self.assertEqual(
                        (job.status, type(job), self.posts), ("new", NewAsyncJob, [])
                    )
                else:
                    self.assert_failure(job, caught.exception)

    def assert_failure(self, job, error):
        self.assertEqual((job.status, type(job)), ("failed", FailedAsyncJob))
        self.assertEqual(len(self.posts), 1)
        self.assertIs(self.posts[0]["exception"], error)
        self.assertEqual(self.posts[0]["target"], "failed")

    async def test_ac4_ac6_failure_by_phase(self):
        self.listen(asynchronous=True)
        for stage in ("pre", "resolve", "body", "post"):
            with self.subTest(stage=stage):
                self.posts.clear()
                job = new_job(fail_at=stage)
                with self.assertRaises(ValueError) as caught:
                    await job.compute("done", token=1)
                self.assertIs(caught.exception, job.error)
                if stage == "pre":
                    self.assertNotIn("resolve", [event[0] for event in job.events])
                    self.assertNotIn("body", [event[0] for event in job.events])
                    self.assertEqual(
                        (job.status, type(job), self.posts), ("new", NewAsyncJob, [])
                    )
                elif stage == "post":
                    self.assertEqual((job.status, type(job)), ("done", DoneAsyncJob))
                    self.assertEqual([post["target"] for post in self.posts], ["done"])
                else:
                    self.assert_failure(job, job.error)

    async def test_ac4_ac6_ac8_cancel_by_phase_and_release(self):
        self.listen(asynchronous=True)
        for stage in ("condition", "pre", "resolve", "body", "post"):
            with self.subTest(stage=stage):
                self.posts.clear()
                job = new_job(pause=stage)
                async with suspended(job, job.compute("done", token=1)) as task:
                    if stage == "body":
                        self.assertEqual(
                            (job.status, type(job)), ("done", DoneAsyncJob)
                        )
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                if stage == "post":
                    self.assertEqual((job.status, type(job)), ("done", DoneAsyncJob))
                    self.assertEqual([post["target"] for post in self.posts], ["done"])
                else:
                    self.assertEqual(
                        (job.status, type(job), self.posts), ("new", NewAsyncJob, [])
                    )
                self.assertEqual(await job.probe(), job.status)

    async def test_ac8_ownership_from_conditions_through_post(self):
        self.listen(asynchronous=True)
        for stage in ("condition", "body", "post"):
            with self.subTest(stage=stage):
                job = new_job(pause=stage)
                async with suspended(job, job.compute("done", token=1)) as task:
                    with self.assertRaises(RuntimeError):
                        job.inspect()
                    with self.assertRaises(RuntimeError):
                        await asyncio.wait_for(job.probe(), 5)
                    # The sync post receiver for compute may still be running.
                    # Neither competing call may reach its condition or signals.
                    self.assertNotIn(("check",), job.events)
                    for _, _, instance, data in self.payloads:
                        if instance is job:
                            self.assertEqual(data["name"], "compute")
                    self.assertEqual(await asyncio.wait_for(job.advance(), 5), "b")
                    self.assertEqual(await asyncio.wait_for(new_job().probe(), 5), "new")
                    job.release.set()
                    self.assertEqual(await task, 1)
                self.assertEqual(await job.probe(), "done")

    async def test_ac8_release_on_failure(self):
        self.listen()
        job = new_job(fail_at="body")
        with self.assertRaises(ValueError):
            await asyncio.create_task(job.finish(1, token=2))
        self.assertEqual(await job.probe(), "failed")


class NestedJob(models.Model):
    state = fsm.FSMField(default="new")

    @state.transition(source="new", target="running")
    async def run(self):
        self.finish()

    @state.transition(source="running", target="done")
    def finish(self):
        self.events.append(("body", self.state))


class NestedSignalTests(TestCase):
    def test_sync_dispatch_outside_loop_can_await_receiver(self):
        async def listener(instance, **kwargs):
            instance.events.append(("post", instance.state))

        post_transition.connect(listener, sender=NestedJob)
        self.addCleanup(post_transition.disconnect, listener, sender=NestedJob)
        job = NestedJob(state="running")
        job.events = []
        job.finish()
        self.assertEqual(job.events, [("body", "done"), ("post", "done")])

    async def test_sync_step_checks_receivers_before_dispatch(self):
        def record(signal, instance, name, **kwargs):
            phase = "pre" if signal is pre_transition else "post"
            instance.events.append((phase, name))

        async def listener(instance, name, **kwargs):
            instance.events.append(("async", name))

        # An async receiver for another sender must not block the retry.
        post_transition.connect(listener, sender=AsyncOrder)
        self.addCleanup(post_transition.disconnect, listener, sender=AsyncOrder)
        for signal in (pre_transition, post_transition):
            signal.connect(record, sender=NestedJob)
            self.addCleanup(signal.disconnect, record, sender=NestedJob)

        for signal in (pre_transition, post_transition):
            with self.subTest(signal=signal):
                job = NestedJob()
                job.events = []
                signal.connect(listener, sender=NestedJob)
                try:
                    with self.assertRaisesRegex(RuntimeError, "async def"):
                        await job.run()
                finally:
                    signal.disconnect(listener, sender=NestedJob)
                self.assertEqual(job.state, "new")
                expected = [("pre", "run")]
                if signal is pre_transition:
                    expected.append(("async", "run"))
                self.assertCountEqual(job.events, expected)

                job.events.clear()
                await asyncio.create_task(job.run())
                self.assertEqual(job.state, "done")
                self.assertEqual(
                    job.events,
                    [
                        ("pre", "run"),
                        ("pre", "finish"),
                        ("body", "done"),
                        ("post", "finish"),
                        ("post", "run"),
                    ],
                )
