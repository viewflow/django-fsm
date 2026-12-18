"""Claim acquisition, conflicts and reuse across transition boundaries."""

import unittest
from uuid import UUID

import django_fsm as fsm

from .jobs import JobStatus, Stage
from .payment import payment_type


class Conflict(Exception):
    pass


def make_flow():
    class Job:
        state = fsm.State(JobStatus, default=JobStatus.IDLE, persistent=True)
        reject = None

        def __init__(self, record=None):
            self.record = record or fsm.StateData(JobStatus.IDLE)
            self.writes = []
            self.context = []
            self.effects = []

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def persist(self, previous, current, transition):
            if current.version == self.reject:
                raise Conflict
            self.context.append(previous)
            self.writes.append((self.state, current))
            self.record = current

        @state.transition(source=JobStatus.IDLE, target=JobStatus.RUNNING)
        def run(self, fail=False, nested=False, fail_inner=False):
            if nested:
                try:
                    self.inner(fail_inner)
                except ValueError:
                    pass
            else:
                self.effects.append(self.run.key)
            if fail:
                raise ValueError
            return self.record.key

        @state.transition(source=JobStatus.RUNNING, target=JobStatus.INSIDE)
        def inner(self, fail):
            if fail:
                raise ValueError

        @state.transition(source=JobStatus.RUNNING, target=JobStatus.IDLE)
        def reset(self):
            pass

        @state.transition(source=JobStatus.IDLE, target=JobStatus.OTHER)
        def other(self):
            raise AssertionError

        @state.transition(source=JobStatus.IDLE, conditions=[lambda obj: False])
        def blocked(self):
            raise AssertionError

    return Job


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(fsm, "StateData"), "missing django_fsm.StateData")
        self.assertFalse(hasattr(fsm.State, "persist"))
        self.flow = make_flow()

    def test_claim_complete(self):
        p = self.flow()
        self.assertTrue(p.run.can_proceed())
        key = p.run()
        UUID(key)
        self.assertEqual([r.version for _, r in p.writes], [1, 2])
        self.assertEqual([previous.version for previous in p.context], [0, 1])
        claim, end = [r for _, r in p.writes]
        self.assertEqual(
            (claim.value, claim.transition, claim.key), ("idle", "run", key)
        )
        self.assertEqual((p.writes[0][0], claim.value), ("running", "idle"))
        self.assertEqual((end.value, end.version, end.key), ("running", 2, None))
        self.assertEqual(p.state, "running")
        with self.assertRaises(fsm.NoTransition):
            p.run()
        self.assertEqual(len(p.writes), 2)

    def test_reload_resume_and_clear(self):
        first = self.flow()
        with self.assertRaises(ValueError):
            first.run(fail=True)
        self.assertEqual(first.state, "idle")
        retry = self.flow(first.record)
        self.assertFalse(retry.run.can_proceed())
        with self.assertRaises(fsm.TransitionNotAllowed):
            retry.other()
        self.assertFalse(retry.writes)
        self.assertEqual(retry.run.retry(first.record.key), first.record.key)
        self.assertEqual(first.effects, [first.record.key])
        self.assertEqual(retry.effects, [first.record.key])
        retry.reset()
        with self.assertRaises(fsm.RecoveryConflict):
            retry.run.retry(first.record.key)
        self.assertNotEqual(retry.run(), first.record.key)

    def test_conflict_at_each_boundary(self):
        for version in (1, 2):
            with self.subTest(version=version):
                p = self.flow()
                p.reject = version
                with self.assertRaises(Conflict):
                    p.run()
                self.assertEqual(p.state, "idle")
                self.assertEqual(p.record.version, version - 1)
                self.assertEqual(len(p.effects), int(version > 1))
                self.assertEqual(bool(p.record.key), version == 2)
                with self.assertRaises(RuntimeError):
                    _ = p.run.key

    def test_nested_local_transitions(self):
        for fail in (True, False):
            p = self.flow()
            p.run(nested=True, fail_inner=fail)
            self.assertEqual(p.state, "running" if fail else "inside")
            self.assertEqual(len(p.writes), 1)
            self.assertIsNone(p.record.key)

    def test_validation_and_access(self):
        p = self.flow()
        with self.assertRaises(fsm.TransitionConditionsUnmet):
            p.blocked()
        with self.assertRaises(RuntimeError):
            _ = p.run.key
        self.assertFalse(hasattr(p.run, "step"))
        self.assertFalse(p.writes)

    def test_stale_identity_on_new_cycle(self):
        p = self.flow()
        key = p.run()
        p.reset()
        with self.assertRaises(fsm.RecoveryConflict):
            p.run.retry(key)
        self.assertNotEqual(key, p.run())


class Job:
    state = fsm.State(Stage, default=Stage.IDLE, persistent=True)

    def __init__(self, record=None):
        self.record = record
        self.saved = []
        self.effects = []

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def persist(self, previous, current, transition):
        self.saved.append(current)
        self.record = current

    @state.transition(source=Stage.IDLE)
    def simple(self, fail=False):
        if fail:
            raise ValueError
        return len(self.saved)

    @state.transition(source=Stage.IDLE, target=Stage.RUNNING)
    def keyed(self):
        count = len(self.saved)
        key = self.keyed.key
        return count, key, self.record.key, len(self.saved)

    @state.transition(source=Stage.IDLE, target=Stage.RUNNING)
    def outer(self):
        self.inner()

    @state.transition(source=Stage.RUNNING, target=Stage.DONE)
    def inner(self):
        self.effects.append(self.inner.key)


class ObservedJob(Job):
    state = fsm.State(Stage, default=Stage.IDLE, persistent=True)

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def persist(self, previous, current, transition):
        self.saved.append((previous, current, transition))
        self.record = current

    @state.transition(source=Stage.IDLE, target=Stage.RUNNING)
    def work(self):
        return self.work.key


class LazyClaimTests(unittest.TestCase):
    def test_pure_success_and_failure(self):
        p = Job()
        with self.assertRaises(ValueError):
            p.simple(fail=True)
        self.assertEqual(p.saved, [])
        self.assertEqual(p.simple(), 0)
        self.assertEqual(p.saved, [fsm.StateData(0, version=1)])

    def test_first_access_only(self):
        p = Job()
        before, first, second, after = p.keyed()
        self.assertEqual((before, after, len(p.saved)), (0, 1, 2))
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_retry_claim_before_effect(self):
        p = Job()
        p.keyed()
        claim = p.saved[0]
        fresh = Job(claim)
        self.assertEqual(fresh.keyed.retry(claim.key), (0, claim.key, claim.key, 1))
        self.assertEqual([r.version for r in fresh.saved], [2, 3])

    def test_nested_key_is_rejected_before_effect(self):
        p = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            p.outer()
        self.assertEqual(p.effects, [])
        self.assertEqual(p.saved, [])

    def test_previous_current_and_transition(self):
        p = ObservedJob(fsm.StateData(0))
        key = p.work()
        claim = fsm.StateData(0, version=1, key=key, transition="work")
        done = fsm.StateData(1, version=2)
        self.assertEqual(
            p.saved, [(fsm.StateData(0), claim, "work"), (claim, done, "work")]
        )
        self.assertEqual(p.record, done)

    def test_key_cannot_be_read_from_a_different_method(self):
        class Flow(Job):
            @Job.state.transition(source=Stage.IDLE, target=Stage.RUNNING)
            def wrong(self):
                return self.keyed.key

        p = Flow()
        with self.assertRaises(RuntimeError):
            p.wrong()
        self.assertFalse(p.saved)


class ClaimValidationTests(unittest.TestCase):
    def test_invalid_claim_never_published(self):
        class Record(fsm.StateData):
            def validate(self):
                super().validate()
                if self.key:
                    raise ValueError("claim rejected")

        p = payment_type()()
        original = p.record = Record("pending")
        with self.assertRaisesRegex(ValueError, "claim rejected"):
            p.charge(self.fail)
        self.assertIs(p.record, original)

    def test_caught_claim_rejection_blocks_completion(self):
        class Record(fsm.StateData):
            def validate(self):
                super().validate()
                if self.key:
                    raise ValueError("claim rejected")

        class Payment:
            state = fsm.State(None, default="pending", persistent=True)

            def __init__(self):
                self.record = Record("pending")

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(source="pending", target="paid")
            def charge(self):
                try:
                    self.charge.key
                except ValueError:
                    pass  # A careless body carries on without its claim.

        p = Payment()
        original = p.record
        with self.assertRaisesRegex(RuntimeError, "failed write"):
            p.charge()
        self.assertIs(p.record, original)


class Interrupt(BaseException):
    """Like KeyboardInterrupt, it escapes a plain ``except Exception``."""


class InterruptionTests(unittest.TestCase):
    """Failures outside the happy path leave the instance usable and safe."""

    def flow(self):
        class Flow:
            state = fsm.State(None, default="pending", persistent=True)

            def __init__(self):
                self.record = fsm.StateData("pending")
                self.getter_error = None
                self.setter_error = None
                self.hooks = []

            @state.getter()
            def read(self):
                if self.getter_error:
                    error, self.getter_error = self.getter_error, None
                    raise error
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                if self.setter_error:
                    error, self.setter_error = self.setter_error, None
                    raise error
                self.record = current

            @state.on_success()
            def notify(self, method, source, target, /, **kwargs):
                self.hooks.append((source, target))

            @state.transition(source="pending", target="paid")
            def charge(self, provider):
                try:
                    key = self.charge.key
                except:  # noqa: E722 - a careless body catches everything
                    key = "none"
                provider(key)

            @state.transition(source="pending", target="failed")
            def fail(self):
                try:
                    self.close()
                except:  # noqa: E722
                    pass

            @state.transition(source="failed", target="closed")
            def close(self):
                raise Interrupt

        return Flow()

    def test_getter_failure_releases_the_instance(self):
        flow = self.flow()
        flow.getter_error = ConnectionError("database went away")
        with self.assertRaises(ConnectionError):
            flow.charge(lambda key: None)
        self.assertEqual(flow.state, "pending")
        calls = []
        flow.charge(calls.append)
        self.assertEqual(flow.state, "paid")
        self.assertEqual(len(calls), 1)

    def test_interrupted_claim_write_blocks_completion(self):
        flow = self.flow()
        flow.setter_error = Interrupt()
        calls = []
        with self.assertRaisesRegex(RuntimeError, "failed write"):
            flow.charge(calls.append)
        self.assertEqual(flow.record, fsm.StateData("pending"))
        self.assertEqual(flow.hooks, [])

    def test_interrupted_nested_transition_is_rolled_back(self):
        flow = self.flow()
        flow.fail()
        self.assertEqual(flow.record, fsm.StateData("failed", 1))
        self.assertEqual(flow.hooks, [("pending", "failed")])


def preparing_job(inner_target=None, inner_conditions=(), outer_conditions=()):
    class Job:
        state = fsm.State(JobStatus, default=JobStatus.IDLE, persistent=True)

        def __init__(self):
            self.record = fsm.StateData(JobStatus.IDLE)
            self.events = []

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def save(self, previous, current, transition):
            self.record = current

        @state.on_success()
        def succeeded(self, method, source, target, **kwargs):
            self.events.append((method._func.__name__, source, target))

        @state.transition(
            source=JobStatus.IDLE,
            target=JobStatus.RUNNING,
            conditions=list(outer_conditions),
        )
        def outer(self):
            self.inner()

        @state.transition(
            source=JobStatus.RUNNING,
            target=inner_target or JobStatus.DONE,
            conditions=list(inner_conditions),
        )
        def inner(self):
            pass

        @state.transition(source=JobStatus.RUNNING, target=JobStatus.ABORTED)
        def abort_run(self):
            pass

    return Job


class PreparationTests(unittest.TestCase):
    """Conditions and target resolvers of nested transitions run at depth 1.

    They must not run another transition (the nested lookup already chose
    its source) or claim the outer effect, the same as for outer ones.
    """

    def assert_untouched(self, job):
        self.assertEqual(job.record, fsm.StateData(JobStatus.IDLE))
        self.assertEqual(job.events, [])

    def test_nested_condition_cannot_run_a_transition(self):
        Job = preparing_job(inner_conditions=[lambda job: job.abort_run() or True])
        job = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            job.outer()
        self.assert_untouched(job)

    def test_nested_target_resolver_cannot_run_a_transition(self):
        def resolve(job):
            job.abort_run()
            return JobStatus.DONE

        Job = preparing_job(inner_target=fsm.State.GET_STATE(resolve, [JobStatus.DONE]))
        job = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            job.outer()
        self.assert_untouched(job)

    def test_nested_condition_cannot_claim_the_outer_effect(self):
        Job = preparing_job(inner_conditions=[lambda job: bool(job.outer.key)])
        job = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            job.outer()
        self.assert_untouched(job)

    def test_outer_condition_cannot_run_or_claim(self):
        for condition in (lambda job: job.abort_run(), lambda job: job.outer.key):
            with self.subTest(condition=condition):
                job = preparing_job(outer_conditions=[condition])()
                with self.assertRaises(fsm.TransitionNotAllowed):
                    job.outer()
                self.assert_untouched(job)

    def test_nested_transitions_still_run_from_the_body(self):
        job = preparing_job()()
        job.outer()
        self.assertEqual(job.state, "done")
        self.assertEqual(
            job.events,
            [("inner", "running", "done"), ("outer", "idle", "running")],
        )
