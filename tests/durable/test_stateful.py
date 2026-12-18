"""Compare real persistent transitions with a model of one durable row."""

import os
import unittest
from dataclasses import replace
from importlib.util import find_spec

if find_spec("hypothesis") is None:
    raise unittest.SkipTest("Install the test extra to run stateful tests")

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from django_fsm import (
    InvalidTargetState,
    RecoveryConflict,
    RecoveryRequired,
    State,
    StateData,
    TransitionNotAllowed,
)


class Conflict(Exception):
    pass


class Declined(Exception):
    pass


class GetterError(Exception):
    pass


class Store:
    """The provider records the committed snapshot it sees at call time."""

    def __init__(self):
        self.row = StateData("pending")
        self.events = []
        self.results = {}

    def advance(self):
        self.row = replace(self.row, version=self.row.version + 1)
        self.events.append(("race", self.row))

    def send(self, name, key, result):
        self.events.append(("send", name, key, self.row))
        return self.results.setdefault(key, result)


class Payment:
    state = State(str, default="pending", persistent=True)

    def __init__(self, store):
        self.store = store
        self.record = store.row
        self.fault = None

    @state.getter()
    def load(self):
        if self.fault == "getter":
            self.fault = None
            raise GetterError
        return self.record

    @state.setter()
    def save(self, previous, current, transition):
        row = self.store.row
        if (previous.value, previous.version, previous.key) != (
            row.value,
            row.version,
            row.key,
        ):
            raise Conflict
        if self.fault == ("claim" if current.key else "completion"):
            raise Conflict
        self.store.events.append(("write", transition, current))
        self.record = self.store.row = current

    def call(self, name, result):
        method = getattr(self, name)
        try:
            key = method.key
        except Exception:
            if self.fault not in ("claim", "validation"):
                raise
            # Swallow a failed claim, try to get the key again, then return
            # normally. Neither a second attempt nor completion may commit.
            self.fault = None
            try:
                key = method.key
            except RuntimeError:
                return "paid"
        if self.fault == "before":
            raise TimeoutError
        result = self.store.send(name, key, result)
        if self.fault == "after":
            raise TimeoutError
        if self.fault == "race":
            self.store.advance()
        if self.fault == "nested":
            self.reset()
        return result

    @state.transition(source="pending", target="paid")
    def charge(self, result):
        if self.call("charge", result) == "failed":
            raise Declined

    @state.transition(
        source="pending", target=State.RETURN_VALUE("paid", "failed", "pending")
    )
    def decide(self, result):
        return self.call("decide", result)

    @state.transition(
        source="pending",
        target=State.GET_STATE(
            lambda obj, result: result, states=["paid", "failed", "pending"]
        ),
    )
    def route(self, result):
        self.call("route", result)

    @state.transition(source="pending", target="pending")
    def remind(self, result):
        self.call("remind", result)

    @state.transition(source="pending", target="paid")
    def deferred(self):
        def send():
            yield self.call("deferred", "paid")

        return send()

    @state.transition(source="pending", target="failed")
    def fail(self):
        self.close()

    @state.transition(source="failed", target="closed")
    def close(self):
        pass

    @state.transition(source=State.ANY, target="pending")
    def reset(self):
        pass


raises = unittest.TestCase().assertRaises
methods = st.sampled_from(["charge", "decide", "route", "remind"])
outcomes = st.sampled_from(["paid", "failed", "pending"])
faults = st.sampled_from(
    ["none", "before", "after", "race", "completion", "claim", "validation", "nested"]
)


class DurableMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.store = Store()
        self.worker = Payment(self.store)
        self.row = StateData("pending")
        self.expected = []
        self.issued = set()
        self.results = {}

    def write(self, name, value, key=None):
        self.row = StateData(value, self.row.version + 1, key, name if key else None)
        self.expected.append(("write", name, self.row))

    def advance(self):
        self.row = replace(self.row, version=self.row.version + 1)
        self.expected.append(("race", self.row))

    def attempt(self, name, result, fault):
        previous = self.row
        if name == "remind":
            result = "pending"
        elif name == "charge" and result == "pending":
            result = "paid"
        result = self.results.get(previous.key, result)
        method = getattr(self.worker, name)
        self.worker.fault = fault
        if fault == "validation":
            worker = self.worker

            class RejectClaim(StateData):
                def validate(self):
                    super().validate()
                    if worker.fault == "validation" and self.version > previous.version:
                        raise ValueError("rejected claim")

            self.worker.record = RejectClaim(
                previous.value, previous.version, previous.key, previous.transition
            )

        def run():
            if previous.key:
                method.retry(previous.key, result)
            else:
                method(result)

        if fault in ("claim", "validation"):
            # The body catches the failure. A retry must still require a key.
            expected = RecoveryConflict if previous.key else RuntimeError
            with raises(expected):
                run()
            self.worker = Payment(self.store)
            return

        error = {
            "before": TimeoutError,
            "after": TimeoutError,
            "race": Conflict,
            "completion": Conflict,
            "nested": TransitionNotAllowed,
        }.get(fault)
        if (
            name == "charge"
            and result == "failed"
            and fault in ("none", "race", "completion")
        ):
            error = Declined
        if error:
            with raises(error):
                run()
        else:
            run()

        # Only the new UUID comes from the system under test. Predict every
        # other field, including the exact snapshot visible to the provider.
        key = previous.key
        if not key:
            event, transition, claim = self.store.events[0]
            assert (event, transition) == ("write", name)
            key = claim.key
            assert key and key not in self.issued
            self.issued.add(key)
        self.write(name, "pending", key)
        if fault != "before":
            self.expected.append(("send", name, key, self.row))
            self.results[key] = result
        if fault == "race":
            self.advance()
        if not error:
            self.write(name, result)
        self.worker.fault = None
        if error:
            self.worker = Payment(self.store)

    @precondition(lambda self: self.row.value == "pending" and not self.row.key)
    @rule(name=methods, result=outcomes, fault=faults)
    def start(self, name, result, fault):
        self.attempt(name, result, fault)

    @precondition(lambda self: self.row.value == "pending" and not self.row.key)
    @rule()
    def reject_generator(self):
        with raises(TypeError):
            self.worker.deferred()

    @precondition(lambda self: self.row.key is not None)
    @rule(result=outcomes, fault=faults)
    def retry(self, result, fault):
        self.attempt(self.row.transition, result, fault)

    @precondition(lambda self: self.row.key in self.results)
    @rule(reject=st.booleans())
    def reconcile(self, reject):
        name, key = self.row.transition, self.row.key
        result = self.results[key]
        method = getattr(self.worker, name)
        via = name == "charge" and result == "failed"

        def run():
            if via:
                method.reconcile(key, via=self.worker.fail)
            elif name in ("decide", "route"):
                method.reconcile(key, result)
            else:
                method.reconcile(key)

        if reject:
            self.worker.fault = "completion"
            with raises(Conflict):
                run()
            self.worker = Payment(self.store)
        else:
            run()
            if via:
                self.write("fail", "closed")
            else:
                self.write(name, result)

    @precondition(lambda self: self.row.key is not None)
    @rule(name=methods)
    def blocked(self, name):
        active = self.row.transition
        error = RecoveryRequired if name == active else TransitionNotAllowed
        with raises(error):
            getattr(self.worker, name)("paid")
        wrong = "charge" if active != "charge" else "decide"
        with raises(RecoveryConflict):
            getattr(self.worker, wrong).retry(self.row.key, "paid")
        error = (
            InvalidTargetState if active in ("decide", "route") else RecoveryConflict
        )
        with raises(error):
            getattr(self.worker, active).reconcile(self.row.key, "unknown")

    @rule(name=methods)
    def wrong_key(self, name):
        for key in self.issued.difference({self.row.key}) | {"unknown"}:
            method = getattr(self.worker, name)
            with raises(RecoveryConflict):
                method.retry(key, "paid")
            with raises(RecoveryConflict):
                method.reconcile(key)

    @rule()
    def local(self):
        if self.row.key:
            with raises(TransitionNotAllowed):
                self.worker.reset()
        elif self.row.value == "pending":
            self.worker.fail()
            self.write("fail", "closed")
        else:
            self.worker.reset()
            self.write("reset", "pending")

    @rule()
    def stale_writer(self):
        self.store.advance()
        self.advance()
        with raises(Conflict):
            if self.row.key:
                getattr(self.worker, self.row.transition).retry(self.row.key, "paid")
            elif self.row.value == "pending":
                self.worker.charge("paid")
            else:
                self.worker.reset()
        self.worker = Payment(self.store)

    @rule(same=st.booleans())
    def direct_set(self, same):
        value = self.row.value if same else "unknown"
        if self.row.key or not same:
            with raises(TransitionNotAllowed):
                Payment.state.set(self.worker, value)
        else:
            Payment.state.set(self.worker, value)

    @rule(name=methods)
    def getter_fails(self, name):
        # A failed load must release the instance for the next call.
        self.worker.fault = "getter"
        with raises(GetterError):
            getattr(self.worker, name)("paid")

    @rule()
    def crash(self):
        self.worker = Payment(self.store)

    @invariant()
    def check(self):
        assert not Payment.state._persistence.active
        assert self.store.events == self.expected
        assert self.store.results == self.results
        assert self.store.row == self.row == self.worker.record
        self.store.row.validate()
        fresh = Payment(self.store)
        assert fresh.state == self.row.value
        assert fresh.charge.can_proceed() == (
            self.row.value == "pending" and not self.row.key
        )
        self.store.events.clear()
        self.expected.clear()


TestDurable = DurableMachine.TestCase
TestDurable.settings = settings(
    max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "100")),
    stateful_step_count=30,
    deadline=None,
)
