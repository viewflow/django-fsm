"""Schedule two real, synchronous FSM calls at storage and provider boundaries."""

import os
import unittest
from dataclasses import replace
from importlib.util import find_spec
from queue import Queue
from threading import Lock, Thread

from django_fsm import State, StateData


class Crash(BaseException):
    """Discard this worker without cancelling its outstanding request."""


class Conflict(Exception):
    pass


class Declined(Exception):
    pass


class Store:
    def __init__(self):
        self.row = StateData("pending")
        self.lock = Lock()
        self.writes = []
        self.closed_by = {}
        self.calls = []
        self.pending = {}
        self.results = {}
        self.effects = []

    def commit(self, previous, current, transition):
        with self.lock:
            row = self.row
            if (row.version, row.value, row.key) != (
                previous.version,
                previous.value,
                previous.key,
            ):
                raise Conflict
            self.row = current
            self.writes.append(current)
            if previous.key and current.key is None:
                self.closed_by[previous.key] = transition

    def send(self, claim, key):
        assert key and key == claim.key
        assert claim in self.writes and claim not in self.calls
        self.calls.append(claim)
        self.pending[claim.version] = claim

    def deliver(self, version, outcome):
        # The receiver deduplicates by key even across concurrent deliveries.
        claim = self.pending.pop(version)
        if claim.key not in self.results:
            self.results[claim.key] = outcome
            if outcome != "failed":
                self.effects.append(claim.key)


class Worker:
    """Every invocation has its own snapshot, thread and pair of queues."""

    state = State(str, default="pending", durable=True)

    def __init__(self, store, name, action):
        self.store = store
        self.record = store.row
        self.name = name
        self.action = action
        self.commands = Queue()
        self.events = Queue()
        self.thread = Thread(target=self.run, daemon=True)

    def pause(self, phase):
        self.events.put(phase)
        if self.commands.get(timeout=10) == "crash":
            raise Crash

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def save(self, previous, current, transition):
        self.pause("claim" if current.key else "finish")
        self.store.commit(previous, current, transition)
        self.record = current

    def provider(self, key):
        self.pause("ready")
        self.store.send(self.record, key)
        self.pause("waiting")
        return self.store.results[key]

    @state.transition(source="pending", target="paid")
    def charge(self):
        if self.provider(self.charge.key) == "failed":
            raise Declined

    @state.transition(source="pending", target="failed")
    def fail(self):
        pass

    @state.transition(
        source="pending", target=State.RETURN_VALUE("paid", "failed", "pending")
    )
    def decide(self):
        return self.provider(self.decide.key)

    @state.transition(source="pending", target="pending")
    def remind(self):
        self.provider(self.remind.key)

    def run(self):
        try:
            method = getattr(self, self.name)
            key = self.record.key
            if self.action == "start":
                method()
            elif self.action == "retry":
                method.retry(key)
            else:
                outcome = self.store.results[key]
                if self.name == "decide":
                    method.reconcile(key, outcome)
                elif outcome == "failed":
                    method.reconcile(key, via=self.fail)
                else:
                    method.reconcile(key)
        except (Crash, Conflict, Declined) as exc:
            self.events.put(type(exc))
        except BaseException as exc:  # noqa: BLE001 - propagate to the test thread
            self.events.put(exc)
        else:
            self.events.put("done")

    def step(self, expected, command="resume"):
        if self.thread.ident is None:
            self.thread.start()
        else:
            self.commands.put(command)
        event = self.events.get(timeout=10)
        if isinstance(event, BaseException):
            raise event
        assert event == expected, (event, expected)
        self.phase = event

    def stop(self):
        self.commands.put("crash")
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


class Race:
    """Only the selected worker runs between two checkpoints."""

    def __init__(self, method="charge", outcome="paid"):
        self.method = method
        self.outcome = outcome
        self.store = Store()
        self.workers = [None, None]
        self.keys = []
        self.renewed = set()
        self.crashes = 0

    def close(self):
        for worker in self.workers:
            if worker:
                worker.stop()

    def choices(self):
        row = self.store.row
        for i, worker in enumerate(self.workers):
            if worker is None:
                if row.key:
                    if row.key not in self.renewed:
                        yield ("retry", i)
                    if row.key in self.store.results:
                        yield ("reconcile", i)
                elif row.value == "pending" and len(self.keys) < 2:
                    yield ("start", i)
            else:
                if (
                    worker.phase != "waiting"
                    or worker.record.version not in self.store.pending
                ):
                    yield (worker.phase, i)
                if self.crashes < 2:
                    yield ("crash", i)
        for version in self.store.pending:
            yield ("deliver", version)

    def step(self, action, i):
        store = self.store
        original = row = store.row
        before = len(store.writes)
        calls = len(store.calls)
        if action == "deliver":
            store.deliver(i, self.outcome)
        elif action in ("start", "retry", "reconcile"):
            worker = Worker(store, self.method, action)
            self.workers[i] = worker
            worker.step("finish" if action == "reconcile" else "claim")
        else:
            worker = self.workers[i]
            declined = self.method == "charge" and self.outcome == "failed"
            if action == "crash":
                self.crashes += 1
                worker.step(Crash, "crash")
            elif action in ("claim", "finish") and worker.record != row:
                worker.step(Conflict)
            elif action == "claim":
                worker.step("ready")
                if row.key:
                    self.renewed.add(row.key)
                    row = replace(row, version=row.version + 1)
                else:
                    key = store.row.key
                    assert key and key not in self.keys
                    self.keys.append(key)
                    row = StateData("pending", row.version + 1, key, self.method)
            elif action == "ready":
                worker.step("waiting")
                assert store.calls[calls:] == [worker.record]
            elif action == "waiting":
                worker.step(Declined if declined else "finish")
            elif action == "finish":
                worker.step("done")
                expected_method = "fail" if declined else self.method
                assert store.closed_by[row.key] == expected_method
                row = StateData(self.outcome, row.version + 1)
            else:
                raise AssertionError(action)
            if worker.phase in (Crash, Declined, Conflict, "done"):
                worker.stop()
                self.workers[i] = None
        if action != "ready":
            assert len(store.calls) == calls
        assert store.writes[before:] == ([] if row == original else [row])
        assert store.row == row
        row.validate()
        assert len(store.effects) == len(set(store.effects))
        if not row.key and row.version:
            assert self.keys[-1] in store.results
            assert row.value == store.results[self.keys[-1]]


class InterleavingTests(unittest.TestCase):
    def race(self):
        race = Race()
        self.addCleanup(race.close)
        return race

    def test_renewal_fences_the_original_completion(self):
        race = self.race()
        for action, i in [
            ("start", 0),
            ("claim", 0),
            ("ready", 0),
            ("deliver", 1),
            ("waiting", 0),
            ("retry", 1),
            ("claim", 1),
            ("finish", 0),  # Only the version changed. This write must lose.
            ("ready", 1),
            ("deliver", 2),
            ("waiting", 1),
            ("finish", 1),
        ]:
            race.step(action, i)
        self.assertEqual(race.store.row, StateData("paid", 3))
        self.assertEqual(race.store.effects, race.keys)

    def test_late_response_after_retry_and_reconcile(self):
        race = self.race()
        for action, i in [
            ("start", 0),
            ("claim", 0),
            ("ready", 0),
            ("retry", 1),
            ("claim", 1),
            ("ready", 1),
            ("deliver", 2),
            ("crash", 1),
            ("reconcile", 1),
            ("finish", 1),
            ("deliver", 1),
            ("waiting", 0),
            ("finish", 0),
        ]:
            race.step(action, i)
        self.assertEqual(race.store.row, StateData("paid", 3))
        self.assertEqual(len(race.store.calls), 2)
        self.assertEqual(len(race.store.results), 1)

    def test_crash_does_not_cancel_in_flight_request(self):
        race = self.race()
        for action, i in [
            ("start", 0),
            ("start", 1),
            ("claim", 0),
            ("claim", 1),
            ("ready", 0),
            ("crash", 0),
            ("deliver", 1),
            ("reconcile", 1),
            ("finish", 1),
        ]:
            race.step(action, i)
        self.assertEqual(race.store.row, StateData("paid", 2))
        self.assertEqual(len(race.store.calls), 1)


if find_spec("hypothesis"):
    from hypothesis import given, settings
    from hypothesis import strategies as st

    cases = st.sampled_from(
        [
            ("charge", "paid"),
            ("charge", "failed"),
            ("remind", "pending"),
            ("decide", "paid"),
            ("decide", "failed"),
            ("decide", "pending"),
        ]
    )

    def exercise(race, data):
        try:
            # Force the first race. Both attempts see the same source row.
            race.step("start", 0)
            race.step("start", 1)
            while choices := list(race.choices()):
                race.step(*data.draw(st.sampled_from(choices)))
        finally:
            race.close()

    class GeneratedInterleavings(unittest.TestCase):
        @settings(
            max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "100")),
            deadline=None,
        )
        @given(data=st.data(), case=cases)
        def test_workers(self, data, case):
            exercise(Race(*case), data)
