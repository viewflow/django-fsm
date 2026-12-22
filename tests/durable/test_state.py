"""Durable state declaration, setters and ordinary State compatibility."""

import asyncio
from dataclasses import dataclass
import unittest

import django_fsm as fsm

from .jobs import JobStatus, Stage
from .payment import Status as PaymentStatus


class Conflict(Exception):
    pass


class DurableStateTests(unittest.TestCase):
    def test_bound_transition_execution_flags(self):
        class Flow:
            local = fsm.State(JobStatus, default=JobStatus.IDLE)
            durable = fsm.State(JobStatus, default=JobStatus.IDLE, durable=True)

            @durable.getter()
            def load(self):
                raise AssertionError("Inspecting a transition must not load state")

            @local.transition(source=JobStatus.IDLE)
            def run(self):
                pass

            @local.transition(source=JobStatus.IDLE)
            async def fetch(self):
                pass

            @durable.transition(source=JobStatus.IDLE)
            def charge(self):
                pass

        flow = Flow()
        self.assertFalse(flow.run.is_async)
        self.assertFalse(flow.run.is_durable)
        self.assertTrue(flow.fetch.is_async)
        self.assertFalse(flow.fetch.is_durable)
        self.assertFalse(flow.charge.is_async)
        self.assertTrue(flow.charge.is_durable)

    def test_direct_set_cannot_bypass_persistence(self):
        """Direct assignment cannot bypass the conditional write."""

        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, durable=True
            )

            def __init__(self):
                self.record = fsm.StateData(PaymentStatus.PENDING)
                self.saved = []

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.saved.append(current)
                self.record = current

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self, provider):
                provider(self.charge.key)

        def lost(key):
            raise TimeoutError

        fresh = Payment()
        Payment.state.set(fresh, "pending")  # admin writes the current value back
        self.assertEqual(fresh.record, fsm.StateData(PaymentStatus.PENDING))
        with self.assertRaises(fsm.TransitionNotAllowed):
            Payment.state.set(fresh, "paid")
        self.assertEqual(fresh.record, fsm.StateData(PaymentStatus.PENDING))

        p = Payment()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        claimed, key = p.record, p.record.key
        for value in ("paid", "pending"):
            with self.subTest(value=value):
                with self.assertRaises(fsm.RecoveryRequired):
                    Payment.state.set(p, value)
                self.assertEqual(p.record, claimed)
        p.charge.reconcile(key)
        self.assertEqual(p.state, "paid")
        self.assertIsNone(p.record.key)
        self.assertEqual(len(p.saved), 2)

    def test_async_durable_override_is_lazy(self):
        class Job:
            state = fsm.State(JobStatus, default=JobStatus.IDLE, durable=True)

            @state.setter()
            async def save(self, previous, current, transition):
                self.record = current

            @state.transition(source=JobStatus.IDLE, target=JobStatus.DONE)
            async def run(self):
                return await self.run.akey()

        class Child(Job):
            @Job.state.super()
            async def run(self):
                return await super().run.original()

        job = Child()
        call = job.run()
        self.assertTrue(job.run.is_async)
        self.assertTrue(job.run.is_durable)
        self.assertFalse(hasattr(job, "record"))
        self.assertTrue(asyncio.run(call))
        self.assertEqual(job.record, fsm.StateData(JobStatus.DONE, 2))
        self.assertEqual(job.state, JobStatus.DONE)

    def test_missing_setter_rejected_before_body(self):
        class Missing:
            state = fsm.State(JobStatus, default=JobStatus.IDLE, durable=True)

            @state.transition(source=JobStatus.IDLE, target=JobStatus.DONE)
            def run(self):
                raise AssertionError("body ran without a setter")

        with self.assertRaisesRegex(TypeError, "setter"):
            Missing().run()

    def test_async_transition_on_plain_state_still_works(self):
        class Job:
            state = fsm.State(JobStatus, default=JobStatus.IDLE)

            @state.transition(source=JobStatus.IDLE, target=JobStatus.DONE)
            async def finish(self):
                pass

        job = Job()
        self.assertTrue(job.finish.can_proceed())
        asyncio.run(job.finish())
        self.assertEqual(job.state, "done")

    def test_durable_setter_publishes_only_after_success(self):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, durable=True
            )
            record = fsm.StateData(PaymentStatus.PENDING)
            reject = 1

            @state.getter()
            def load(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                writes.append((self.record, previous, current, transition))
                if current.version == self.reject:
                    raise Conflict
                self.record = current

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self):
                sent.append(self.charge.key)

        writes, sent = [], []
        p = Payment()
        Payment.state.set(p, "pending")
        self.assertEqual(writes, [])
        with self.assertRaises(Conflict):
            p.charge()
        self.assertEqual(sent, [])
        self.assertEqual(p.record, fsm.StateData(PaymentStatus.PENDING))
        p.reject = 2
        with self.assertRaises(Conflict):
            p.charge()
        self.assertEqual(sent, [p.record.key])
        self.assertEqual(p.record.version, 1)
        p.reject = None
        p.charge.retry(sent[0])
        self.assertEqual(sent, [sent[0], sent[0]])
        self.assertEqual(p.record, fsm.StateData(PaymentStatus.PAID, version=3))
        self.assertEqual(p.state, "paid")
        self.assertFalse(hasattr(p, Payment.state.propname))
        for loaded, previous, current, transition in writes:
            self.assertEqual(loaded, previous)
            self.assertEqual(current.version, previous.version + 1)
            self.assertEqual(transition, "charge")

    def test_in_memory_and_subclass(self):
        class Record(fsm.StateData):
            pass

        class Job:
            state = fsm.State(Stage, default=Stage.IDLE, durable=True)

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.getter()
            def get(self):
                return getattr(self, "record", Record(0))

            @state.transition(source=Stage.IDLE, target=Stage.RUNNING)
            def start(self):
                return self.start.key

        a, b = Job(), Job()
        key = a.start()
        self.assertEqual(b.state, 0)
        self.assertNotEqual(key, b.start())
        self.assertEqual(a.state, 1)


class ScalarStateTests(unittest.TestCase):
    def test_scalar_compatibility(self):
        @dataclass(frozen=True)
        class Value:
            name: str

        class Job:
            state = fsm.State(Value, default=Value("ready"))

            @state.getter()
            def read(self):
                return getattr(self, "slot", None)

            @state.setter()
            def write(self, value):
                self.slot = value

            @state.transition(source=Value("ready"), target=Value("done"))
            def finish(self):
                pass

        job = Job()
        job.finish()
        self.assertEqual(job.slot, Value("done"))

    def test_no_durable_members_on_scalar(self):
        class Plain:
            state = fsm.State(Stage, default=Stage.IDLE)

            @state.transition(source=Stage.IDLE)
            def run(self):
                pass

        for member in ("step", "retry", "reconcile", "defer", "payload", "key"):
            self.assertFalse(hasattr(Plain().run, member))


class InterruptedMetadataTests(unittest.TestCase):
    """An active operation blocks the transition, not its metadata."""

    def payment(self):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, durable=True
            )

            def __init__(self):
                self.record = fsm.StateData(PaymentStatus.PENDING)

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(
                source=PaymentStatus.PENDING,
                target=PaymentStatus.PAID,
                label="Charge customer card",
                permission=lambda instance, user: user == "operator",
            )
            def charge_card(self, provider):
                provider(self.charge_card.key)

        def lost(key):
            raise TimeoutError

        payment = Payment()
        with self.assertRaises(TimeoutError):
            payment.charge_card(lost)
        self.assertIsNotNone(payment.record.key)
        return payment

    def test_label_survives_an_interrupted_operation(self):
        self.assertEqual(self.payment().charge_card.label, "Charge customer card")

    def test_permission_is_checked_during_an_interrupted_operation(self):
        payment = self.payment()
        self.assertTrue(payment.charge_card.has_perm("operator"))
        self.assertFalse(payment.charge_card.has_perm("guest"))
        self.assertFalse(payment.charge_card.can_proceed())
        self.assertFalse(fsm.has_transition_perm(payment.charge_card, "operator"))


class DirectSetInsideTransitionTests(unittest.TestCase):
    """Only the declared target reaches the record, even inside a transition."""

    def payment(self, body=None, on_save=None):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, durable=True
            )

            def __init__(self):
                self.record = fsm.StateData(PaymentStatus.PENDING)

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                if on_save:
                    on_save(self)
                self.record = current

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self):
                if body:
                    body(self)

            @state.transition(source=PaymentStatus.PENDING)
            def note(self):
                if body:
                    body(self)

        return Payment

    def test_body_cannot_set_an_undeclared_state(self):
        def body(payment):
            type(payment).state.set(payment, "refunded")

        Payment = self.payment(body)
        for name in ("charge", "note"):
            with self.subTest(transition=name):
                payment = Payment()
                with self.assertRaises(fsm.TransitionNotAllowed):
                    getattr(payment, name)()
                self.assertEqual(payment.record, fsm.StateData(PaymentStatus.PENDING))

    def test_setter_cannot_set_an_undeclared_state(self):
        def on_save(payment):
            type(payment).state.set(payment, "refunded")

        payment = self.payment(on_save=on_save)()
        with self.assertRaises(fsm.TransitionNotAllowed):
            payment.charge()
        self.assertEqual(payment.record, fsm.StateData(PaymentStatus.PENDING))

    def test_body_may_write_the_current_value_back(self):
        def body(payment):
            state = type(payment).state
            state.set(payment, state.get(payment))

        payment = self.payment(body)()
        payment.charge()
        self.assertEqual(payment.record, fsm.StateData(PaymentStatus.PAID, 1))


class SetterSignatureTests(unittest.TestCase):
    def test_scalar_state_keeps_scalar_setter(self):
        state = fsm.State(PaymentStatus, default=PaymentStatus.PENDING)

        def save(self, value):
            pass

        self.assertIs(state.setter()(save), save)


class DurableDeclarationTests(unittest.TestCase):
    """Durable callbacks must finish before the operation can proceed."""

    def state(self, durable=True):
        return fsm.State(PaymentStatus, default=PaymentStatus.PENDING, durable=durable)

    def test_generator_transitions_are_rejected(self):
        def charge(self):
            yield

        async def acharge(self):
            yield

        for func in (charge, acharge):
            with self.subTest(func=func):
                with self.assertRaisesRegex(TypeError, "generator"):
                    self.state().transition(source="pending", target="paid")(func)
                with self.assertRaisesRegex(TypeError, "generator"):
                    self.state().super()(func)

    def test_sync_transition_rejects_async_storage_and_hooks_before_body(self):
        async def hook(self, *args, **kwargs):
            pass

        for name in ("getter", "setter", "on_success"):
            with self.subTest(hook=name):
                class Job:
                    state = self.state()

                    @state.setter()
                    def save(self, previous, current, transition):
                        raise AssertionError("unexpected write")

                    @state.transition(source="pending", target="paid")
                    def run(self):
                        raise AssertionError("unexpected body")

                getattr(Job.state, name)()(hook)
                with self.assertRaisesRegex(TypeError, "async transition"):
                    Job().run()

    def test_generator_hooks_are_rejected(self):
        def hook(self, *args, **kwargs):
            yield

        for name in ("getter", "setter", "on_success"):
            with self.subTest(hook=name):
                with self.assertRaisesRegex(TypeError, "generator"):
                    getattr(self.state(), name)()(hook)
        with self.assertRaisesRegex(TypeError, "generator"):
            self.state().transition(source="pending", target="paid", conditions=[hook])
        with self.assertRaisesRegex(TypeError, "generator"):
            self.state().transition(
                source="pending", target=fsm.State.GET_STATE(hook, states=["paid"])
            )

    def test_generator_condition_resolved_later_is_refused(self):
        for durable in (False, True):
            with self.subTest(durable=durable):
                record = {"value": fsm.StateData(PaymentStatus.PENDING)}

                class Flow:
                    state = self.state(durable=durable)

                    def allowed(self):
                        yield False

                    @state.transition(
                        source="pending", target="paid", conditions=[fsm.this.allowed]
                    )
                    def charge(self):
                        pass

                if durable:
                    Flow.state.getter()(lambda flow: record["value"])
                    Flow.state.setter()(
                        lambda flow, previous, current, transition: record.update(
                            value=current
                        )
                    )
                flow = Flow()
                with self.assertRaisesRegex(TypeError, "generator"):
                    flow.charge.can_proceed()
                with self.assertRaisesRegex(TypeError, "generator"):
                    flow.charge()
                self.assertEqual(flow.state, "pending")

    def test_conditions_iterator_is_enforced(self):
        def charge(self):
            pass

        for durable in (False, True):
            with self.subTest(durable=durable):

                class Flow:
                    state = self.state(durable=durable)
                    go = state.transition(
                        source="pending",
                        target="paid",
                        conditions=iter([lambda flow: False]),
                    )(charge)

                flow = Flow()
                self.assertFalse(flow.go.can_proceed())
                self.assertFalse(flow.go.can_proceed())

    def test_sync_calls_reject_async_conditions_and_resolvers(self):
        async def check(self):
            return True

        async def pick(self):
            return PaymentStatus.PAID

        class Payment:
            state = self.state()

            @state.setter()
            def save(self, previous, current, transition):
                raise AssertionError("unexpected write")

            @state.transition(source="pending", target="paid", conditions=[check])
            def charge(self):
                raise AssertionError("unexpected body")

            @state.transition(source="pending", target=fsm.State.GET_STATE(pick))
            def choose(self):
                raise AssertionError("unexpected body")

        p = Payment()
        with self.assertRaisesRegex(TypeError, "synchronous condition"):
            p.charge()
        with self.assertRaisesRegex(TypeError, "synchronous resolver"):
            p.choose()

    def test_async_permission_is_still_allowed(self):
        async def allowed(instance, user):
            return True

        def charge(self):
            pass

        self.state().transition(source="pending", target="paid", permission=allowed)(
            charge
        )

    def test_ordinary_state_keeps_async_hooks(self):
        async def hook(self, *args, **kwargs):
            pass

        async def check(self):
            return True

        def charge(self):
            yield

        state = self.state(durable=False)
        state.on_success()(hook)
        state.getter()(hook)
        state.transition(source="pending", target="paid", conditions=[check])(charge)


class AuditFindingsTests(unittest.TestCase):
    def durable(self, states=None, default="pending"):
        record = {"value": fsm.StateData(default)}
        state = fsm.State(states, default=default, durable=True)
        state.getter()(lambda obj: record["value"])
        state.setter()(lambda obj, previous, current, transition: record.update(value=current))
        return state, record

    def test_wrapped_generator_functions_are_rejected(self):
        import functools

        def traced(func):
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                return func(*args, **kwargs)

            return wrapper

        @traced
        def charge(self):
            yield

        state = fsm.State(PaymentStatus, default=PaymentStatus.PENDING, durable=True)
        with self.assertRaisesRegex(TypeError, "generator"):
            state.transition(source="pending", target="paid")(charge)
        with self.assertRaisesRegex(TypeError, "generator"):
            state.setter()(charge)

    def test_generator_result_is_refused_before_completion(self):
        state, record = self.durable()

        class Payment:
            pass

        Payment.state = state
        Payment.charge = state.transition(source="pending", target="paid")(
            lambda self: (step for step in ())
        )
        with self.assertRaisesRegex(TypeError, "generator"):
            Payment().charge()
        self.assertEqual(record["value"], fsm.StateData("pending"))

    def test_generator_returning_setter_never_reaches_the_provider(self):
        class Save:
            def __call__(self, obj, previous, current, transition):
                yield

        state = fsm.State(None, default="pending", durable=True)
        state.setter()(Save())
        sent = []

        class Payment:
            pass

        Payment.state = state

        def charge(self):
            sent.append(self.charge.key)

        Payment.charge = state.transition(source="pending", target="paid")(charge)
        with self.assertRaisesRegex(TypeError, "generator"):
            Payment().charge()
        self.assertEqual(sent, [])

    def test_ordinary_generator_transition_still_iterates(self):
        """Viewflow's Activation.create_next() is a guarded generator."""

        class Activation:
            state = fsm.State(None, default="done")

            @state.transition(source="done")
            def create_next(self):
                yield 1
                yield 2

        self.assertEqual(list(Activation().create_next()), [1, 2])

    def test_stacking_transitions_of_different_states_is_rejected(self):
        plain = fsm.State(None, default="a")
        durable, _ = self.durable(default="a")

        def go(self):
            pass

        with self.assertRaisesRegex(ValueError, "same State"):
            durable.transition(source="a", target="b")(
                plain.transition(source="a", target="b")(go)
            )

    def test_reconciled_text_target_becomes_the_enum_member(self):
        state, record = self.durable(PaymentStatus, PaymentStatus.PENDING)

        class Payment:
            pass

        Payment.state = state

        def charge(self):
            self.charge.key
            raise TimeoutError

        Payment.charge = state.transition(
            source=PaymentStatus.PENDING,
            target=fsm.State.RETURN_VALUE(PaymentStatus.PAID, PaymentStatus.FAILED),
        )(charge)
        payment = Payment()
        with self.assertRaises(TimeoutError):
            payment.charge()
        payment.charge.reconcile(record["value"].key, "paid")
        self.assertIs(payment.state, PaymentStatus.PAID)
        self.assertIs(record["value"].value, PaymentStatus.PAID)

    def test_returned_text_target_becomes_the_enum_member(self):
        class Flow:
            state = fsm.State(PaymentStatus, default=PaymentStatus.PENDING)

            @state.transition(
                source=PaymentStatus.PENDING,
                target=fsm.State.RETURN_VALUE(PaymentStatus.PAID, PaymentStatus.FAILED),
            )
            def charge(self):
                return "paid"

        flow = Flow()
        flow.charge()
        self.assertIs(flow.state, PaymentStatus.PAID)

    def test_key_and_nested_transitions_do_not_mix(self):
        """reconcile cannot replay nested state changes, so neither order works."""
        for order in ("key first", "nested first"):
            with self.subTest(order=order):
                state, record = self.durable()
                sent = []

                class Payment:
                    pass

                Payment.state = state

                def charge(self):
                    if order == "key first":
                        sent.append(self.charge.key)
                        self.audit()
                    else:
                        self.prepare()
                        sent.append(self.charge.key)

                Payment.charge = state.transition(source="pending", target="paid")(charge)
                Payment.audit = state.transition(source="paid", target="audited")(
                    lambda self: None
                )
                # The outer target is applied before its body runs.
                Payment.prepare = state.transition(source="paid", target="ready")(
                    lambda self: None
                )
                with self.assertRaisesRegex(fsm.TransitionNotAllowed, "nested"):
                    Payment().charge()
                self.assertEqual(record["value"].value, "pending")
                self.assertEqual(len(sent), 1 if order == "key first" else 0)

    def test_pure_transition_may_still_nest(self):
        state, record = self.durable()

        class Flow:
            pass

        Flow.state = state
        Flow.outer = state.transition(source="pending", target="paid")(
            lambda self: self.inner()
        )
        Flow.inner = state.transition(source="paid", target="audited")(
            lambda self: None
        )
        Flow().outer()
        self.assertEqual(record["value"], fsm.StateData("audited", 1))

    def test_via_does_not_require_the_original_source(self):
        state, record = self.durable(default="new")

        class Payment:
            pass

        Payment.state = state

        def charge(self):
            pass

        def fail(self):
            pass

        Payment.charge = state.transition(source="pending", target="paid")(charge)
        Payment.fail = state.transition(source=["new", "pending"], target="failed")(
            fail
        )
        # A claim taken from "new" before charge stopped accepting it.
        record["value"] = fsm.StateData("new", 3, "k1", "charge")
        payment = Payment()
        payment.charge.reconcile("k1", via=payment.fail)
        self.assertEqual(record["value"], fsm.StateData("failed", 4))

    def test_every_success_hook_runs_after_a_failing_one(self):
        state, record = self.durable()
        calls = []

        class Flow:
            pass

        Flow.state = state
        Flow.outer = state.transition(source="pending", target="paid")(
            lambda self: self.inner()
        )
        Flow.inner = state.transition(source="paid", target="audited")(
            lambda self: None
        )

        def hook(flow, method, source, target, /, **kwargs):
            calls.append(method._func.__name__)
            if method._func.__name__ == "<lambda>" and len(calls) == 1:
                raise LookupError("first hook")

        state.on_success()(hook)
        with self.assertRaises(LookupError):
            Flow().outer()
        self.assertEqual(len(calls), 2)
        self.assertEqual(record["value"].value, "audited")
