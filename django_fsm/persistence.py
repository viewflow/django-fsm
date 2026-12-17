"""Synchronous execution records for opt-in standalone state fields."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from hashlib import sha256
import inspect
import json
from threading import Lock, get_ident
from typing import Any, Callable, TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .base import State, TransitionBoundMethod


@dataclass(frozen=True)
class StateData:
    """Serialize the whole record. The journal retains the last execution only."""

    value: Any
    version: int = 0
    journal: dict[str, Any] = field(default_factory=dict)
    requires_review: bool = False

    @property
    def key(self) -> str | None:
        return None if self.journal.get("done") else self.journal.get("key")

    @property
    def transition(self) -> str | None:
        return self.journal.get("method") if self.key else None

    def validate(self) -> None:
        from .base import RecoveryConflict

        data = self.journal
        if (
            type(self.version) is not int
            or self.version < 0
            or type(self.requires_review) is not bool
            or not isinstance(data, dict)
        ):
            raise ValueError("Invalid state record")
        if data:
            body = {k: v for k, v in data.items() if k != "digest"}
            if data.get("digest") != _digest(_encode(body)):
                raise RecoveryConflict("Invalid execution journal")
        if self.requires_review and not self.key:
            raise ValueError("Review requires an unfinished execution")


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


def _restore_bindings(obj: Any, before: dict[str, Any]) -> None:
    current = vars(obj)
    for name in current.keys() - before.keys():
        del current[name]
    current.update(before)


class Execution:
    """Nested calls share the outer journal and success notifications."""

    def __init__(self, record: StateData, method: TransitionBoundMethod, replay: bool):
        self.transition = method._func.__name__
        self.revision = method._descriptor.revision
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.methods: list[Any] = []
        self.notifications: list[Callable[[], Any]] = []
        self.writing = self.failed = False
        self.guard: Callable[[], None] | None = None
        self.completed = replay and not record.key
        self.entries: list[dict[str, Any]] = (
            json.loads(_encode(record.journal.get("steps", []))) if replay else []
        )
        self.seen: set[str] = set()

    def journal(
        self, entries: list[dict[str, Any]], done: bool = False
    ) -> dict[str, Any]:
        if not entries:
            return {}
        body = dict(
            method=self.transition,
            revision=self.revision,
            key=entries[0]["key"],
            steps=entries,
            done=done,
        )
        if done:
            # Re-enter the original source during read-only replay. Enum
            # members are resolved from the declaration, never imported.
            if isinstance(self.record.value, Enum):
                body["enum"] = self.record.value.name
            elif type(self.record.value) in (str, int, float, bool, type(None)):
                body["source"] = self.record.value
        encoded = _encode(body)
        # Stored snapshots must not alias the live replay cursor.
        return dict(json.loads(encoded), digest=_digest(encoded))


def _replay_source(method: TransitionBoundMethod, journal: dict[str, Any]) -> Any:
    from .base import RecoveryConflict, State

    if "source" in journal:
        return journal["source"]
    # A single declared source also works for older journals and custom values.
    sources = [t.source for t in method._descriptor.get_transitions()]
    if "enum" in journal:
        sources = [
            s for s in sources if isinstance(s, Enum) and s.name == journal["enum"]
        ]
    if len(sources) != 1 or sources[0] is State.ANY:
        raise RecoveryConflict("Cannot reconstruct the original transition source")
    return sources[0]


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State, callback: Callable[..., Any]):
        self.state = state
        self.callback = callback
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
            return StateData(value=self.state._default)
        if not isinstance(record, StateData):
            raise TypeError("State getter must return the configured StateData type")
        record.validate()
        return record

    def write(self, obj: Any, execution: Execution, phase: str, **changes: Any) -> None:
        from .base import _require_sync

        if execution.failed or execution.writing:
            raise RuntimeError("Cannot persist after a failed or reentrant write")
        previous = execution.record
        previous.validate()
        proposed = replace(previous, version=previous.version + 1, **changes)
        execution.writing = True
        try:
            self.state._store(obj, proposed)
            write = PendingWrite(previous, execution.transition, phase)
            _require_sync(self.callback(obj, write), "a synchronous persist hook")
        except BaseException:
            execution.failed = True
            self.state._store(obj, previous)
            raise
        finally:
            execution.writing = False
        execution.record = proposed

    def run(
        self,
        method: TransitionBoundMethod,
        args: Any,
        kwargs: Any,
        attempt: Attempt | None = None,
    ) -> Any:
        from .base import (
            RecoveryConflict,
            RecoveryRequired,
            TransitionNotAllowed,
            _require_sync,
        )

        obj = method._instance
        execution = self.current(obj)
        outer = execution is None
        if not outer and attempt:
            raise TransitionNotAllowed("Only outer transitions can recover")
        if execution is None:
            with self.lock:
                if id(obj) in self.active:
                    raise RuntimeError("Concurrent transition on the same instance")
                self.active[id(obj)] = None
            try:
                execution = Execution(self.read(obj), method, attempt is not None)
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
        record = execution.record
        # Restore ordinary attribute assignments on failed effects or a read-only
        # replay. In-place mutations and external effects cannot be undone.
        before = None
        try:
            if outer and hasattr(obj, "__dict__"):
                before = vars(obj).copy()
            if attempt:
                journal = record.journal
                if (
                    not attempt.key
                    or journal.get("key") != attempt.key
                    or journal.get("method") != execution.transition
                    or journal.get("revision") != execution.revision
                ):
                    raise RecoveryConflict("Unknown execution or revision")
            wrapper = method.Wrapper(method, args, kwargs)
            if not execution.completed or not outer:
                wrapper.lookup()
            if outer and record.transition and not attempt:
                if record.transition != execution.transition:
                    raise TransitionNotAllowed(
                        f"Unfinished transition: {record.transition}"
                    )
                raise RecoveryRequired("Verify the outcome before retrying")
            if attempt and attempt.defer:
                if execution.completed:
                    raise RecoveryConflict("Already completed")
                if not record.requires_review:
                    self.write(obj, execution, "review", requires_review=True)
                return None
            if attempt and attempt.result is not _MISSING:
                self.confirm(obj, execution, attempt.step_name, attempt.result)
                return None

            if outer and execution.completed:
                execution.value = _replay_source(method, record.journal)
                wrapper.lookup()
            elif attempt:
                # A confirmed prefix is a fact. Gate only the first fresh call.
                def guard() -> None:
                    wrapper.check(wrapper.transition.get_unmet_condition(obj))

                execution.guard = guard
            wrapper.prepare(
                check_conditions=not execution.completed and attempt is None
            )
            execution.methods.append(method._descriptor)
            try:
                result = _require_sync(
                    method.original(*args, **kwargs), "a synchronous transition"
                )
                if outer and (
                    execution.failed or len(execution.seen) != len(execution.entries)
                ):
                    raise RecoveryConflict("Incomplete step replay")
                wrapper.resolve_result(result)
                if execution.completed:
                    return result
                execution.notifications.append(wrapper.notify_success)
            finally:
                execution.methods.pop()
            if outer:
                self.write(
                    obj,
                    execution,
                    "complete",
                    value=execution.value,
                    journal=execution.journal(execution.entries, done=True),
                    requires_review=False,
                )
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
            if before is not None and execution.entries and not execution.completed:
                _restore_bindings(obj, before)
                if execution.record is not record:
                    self.state._store(obj, execution.record)
            raise
        finally:
            if outer:
                if execution.completed and before is not None:
                    _restore_bindings(obj, before)
                with self.lock:
                    del self.active[id(obj)]
        if outer:
            for notify in execution.notifications:
                _require_sync(notify(), "a synchronous success hook")
        return result

    def confirm(
        self, obj: Any, execution: Execution, name: str | None, result: Any
    ) -> Any:
        from .base import RecoveryConflict

        encoded = _encode(result)
        entries = execution.entries
        for entry in entries:
            if entry["name"] == name:
                if "result" in entry:
                    if _encode(entry["result"]) != encoded:
                        raise RecoveryConflict("Different verified result")
                    return json.loads(encoded)
                updated = [*entries[:-1], dict(entry, result=json.loads(encoded))]
                self.write(
                    obj, execution, "checkpoint", journal=execution.journal(updated)
                )
                execution.entries = updated
                return json.loads(encoded)
        raise RecoveryConflict("Unknown step")

    def step(
        self,
        method: TransitionBoundMethod,
        name: str,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        from .base import RecoveryConflict, _require_sync

        obj = method._instance
        run = self.current(obj)
        if (
            not run
            or method._descriptor not in run.methods
            or run.writing
            or run.failed
        ):
            raise RuntimeError("No active persistent transition for this method")
        try:
            if not isinstance(name, str) or not name.strip() or name in run.seen:
                raise ValueError("Expected a unique nonempty step name")
            index = len(run.seen)
            run.seen.add(name)
            encoded = _encode([list(args), kwargs])
            identity = _digest(encoded)
            entries = run.entries
            if index < len(entries):
                entry = entries[index]
                if entry["name"] != name or entry["input"] != identity:
                    raise RecoveryConflict("Step name, order or input changed")
                if "result" in entry:
                    return json.loads(_encode(entry["result"]))
                key = entry["key"]
            else:
                if entries and "result" not in entries[-1]:
                    raise RecoveryConflict("Previous step is still running")
                if run.completed:
                    raise RecoveryConflict("Unexpected step on completed replay")
                key = (
                    uuid4().hex
                    if not entries
                    else _digest(_encode([entries[0]["key"], name]))
                )
                entries = [*entries, dict(name=name, key=key, input=identity)]
            if run.guard:
                live, run.value = run.value, run.record.value
                try:
                    run.guard()
                finally:
                    run.value = live
                run.guard = None
            positional, named = json.loads(encoded)
            inspect.signature(fn).bind(key, *positional, **named)
            if inspect.iscoroutinefunction(fn):
                raise TypeError("Expected a synchronous step")
            self.write(
                obj, run, "claim", journal=run.journal(entries), requires_review=False
            )
            run.entries = entries
            result = _require_sync(fn(key, *positional, **named), "a synchronous step")
            return self.confirm(obj, run, name, result)
        except BaseException:
            run.failed = True
            raise
