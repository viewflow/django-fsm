"""Drive durable transitions to specific await points without timing races."""

import asyncio
import inspect
import unittest
from functools import wraps

import django_fsm as fsm


class Stale(Exception):
    pass


class Store:
    def __init__(self):
        self.record = fsm.StateData("pending")
        self.writes = []
        self.calls = []
        self.effects = set()

    def save(self, previous, current, transition):
        if previous != self.record:
            raise Stale
        self.record = current
        self.writes.append((current, transition))


class Payment:
    state = fsm.State(str, default="pending", durable=True)
    other = fsm.State(str, default="new", durable=True)

    def __init__(self, store, pause=None):
        self.store = store
        self.pause = pause
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()
        self.events = []
        self.allowed = True

    async def checkpoint(self, name):
        self.events.append(name)
        if self.pause == name:
            self.paused.set()
            await asyncio.wait_for(self.resume.wait(), 5)

    @state.getter()
    async def load(self):
        record = self.store.record
        await self.checkpoint("read")
        return record

    @state.setter()
    async def save(self, previous, current, transition):
        phase = "claim" if current.key else "completion"
        await self.checkpoint(phase)
        assert self.state == await Payment.state.aget(self)
        self.store.save(previous, current, transition)
        await self.checkpoint(phase + " committed")

    @state.on_success()
    async def notify(self, method, source, target, **kwargs):
        assert self.store.record.key is None
        await self.checkpoint("notify")

    async def eligible(self):
        await self.checkpoint("condition")
        return self.allowed

    @state.transition(
        source="pending", target="paid", conditions=[eligible], permission=None
    )
    async def charge(self, *, lose_reply=False, skip_key=False):
        assert self.state == "paid"
        await self.checkpoint("body")
        if skip_key:
            return
        key = await self.charge.akey()
        assert key == await self.charge.akey()
        await self.checkpoint("before send")
        self.store.calls.append(key)
        self.store.effects.add(key)
        await self.checkpoint("accepted")
        if lose_reply:
            raise TimeoutError
        return "receipt"

    @state.transition(source="pending", target="failed", conditions=[eligible])
    async def decline(self):
        await self.checkpoint("decline")
        self.close()

    @state.transition(source="failed", target="closed")
    def close(self):
        self.events.append("close")

    @state.transition(source="pending", target="pending")
    def defer(self):
        self.events.append("defer")

    @other.setter()
    def save_other(self, previous, current, transition):
        pass

    @other.transition(source="new", target="done")
    async def finish(self):
        pass


class SyncPayment:
    state = fsm.State(str, default="pending", durable=True)

    def __init__(self, store):
        self.store = store

    @state.getter()
    def load(self):
        return self.store.record

    @state.setter()
    def save(self, previous, current, transition):
        self.store.save(previous, current, transition)

    @state.transition(source="pending", target="paid")
    def charge(self, lose_reply=False):
        key = self.charge.key
        self.store.calls.append(key)
        self.store.effects.add(key)
        if lose_reply:
            raise TimeoutError


class AsyncDurableTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store()
        self.p = Payment(self.store)

    async def claim(self):
        with self.assertRaises(TimeoutError):
            await self.p.charge(lose_reply=True)
        return self.store.record.key

    async def test_lazy_and_ordered(self):
        p = self.p
        call = p.charge()
        self.assertEqual(p.events, [])
        self.assertEqual(await call, "receipt")
        self.assertEqual(
            p.events,
            [
                "read",
                "condition",
                "body",
                "claim",
                "claim committed",
                "before send",
                "accepted",
                "completion",
                "completion committed",
                "notify",
            ],
        )
        (key,) = self.store.calls
        self.assertTrue(key)
        self.assertEqual(
            self.store.writes,
            [
                (fsm.StateData("pending", 1, key, "charge"), "charge"),
                (fsm.StateData("paid", 2), "charge"),
            ],
        )
        self.assertEqual(await Payment.state.aget(p), "paid")
        with self.assertRaisesRegex(TypeError, "aget"):
            _ = p.state
        with self.assertRaises(RuntimeError):
            await p.charge.akey()

    async def test_admission_and_recovery(self):
        p = self.p
        self.assertTrue(await fsm.acan_proceed(p.charge))
        self.assertTrue(await fsm.ahas_transition_perm(p.charge, None))
        key = await self.claim()
        before = self.store.record
        self.assertFalse(await fsm.acan_proceed(p.charge, False))
        self.assertFalse(await fsm.ahas_transition_perm(p.charge, None))
        with self.assertRaises(fsm.RecoveryRequired):
            await p.charge()
        with self.assertRaises(fsm.RecoveryConflict):
            await p.charge.areconcile("wrong")
        with self.assertRaises(fsm.RecoveryConflict):
            await p.decline.aretry(key)
        with self.assertRaises(fsm.RecoveryConflict):
            await p.charge.aretry(key, skip_key=True)
        with self.assertRaises(fsm.RecoveryConflict):
            await p.charge.areconcile(key, "paid")
        with self.assertRaises(fsm.RecoveryConflict):
            await p.charge.areconcile(key, via=Payment(self.store).decline)
        p.allowed = False
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            await p.charge.aretry(key)
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            await p.charge.areconcile(key, via=p.decline)
        self.assertEqual(self.store.record, before)
        p.events.clear()
        await p.charge.areconcile(key)
        self.assertEqual(
            p.events, ["read", "completion", "completion committed", "notify"]
        )
        self.assertEqual(self.store.record, fsm.StateData("paid", 2))
        for call in (p.charge.aretry, p.charge.areconcile):
            with self.assertRaises(fsm.RecoveryConflict):
                await call(key)
        self.assertEqual(self.store.calls, [key])

    async def test_permission_and_label_during_recovery(self):
        class Transfer(Payment):
            async def allowed_to_send(self, user):
                self.events.append(user)
                return user == "operator"

            @Payment.state.transition(
                source="pending",
                target="paid",
                conditions=[Payment.eligible],
                permission=fsm.this.allowed_to_send,
                label="Send money",
            )
            async def send(self):
                await self.send.akey()
                raise TimeoutError

        p = Transfer(self.store)
        p.allowed = False
        self.assertFalse(await fsm.ahas_transition_perm(p.send, "operator"))
        self.assertTrue(await p.send.ahas_perm("operator"))
        p.allowed = True
        with self.assertRaises(TimeoutError):
            await p.send()
        claim = self.store.record
        p.allowed = False
        p.events.clear()
        self.assertFalse(await fsm.ahas_transition_perm(p.send, "operator"))
        self.assertTrue(await p.send.ahas_perm("operator"))
        self.assertFalse(await p.send.ahas_perm("guest"))
        self.assertEqual(await p.send.alabel(), "Send money")
        self.assertEqual(
            p.events, ["read", "read", "operator", "read", "guest", "read"]
        )
        self.assertEqual(self.store.writes, [(claim, "send")])

        await p.send.areconcile(claim.key)
        self.assertFalse(await p.send.ahas_perm("operator"))
        self.assertEqual(await p.send.alabel(), "Send")

    async def test_via_local_chain_and_self_loop(self):
        for via, target, hooks in (("decline", "closed", 2), ("defer", "pending", 1)):
            with self.subTest(via=via):
                p = Payment(Store())
                with self.assertRaises(TimeoutError):
                    await p.charge(lose_reply=True)
                key = p.store.record.key
                await p.charge.areconcile(key, via=getattr(p, via))
                self.assertEqual(p.store.calls, [key])
                self.assertEqual(len(p.store.writes), 2)
                self.assertEqual(p.store.writes[-1], (fsm.StateData(target, 2), via))
                self.assertEqual(p.events.count("notify"), hooks)

    def test_sync_reconcile_rejects_async_via_before_callbacks(self):
        events = []

        class MixedPayment(SyncPayment):
            def eligible(self):
                events.append("condition")
                return True

            def choose(self):
                events.append("resolver")
                return "failed"

            @SyncPayment.state.transition(
                source="pending",
                target=fsm.GET_STATE(choose, ["failed"]),
                conditions=[eligible],
            )
            async def decline(self):
                events.append("body")

        p = MixedPayment(self.store)
        with self.assertRaises(TimeoutError):
            p.charge(lose_reply=True)
        claim = self.store.record
        with self.assertRaises(fsm.RecoveryConflict):
            p.charge.reconcile("wrong", via=p.decline)
        with self.assertRaises(TypeError) as caught:
            p.charge.reconcile(claim.key, via=p.decline)
        self.assertEqual(events, [])
        self.assertIn("via", str(caught.exception))
        self.assertEqual(self.store.writes, [(claim, "charge")])
        p.charge.reconcile(claim.key)
        self.assertEqual(self.store.record, fsm.StateData("paid", 2))

    async def test_mixed_workers(self):
        sync = SyncPayment(self.store)
        with self.assertRaises(TimeoutError):
            sync.charge(lose_reply=True)
        key = self.store.record.key
        with self.assertRaises(TimeoutError):
            await self.p.charge.aretry(key, lose_reply=True)
        self.assertEqual(self.store.record, fsm.StateData("pending", 2, key, "charge"))
        sync.charge.retry(key)
        self.assertEqual(self.store.record, fsm.StateData("paid", 4))
        self.assertEqual(self.store.calls, [key, key, key])
        self.assertEqual(self.store.effects, {key})

    def test_asyncio_run_cannot_read_live_state_in_a_sync_transition(self):
        class BridgedPayment(SyncPayment):
            @SyncPayment.state.transition(source="pending", target="paid")
            def send(self):
                async def provider(key):
                    self.store.calls.append(key)
                    return self.state

                asyncio.run(provider(self.send.key))

        p = BridgedPayment(self.store)
        with self.assertRaisesRegex(RuntimeError, "Another task"):
            p.send()
        (key,) = self.store.calls
        self.assertEqual(self.store.record, fsm.StateData("pending", 1, key, "send"))
        p.send.reconcile(key)
        self.assertEqual(self.store.record, fsm.StateData("paid", 2))

    async def test_timeout_during_claim_keeps_key_for_retry(self):
        class TimedPayment(Payment):
            @Payment.state.transition(source="pending", target="paid")
            async def send(self):
                async with asyncio.timeout(5) as self.deadline:
                    key = await self.send.akey()
                    self.store.calls.append(key)

        p = TimedPayment(self.store, "claim")
        task = asyncio.create_task(p.send())
        await asyncio.wait_for(p.paused.wait(), 2)
        # Expire the caller's timeout while the setter owns the write.
        p.deadline.reschedule(0)
        p.resume.set()
        with self.assertRaises(TimeoutError):
            await task
        key = self.store.record.key
        self.assertTrue(key)
        self.assertEqual(self.store.record, fsm.StateData("pending", 1, key, "send"))
        self.assertEqual(self.store.calls, [])

        await asyncio.wait_for(p.send.aretry(key), 5)
        self.assertEqual(self.store.calls, [key])
        self.assertEqual(self.store.record, fsm.StateData("paid", 3))

    async def test_same_instance_excludes_other_tasks(self):
        for phase in ("read", "body", "claim", "accepted", "completion"):
            with self.subTest(phase=phase):
                p = Payment(Store(), phase)
                task = asyncio.create_task(p.charge())
                try:
                    await asyncio.wait_for(p.paused.wait(), 2)
                    for call in (
                        p.charge,
                        p.charge.akey,
                        lambda: Payment.state.aget(p),
                        lambda: fsm.acan_proceed(p.charge),
                        lambda: p.charge.ahas_perm(None),
                        p.charge.alabel,
                    ):
                        with self.assertRaisesRegex(RuntimeError, "Another task"):
                            await call()
                    with self.assertRaisesRegex(RuntimeError, "Another task"):
                        _ = p.state
                    with self.assertRaisesRegex(RuntimeError, "Another task"):
                        p.defer()
                    await p.finish()
                    self.assertEqual(p.other, "done")
                finally:
                    p.resume.set()
                    await task
                self.assertEqual(len(p.store.calls), 1)

    async def test_two_copies_only_winner_sends(self):
        loser = Payment(self.store, "claim")
        task = asyncio.create_task(loser.charge())
        await asyncio.wait_for(loser.paused.wait(), 2)
        await self.p.charge()
        loser.resume.set()
        with self.assertRaises(Stale):
            await task
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.store.record, fsm.StateData("paid", 2))

    async def test_renewal_fences_late_response_and_stale_recovery(self):
        late = Payment(self.store, "accepted")
        original = asyncio.create_task(late.charge())
        await asyncio.wait_for(late.paused.wait(), 2)
        key = self.store.record.key
        stale = Payment(self.store, "read")
        stale_retry = asyncio.create_task(stale.charge.aretry(key))
        await asyncio.wait_for(stale.paused.wait(), 2)
        verified = Payment(self.store, "completion")
        stale_reconcile = asyncio.create_task(verified.charge.areconcile(key))
        await asyncio.wait_for(verified.paused.wait(), 2)
        with self.assertRaises(TimeoutError):
            await self.p.charge.aretry(key, lose_reply=True)
        late.resume.set()
        stale.resume.set()
        verified.resume.set()
        for task in (original, stale_retry, stale_reconcile):
            with self.assertRaises(Stale):
                await task
        self.assertEqual(self.store.record, fsm.StateData("pending", 2, key, "charge"))
        self.assertEqual(self.store.calls, [key, key])
        self.assertEqual(self.store.effects, {key})
        await self.p.charge.areconcile(key)
        self.assertEqual(self.store.record, fsm.StateData("paid", 3))

    async def test_cancellation(self):
        for phase, version, calls in (
            ("read", 0, 0),
            ("condition", 0, 0),
            ("body", 0, 0),
            ("claim", 1, 0),
            ("claim committed", 1, 0),
            ("before send", 1, 0),
            ("accepted", 1, 1),
            ("completion", 2, 1),
            ("completion committed", 2, 1),
            ("notify", 2, 1),
        ):
            with self.subTest(phase=phase):
                store = Store()
                p = Payment(store, phase)
                task = asyncio.create_task(p.charge())
                await asyncio.wait_for(p.paused.wait(), 2)
                task.cancel()
                if phase.startswith(("claim", "completion")):
                    # Give each cancellation a turn while the setter is blocked.
                    await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    with self.assertRaisesRegex(RuntimeError, "Another task"):
                        await Payment.state.aget(p)
                    p.resume.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                key = store.writes[0][0].key if version else None
                expected = (
                    fsm.StateData("pending"),
                    fsm.StateData("pending", 1, key, "charge"),
                    fsm.StateData("paid", 2),
                )[version]
                self.assertEqual(store.record, expected)
                self.assertEqual(len(store.writes), version)
                self.assertEqual(store.calls, [key] * calls)
                self.assertEqual(store.effects, set(store.calls))
                if phase.startswith("completion"):
                    self.assertNotIn("notify", p.events)
                p.pause = None
                self.assertEqual(await Payment.state.aget(p), expected.value)
                worker = Payment(store)
                if version == 1:
                    self.assertTrue(key)
                    self.assertEqual(await worker.charge.aretry(key), "receipt")
                    self.assertEqual(store.record, fsm.StateData("paid", 3))
                    self.assertEqual(store.effects, {key})
                elif version == 0:
                    await worker.charge()
                else:
                    self.assertFalse(await fsm.acan_proceed(worker.charge))

    async def test_cancelled_losing_claim_observes_the_storage_failure(self):
        p = Payment(self.store, "claim")
        task = asyncio.create_task(p.charge())
        await asyncio.wait_for(p.paused.wait(), 2)
        with self.assertNoLogs("asyncio", level="ERROR"):
            task.cancel()
            await self.p.charge()
            p.resume.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
        self.assertIsInstance(caught.exception.__cause__, Stale)
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(await Payment.state.aget(p), "paid")

    async def test_cancelled_local_recovery_keeps_the_claim(self):
        key = await self.claim()
        p = Payment(self.store, "decline")
        task = asyncio.create_task(p.charge.areconcile(key, via=p.decline))
        await asyncio.wait_for(p.paused.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.record, fsm.StateData("pending", 1, key, "charge"))
        await p.charge.areconcile(key)
        self.assertEqual(self.store.calls, [key])


class ShutdownTests(unittest.TestCase):
    def test_no_getter_keeps_last_successful_write_on_cancelled_completion(self):
        entered = asyncio.Event()

        class Flow:
            state = fsm.State(str, default="pending", durable=True)

            @state.setter()
            async def save(self, previous, current, transition):
                if not current.key:
                    entered.set()
                    await asyncio.Event().wait()

            @state.transition(source="pending", target="paid")
            async def charge(self):
                self.key = await self.charge.akey()

        flow = Flow()

        async def interrupt():
            task = asyncio.create_task(flow.charge())
            await asyncio.wait_for(entered.wait(), 2)
            return task

        self.assertTrue(asyncio.run(interrupt()).cancelled())
        self.assertEqual(flow.state, "pending")
        self.assertFalse(flow.charge.can_proceed())
        self.assertTrue(flow.key)

    def test_getter_reloads_write_committed_before_setter_cancellation(self):
        async def interrupt(payment):
            task = asyncio.create_task(payment.charge())
            await asyncio.wait_for(payment.paused.wait(), 2)
            # asyncio.run() cancels the caller and setter when this returns.
            return task

        for phase in ("claim committed", "completion committed"):
            with self.subTest(phase=phase):
                store = Store()
                payment = Payment(store, phase)
                task = asyncio.run(interrupt(payment))
                self.assertTrue(task.cancelled())
                payment.pause = None
                self.assertNotIn("notify", payment.events)
                self.assertFalse(asyncio.run(fsm.acan_proceed(payment.charge)))
                key = store.writes[0][0].key
                if phase == "claim committed":
                    self.assertEqual(
                        store.record, fsm.StateData("pending", 1, key, "charge")
                    )
                    self.assertEqual(store.calls, [])
                    asyncio.run(payment.charge.aretry(key))
                else:
                    self.assertEqual(store.record, fsm.StateData("paid", 2))
                self.assertEqual(store.calls, [key])
                self.assertEqual(asyncio.run(Payment.state.aget(payment)), "paid")


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_wrapper_can_consume_a_generator(self):
        def collect(func):
            @wraps(func)
            async def wrapper(self):
                return list(func(self))

            return wrapper

        class Flow(SyncPayment):
            @SyncPayment.state.transition(source="pending", target="paid")
            @collect
            def finish(self):
                yield self.state

        flow = Flow(Store())
        self.assertEqual(await flow.finish(), ["paid"])
        self.assertEqual(flow.store.record, fsm.StateData("paid", 1))

    def test_generator_wrapping_a_plain_hook_is_rejected_at_registration(self):
        def notify(self, *args):
            pass

        @wraps(notify)
        def generator(self, *args):
            yield notify(self, *args)

        @wraps(notify)
        async def async_generator(self, *args):
            yield notify(self, *args)

        for hook in (generator, async_generator):
            with self.subTest(hook=hook):
                state = fsm.State(str, durable=True)
                with self.assertRaisesRegex(TypeError, "generator"):
                    state.on_success()(hook)

    async def test_async_getter_hint_names_the_state(self):
        class Webhook:
            status = fsm.State(str, durable=True)

            @status.getter()
            async def load(self):
                return fsm.StateData("ready")

        webhook = Webhook()
        with self.assertRaisesRegex(TypeError, r"await Webhook\.status\.aget\(obj\)"):
            _ = webhook.status
        self.assertEqual(await Webhook.status.aget(webhook), "ready")

    async def test_dynamic_targets_and_verified_recovery(self):
        events = []

        async def choose(p, result):
            events.append("resolve")
            return result

        def traced(func):
            @wraps(func)
            def wrapped(*args, **kwargs):
                events.append("body")
                return func(*args, **kwargs)

            return wrapped

        for target in (fsm.GET_STATE(choose, ["paid"]), fsm.RETURN_VALUE("paid")):
            with self.subTest(target=target):

                class Flow:
                    state = fsm.State(str, default="pending", durable=True)

                    @state.setter()
                    def save(self, previous, current, transition):
                        self.record = current

                    @state.transition(source="pending", target=target)
                    @traced
                    async def charge(self, result):
                        self.seen = self.state
                        await self.charge.akey()
                        if self.fail:
                            raise TimeoutError
                        return result

                flow = Flow()
                flow.fail = True
                events.clear()
                call = flow.charge("paid")
                self.assertFalse(events)
                with self.assertRaises(TimeoutError):
                    await call
                self.assertEqual(
                    flow.seen,
                    "paid" if isinstance(target, fsm.GET_STATE) else "pending",
                )
                key = flow.record.key
                events.clear()
                with self.assertRaises(fsm.RecoveryConflict):
                    await flow.charge.areconcile(key)
                with self.assertRaises(fsm.InvalidTargetState):
                    await flow.charge.areconcile(key, "failed")
                await flow.charge.areconcile(key, "paid")
                self.assertFalse(events)
                self.assertEqual(flow.record, fsm.StateData("paid", 2))
                flow = Flow()
                flow.fail = False
                self.assertEqual(await flow.charge("paid"), "paid")
                self.assertEqual(flow.state, "paid")

    async def test_local_nesting_and_child_task_isolation(self):
        class Flow:
            state = fsm.State(str, default="a", durable=True)

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(source="a", target="b")
            async def first(self, mode):
                if mode == "child":
                    await asyncio.create_task(self.first.akey())
                if mode == "claim":
                    await self.first.akey()
                await self.second()
                if mode == "nested":
                    await self.first.akey()

            @state.transition(source="b", target="c")
            async def second(self):
                pass

        flow = Flow()
        with self.assertRaisesRegex(RuntimeError, "Another task"):
            await flow.first("child")
        with self.assertRaises(fsm.TransitionNotAllowed):
            await flow.first("nested")
        self.assertFalse(hasattr(flow, "record"))
        await flow.first("local")
        self.assertEqual(flow.record, fsm.StateData("c", 1))
        flow = Flow()
        with self.assertRaises(fsm.TransitionNotAllowed):
            await flow.first("claim")
        self.assertEqual(flow.record.transition, "first")
        self.assertEqual(flow.record.version, 1)

    async def test_conditions_resolvers_and_recovery_cannot_claim(self):
        class Flow:
            state = fsm.State(str, default="new", durable=True)

            @state.setter()
            async def save(self, previous, current, transition):
                self.record = current

            async def check(self):
                await self.guarded.akey()
                return True

            async def pick(self):
                await self.choose.akey()
                return "done"

            @state.transition(source="new", target="done", conditions=[check])
            async def guarded(self):
                raise AssertionError("unexpected body")

            @state.transition(source="new", target=fsm.GET_STATE(pick))
            async def choose(self):
                raise AssertionError("unexpected body")

            @state.transition(source="new", target="done")
            async def run(self):
                await self.run.akey()
                raise TimeoutError

            @state.transition(source="new", target="failed")
            async def fail(self):
                await self.fail.akey()

        flow = Flow()
        for call in (flow.guarded, flow.choose):
            with self.assertRaisesRegex(fsm.TransitionNotAllowed, "cannot claim"):
                await call()
            self.assertFalse(hasattr(flow, "record"))
        with self.assertRaises(TimeoutError):
            await flow.run()
        claim = flow.record
        with self.assertRaisesRegex(fsm.TransitionNotAllowed, "cannot claim"):
            await flow.run.areconcile(claim.key, via=flow.fail)
        self.assertEqual(flow.record, claim)

    async def test_shutdown_before_setter_starts_closes_its_coroutine(self):
        setters = []
        existing = asyncio.all_tasks()

        def shutdown():
            for task in asyncio.all_tasks() - existing:
                task.cancel()

        class Flow:
            state = fsm.State(str, default="new", durable=True)

            @state.setter()
            def save(self, previous, current, transition):
                async def write():
                    raise AssertionError("setter started after cancellation")

                setters.append(write())
                asyncio.get_running_loop().call_soon(shutdown)
                return setters[-1]

            @state.transition(source="new", target="done")
            async def run(self):
                await self.run.akey()
                raise AssertionError("unexpected dispatch")

        flow = Flow()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(flow.run())
        self.assertEqual(inspect.getcoroutinestate(setters[0]), inspect.CORO_CLOSED)
        self.assertEqual(flow.state, "new")

    async def test_cancelled_write_publishes_without_getter(self):
        entered, resume = asyncio.Event(), asyncio.Event()

        class Flow:
            state = fsm.State(str, default="new", durable=True)

            @state.setter()
            async def save(self, previous, current, transition):
                entered.set()
                await resume.wait()
                self.record = current

            @state.transition(source="new", target="done")
            async def run(self):
                await self.run.akey()
                raise AssertionError("cancelled dispatch")

        flow = Flow()
        task = asyncio.create_task(flow.run())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        resume.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(flow.run.can_proceed())
        await flow.run.areconcile(flow.record.key)
        self.assertEqual(flow.state, "done")

    async def test_bad_result_and_failed_notification(self):
        class Flow:
            state = fsm.State(str, default="new", durable=True)

            @state.setter()
            async def save(self, previous, current, transition):
                self.record = current

            @state.on_success()
            async def notify(self, *args):
                raise LookupError("after commit")

            @state.transition(source="new", target="done")
            async def run(self, bad):
                if bad:
                    return (x for x in ())

        flow = Flow()
        with self.assertRaisesRegex(TypeError, "generator"):
            await flow.run(True)
        self.assertFalse(hasattr(flow, "record"))
        with self.assertRaisesRegex(LookupError, "after commit"):
            await flow.run(False)
        self.assertEqual(flow.record, fsm.StateData("done", 1))
        self.assertEqual(flow.state, "done")
