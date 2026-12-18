"""Persistent state declaration, setters and ordinary State compatibility."""

import asyncio
from dataclasses import dataclass
import unittest

import django_fsm as fsm

from .jobs import JobStatus, Stage
from .payment import Status as PaymentStatus


class Conflict(Exception):
    pass


class PersistentStateTests(unittest.TestCase):
    def test_bound_transition_execution_flags(self):
        class Flow:
            local = fsm.State(JobStatus, default=JobStatus.IDLE)
            durable = fsm.State(JobStatus, default=JobStatus.IDLE, persistent=True)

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
        self.assertFalse(flow.run.is_persistent)
        self.assertTrue(flow.fetch.is_async)
        self.assertFalse(flow.fetch.is_persistent)
        self.assertFalse(flow.charge.is_async)
        self.assertTrue(flow.charge.is_persistent)

    def test_direct_set_cannot_bypass_persistence(self):
        """Direct assignment cannot bypass the conditional write."""

        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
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

    def test_async_transition_rejected_at_declaration(self):
        state = fsm.State(JobStatus, default=JobStatus.IDLE, persistent=True)

        async def charge(self):
            pass

        with self.assertRaises(TypeError):
            state.transition(source=JobStatus.IDLE, target=JobStatus.DONE)(charge)
        with self.assertRaises(TypeError):
            state.super()(charge)
        with self.assertRaises(TypeError):
            state.setter()(charge)

    def test_missing_setter_rejected_before_body(self):
        class Missing:
            state = fsm.State(JobStatus, default=JobStatus.IDLE, persistent=True)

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

    def test_persistent_setter_publishes_only_after_success(self):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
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
            state = fsm.State(Stage, default=Stage.IDLE, persistent=True)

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

    def test_no_persistent_members_on_scalar(self):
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
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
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
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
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


class SynchronousDeclarationTests(unittest.TestCase):
    """A persistent State rejects any hook that would return before running."""

    def state(self, persistent=True):
        return fsm.State(PaymentStatus, default=PaymentStatus.PENDING, persistent=persistent)

    def test_generator_transitions_are_rejected(self):
        def charge(self):
            yield

        async def acharge(self):
            yield

        for func in (charge, acharge):
            with self.subTest(func=func):
                with self.assertRaisesRegex(TypeError, "synchronous transition"):
                    self.state().transition(source="pending", target="paid")(func)
                with self.assertRaisesRegex(TypeError, "synchronous transition"):
                    self.state().super()(func)

    def test_async_hooks_are_rejected(self):
        async def hook(self, *args, **kwargs):
            pass

        for name in ("getter", "setter", "on_success"):
            with self.subTest(hook=name):
                with self.assertRaisesRegex(TypeError, "StateData requires a synchronous"):
                    getattr(self.state(), name)()(hook)

    def test_generator_hooks_are_rejected(self):
        def hook(self, *args, **kwargs):
            yield

        for name in ("getter", "setter", "on_success"):
            with self.subTest(hook=name):
                with self.assertRaisesRegex(TypeError, "StateData requires a synchronous"):
                    getattr(self.state(), name)()(hook)
        with self.assertRaisesRegex(TypeError, "synchronous condition"):
            self.state().transition(source="pending", target="paid", conditions=[hook])
        with self.assertRaisesRegex(TypeError, "synchronous target resolver"):
            self.state().transition(
                source="pending", target=fsm.State.GET_STATE(hook, states=["paid"])
            )

    def test_generator_condition_resolved_later_is_refused(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                record = {"value": fsm.StateData(PaymentStatus.PENDING)}

                class Flow:
                    state = self.state(persistent=persistent)

                    def allowed(self):
                        yield False

                    @state.transition(
                        source="pending", target="paid", conditions=[fsm.this.allowed]
                    )
                    def charge(self):
                        pass

                if persistent:
                    Flow.state.getter()(lambda flow: record["value"])
                    Flow.state.setter()(
                        lambda flow, previous, current, transition: record.update(
                            value=current
                        )
                    )
                flow = Flow()
                with self.assertRaisesRegex(TypeError, "truth value"):
                    flow.charge.can_proceed()
                with self.assertRaisesRegex(TypeError, "truth value"):
                    flow.charge()
                self.assertEqual(flow.state, "pending")

    def test_conditions_iterator_is_enforced(self):
        def charge(self):
            pass

        for persistent in (False, True):
            with self.subTest(persistent=persistent):

                class Flow:
                    state = self.state(persistent=persistent)
                    go = state.transition(
                        source="pending",
                        target="paid",
                        conditions=iter([lambda flow: False]),
                    )(charge)

                flow = Flow()
                self.assertFalse(flow.go.can_proceed())
                self.assertFalse(flow.go.can_proceed())

    def test_async_conditions_and_resolvers_are_rejected(self):
        async def check(self):
            return True

        async def pick(self):
            return PaymentStatus.PAID

        state = self.state()
        with self.assertRaisesRegex(TypeError, "synchronous condition"):
            state.transition(source="pending", target="paid", conditions=[check])
        with self.assertRaisesRegex(TypeError, "synchronous target resolver"):
            state.transition(
                source="pending", target=fsm.State.GET_STATE(pick, states=["paid"])
            )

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

        state = self.state(persistent=False)
        state.on_success()(hook)
        state.getter()(hook)
        state.transition(source="pending", target="paid", conditions=[check])(charge)
