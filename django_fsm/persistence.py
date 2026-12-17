"""Synchronous execution records for opt-in standalone state fields."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from threading import Lock, get_ident
from typing import Any, Callable, TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .base import State, TransitionBoundMethod


@dataclass(frozen=True)
class StateData:
    """The durable state and the unfinished invocation, if any.

    Treat checkpoint values as immutable. Each write replaces the record.
    """

    value: Any
    version: int = 0
    transition: str | None = None
    key: str | None = None
    checkpoints: dict[str, Any] = field(default_factory=dict)
    fingerprint: str | None = None
    completed_key: str | None = None
    completed_transition: str | None = None
    step_log: dict[str, dict[str, str]] = field(default_factory=dict)
    requires_review: bool = False

    def validate(self) -> None:
        """Reject ambiguous identities before choosing a recovery path."""
        identities = (
            self.key,
            self.transition,
            self.completed_key,
            self.completed_transition,
        )
        if any(
            item is not None and (not isinstance(item, str) or not item.strip())
            for item in identities
        ):
            raise ValueError("Invalid StateData execution identity")
        active = self.key is not None
        completed = self.completed_key is not None
        if (
            active != (self.transition is not None)
            or completed != (self.completed_transition is not None)
            or (active and completed)
            or (
                not active
                and (self.checkpoints or self.step_log or self.requires_review)
            )
            or (not active and not completed and self.fingerprint is not None)
            or (
                (completed or self.step_log or self.requires_review)
                and not self.fingerprint
            )
            or type(self.requires_review) is not bool
        ):
            raise ValueError("Inconsistent StateData execution identity")
        if self.fingerprint is not None and (
            not isinstance(self.fingerprint, str)
            or len(self.fingerprint) != 64
            or any(c not in "0123456789abcdef" for c in self.fingerprint)
        ):
            raise ValueError("Invalid StateData fingerprint")

    def allows_resume(self, method: str) -> bool:
        """Guarded calls require explicit retry or reconciliation."""
        return self.transition == method and self.fingerprint is None

    @property
    def expected_version(self) -> int:
        """Version to match when persisting this proposed write."""
        return self.version - 1


@dataclass(frozen=True)
class PendingWrite:
    """Transient comparison data for the application's conditional write."""

    previous: StateData
    transition: str
    phase: str


_MISSING = object()


@dataclass(frozen=True)
class Attempt:
    key: str
    result: Any = _MISSING
    step_name: str | None = None
    defer: bool = False


def _check_json(value: Any) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            if not isinstance(name, str):
                raise TypeError("Payload keys must be strings")
            _check_json(item)
    elif isinstance(value, list):
        for item in value:
            _check_json(item)
    elif type(value) not in (str, int, float, bool, type(None)):
        raise TypeError("Payload values must be JSON data")


def _encode(value: Any) -> str:
    _check_json(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(encoded: str) -> str:
    return sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class Recovery:
    fields: tuple[str, ...]
    result: str
    steps: tuple[str, ...] = ()
    revision: int | None = None

    def snapshot(self, obj: Any) -> str:
        data = {name: getattr(obj, name) for name in self.fields}
        return _encode(data)


class Execution:
    """One outer call. Nested methods change the live value, not the record."""

    def __init__(self, record: StateData, transition: str):
        self.snapshot: str | None = None
        self.fingerprint: str | None = None
        self.transition = transition
        self.pending: PendingWrite | None = None
        self.steps: set[str] = set()
        self.plan: tuple[str, ...] = ()
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.methods: list[Any] = []
        self.notifications: list[Callable[[], Any]] = []
        self.writing = False
        self.failed = False

    def payload(self) -> dict[str, Any]:
        if self.snapshot is None:
            raise RuntimeError("No payload declared")
        return json.loads(self.snapshot)

    def bind(self, obj: Any, recovery: Recovery, attempt: Attempt | None) -> None:
        from .base import RecoveryConflict, RecoveryRequired

        record = self.record
        if attempt is None and record.transition is not None:
            raise RecoveryRequired("Confirm the outcome before retrying or reconciling")
        if attempt is not None:
            key = record.key or record.completed_key
            name = record.transition or record.completed_transition
            if not key or key != attempt.key or name != self.transition:
                raise RecoveryConflict("Unknown execution key or transition")
        self.snapshot = recovery.snapshot(obj)
        self.plan = recovery.steps
        identity = self.snapshot
        if self.plan:
            identity = _encode(
                [identity, list(self.plan), recovery.revision, recovery.result]
            )
        self.fingerprint = _digest(identity)
        if attempt is not None and record.fingerprint != self.fingerprint:
            raise RecoveryConflict(
                "Input or step definition differs from the original request"
            )
        if self.plan:
            self.validate_log()

    def validate_log(self) -> None:
        """Only a completed prefix and at most one unresolved effect are valid."""
        from .base import RecoveryConflict

        completed = self.record.checkpoints
        log = self.record.step_log
        if (
            set(completed) != set(self.plan[: len(completed)])
            or set(log) != set(self.plan[: len(log)])
            or len(log) not in (len(completed), len(completed) + 1)
        ):
            raise RecoveryConflict("Inconsistent step history")
        for name, entry in log.items():
            if (
                not isinstance(entry, dict)
                or not entry.get("input")
                or entry.get("key") != self.effect_key(name)
            ):
                raise RecoveryConflict("Incompatible step identity")
            if name in completed:
                if entry.get("output") != _digest(_encode(completed[name])):
                    raise RecoveryConflict("Checkpoint result changed")
            elif "output" in entry:
                raise RecoveryConflict("Missing checkpoint result")

    def effect_key(self, name: str) -> str:
        key = self.record.key
        if not key:
            from .base import RecoveryConflict

            raise RecoveryConflict("No active execution key")
        if name == self.plan[0]:
            return key
        return _digest(_encode([key, name]))


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State, record_type: type[StateData]):
        self.state = state
        self.record_type = record_type
        self.callback: Callable[..., Any] | None = None
        self.active: dict[int, Execution | None] = {}
        self.lock = Lock()

    def current(self, obj: Any) -> Execution | None:
        with self.lock:
            if id(obj) not in self.active:
                return None
            execution = self.active[id(obj)]
        if execution is None:
            raise RuntimeError("Cannot reenter a state getter")
        if execution.owner != get_ident():
            raise RuntimeError("Another thread is executing this state")
        return execution

    def inspect(self, obj: Any) -> tuple[Any, StateData | None]:
        """Return the live state and any interrupted outer invocation."""
        execution = self.current(obj)
        if execution is not None:
            # Nested calls belong to the outer invocation.
            return execution.value, None
        record = self.read(obj)
        return record.value, record if record.transition is not None else None

    def read(self, obj: Any) -> StateData:
        from .base import _require_sync

        getter = self.state._getter
        record = (
            _require_sync(getter(obj), "a synchronous state getter")
            if getter
            else getattr(obj, self.state.propname, None)
        )
        if record is None:
            return self.record_type(value=self.state._default)
        if not isinstance(record, self.record_type):
            raise TypeError("State getter must return the configured StateData type")
        record.validate()
        return record

    def write(self, obj: Any, execution: Execution, phase: str, **changes: Any) -> None:
        from .base import _require_sync

        if execution.failed or execution.writing:
            raise RuntimeError("Cannot persist after a failed or reentrant write")
        previous = execution.record
        proposed = replace(previous, version=previous.version + 1, **changes)
        execution.writing = True
        try:
            self.state._store(obj, proposed)
            if self.callback:
                execution.pending = PendingWrite(previous, execution.transition, phase)
                try:
                    _require_sync(self.callback(obj), "a synchronous persist hook")
                finally:
                    execution.pending = None
        except BaseException:
            execution.failed = True
            self.state._store(obj, previous)
            raise
        finally:
            execution.writing = False
        execution.record = proposed

    def claim(self, obj: Any, execution: Execution) -> str:
        """Claim a fresh execution at the first effect, or renew a loaded key."""
        key = execution.record.key or uuid4().hex
        self.write(
            obj,
            execution,
            "claim",
            transition=execution.transition,
            key=key,
            fingerprint=execution.fingerprint,
            completed_key=None,
            completed_transition=None,
        )
        return key

    def run(
        self,
        method: TransitionBoundMethod,
        args: Any,
        kwargs: Any,
        attempt: Attempt | None = None,
    ) -> Any:
        from .base import RecoveryConflict, TransitionNotAllowed, _require_sync

        obj = method._instance
        execution = self.current(obj)
        outer = execution is None
        recovery = method._descriptor.recovery
        if not outer and recovery:
            raise TransitionNotAllowed(
                "A guarded provider call must be an outer transition"
            )
        if execution is None:
            with self.lock:
                if id(obj) in self.active:
                    raise RuntimeError("Concurrent transition on the same instance")
                self.active[id(obj)] = None
            try:
                execution = Execution(self.read(obj), method._func.__name__)
                with self.lock:
                    self.active[id(obj)] = execution
            except BaseException:
                with self.lock:
                    del self.active[id(obj)]
                raise
        elif not execution.methods or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")

        source = execution.value
        mark = len(execution.notifications)
        previous_result = _MISSING
        assigned = False
        try:
            if attempt is not None and recovery:
                execution.bind(obj, recovery, attempt)
                if execution.record.key is None:
                    if (
                        attempt.defer
                        or attempt.step_name
                        or (recovery.steps and attempt.result is not _MISSING)
                    ):
                        raise RecoveryConflict("Already completed")
                    saved = getattr(obj, recovery.result)
                    if attempt.result is not _MISSING and _encode(
                        attempt.result
                    ) != _encode(saved):
                        raise RecoveryConflict("Conflicting completed result")
                    return saved
            wrapper = method.Wrapper(method, args, kwargs)
            wrapper.lookup()
            unfinished = execution.record.transition if outer else None
            if unfinished is not None and unfinished != execution.transition:
                raise TransitionNotAllowed(f"Unfinished transition: {unfinished}")
            if recovery and attempt is None:
                execution.bind(obj, recovery, attempt)
            elif not recovery and unfinished and execution.record.fingerprint:
                raise RecoveryConflict("Recovery declaration changed")

            if attempt is not None and attempt.defer:
                if not execution.record.requires_review:
                    self.write(obj, execution, "review", requires_review=True)
                return None

            verified = attempt.result if attempt is not None else _MISSING
            if verified is _MISSING:
                wrapper.prepare()
                if unfinished is not None or recovery:
                    self.claim(obj, execution)
            elif recovery and recovery.steps:
                name = attempt.step_name if attempt else None
                if (
                    not name
                    or name not in execution.record.step_log
                    or name in execution.record.checkpoints
                ):
                    raise RecoveryConflict(
                        "Expected the outstanding step and verified result"
                    )
                self.checkpoint(obj, execution, name, verified)
                return None
            else:
                # Guarded transitions have fixed targets. Execution conditions
                # can expire after the receiver has already acted.
                wrapper.apply_target(wrapper.transition.target)
            execution.methods.append(method._descriptor)
            try:
                result = (
                    method.original(*args, **kwargs)
                    if verified is _MISSING
                    else verified
                )
                if recovery:
                    result = _require_sync(result, "a synchronous provider")
                    if recovery.snapshot(obj) != execution.snapshot:
                        raise RecoveryConflict("Input changed during execution")
                    if recovery.steps and (
                        len(execution.steps) != len(recovery.steps)
                        or len(execution.record.checkpoints) != len(recovery.steps)
                    ):
                        raise RecoveryConflict("Incomplete step sequence")
                    previous_result = getattr(obj, recovery.result, _MISSING)
                    setattr(obj, recovery.result, result)
                    assigned = True
                wrapper.resolve_result(result)
                execution.notifications.append(wrapper.notify_success)
            finally:
                execution.methods.pop()
            if outer:
                self.write(
                    obj,
                    execution,
                    "complete",
                    value=execution.value,
                    transition=None,
                    key=None,
                    checkpoints={},
                    step_log={},
                    requires_review=False,
                    fingerprint=execution.fingerprint,
                    completed_key=execution.record.key if recovery else None,
                    completed_transition=execution.transition if recovery else None,
                )
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
            if assigned and recovery:
                if previous_result is _MISSING:
                    delattr(obj, recovery.result)
                else:
                    setattr(obj, recovery.result, previous_result)
            raise
        finally:
            if outer:
                with self.lock:
                    del self.active[id(obj)]

        # The write is committed. Hooks observe the finished record and
        # cannot roll it back, even if a notification raises.
        if outer:
            for notify in execution.notifications:
                _require_sync(notify(), "a synchronous success hook")
        return result

    def step(
        self,
        obj: Any,
        execution: Execution,
        name: str,
        fn: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        from .base import RecoveryConflict, _require_sync

        if execution.plan:
            index = len(execution.steps)
            # Even if user code catches an error, never advance past an
            # unverified effect or complete from an incompatible replay.
            try:
                if index >= len(execution.plan) or execution.plan[index] != name:
                    raise RecoveryConflict(f"Unexpected step: {name!r}")
                execution.steps.add(name)
                return self.planned_step(obj, execution, name, fn, args, kwargs)
            except BaseException:
                execution.failed = True
                raise
        if not isinstance(name, str) or not name:
            raise ValueError("A step needs a nonempty name")
        if name in execution.steps:
            raise ValueError(f"Duplicate step name in this invocation: {name!r}")
        execution.steps.add(name)
        if execution.record.key is None:
            self.claim(obj, execution)
        saved = execution.record.checkpoints
        if name in saved:
            return saved[name]
        result = _require_sync(fn(*args, **kwargs), "a synchronous step")
        self.write(
            obj,
            execution,
            "checkpoint",
            checkpoints={**execution.record.checkpoints, name: result},
        )
        return result

    def planned_step(
        self,
        obj: Any,
        execution: Execution,
        name: str,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        from .base import RecoveryConflict, _require_sync

        if "idempotency_key" in kwargs:
            raise TypeError("Planned effects supply their own idempotency_key")
        encoded = _encode([list(args), kwargs])
        digest = _digest(encoded)
        record = execution.record
        key = execution.effect_key(name)
        if name in record.step_log:
            if record.step_log[name]["input"] != digest:
                raise RecoveryConflict(f"Input changed for step {name!r}")
            if name in record.checkpoints:
                return json.loads(_encode(record.checkpoints[name]))
        else:
            if len(record.step_log) != len(record.checkpoints):
                raise RecoveryConflict("Previous step has not completed")
            # The worker may disappear after the provider accepts the call.
            # Save its identity and exact input digest before crossing that boundary.
            log = {**record.step_log, name: {"input": digest, "key": key}}
            self.write(obj, execution, "step", step_log=log)
        positional, named = json.loads(encoded)
        result = _require_sync(
            fn(*positional, **named, idempotency_key=key), "a synchronous step"
        )
        return self.checkpoint(obj, execution, name, result)

    def checkpoint(self, obj: Any, execution: Execution, name: str, result: Any) -> Any:
        encoded = _encode(result)
        record = execution.record
        entry = {**record.step_log[name], "output": _digest(encoded)}
        self.write(
            obj,
            execution,
            "checkpoint",
            step_log={**record.step_log, name: entry},
            checkpoints={**record.checkpoints, name: json.loads(encoded)},
        )
        return json.loads(encoded)
