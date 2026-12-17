"""Synchronous execution records for opt-in standalone state fields."""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Lock, get_ident
from typing import Any, Callable, TYPE_CHECKING
from uuid import uuid4

from .utils import DEFAULT

if TYPE_CHECKING:
    from .base import State, TransitionBoundMethod


@dataclass(frozen=True)
class StateData:
    """Durable state with at most one active or last completed invocation."""

    value: Any
    version: int = 0
    key: str | None = None
    transition: str | None = None
    requires_review: bool = False
    completed_key: str | None = None
    completed_transition: str | None = None
    completed_via: str | None = None

    def validate(self) -> None:
        identities = (
            self.key,
            self.transition,
            self.completed_key,
            self.completed_transition,
            self.completed_via,
        )
        if (
            type(self.version) is not int
            or self.version < 0
            or type(self.requires_review) is not bool
            or any(
                item is not None and (not isinstance(item, str) or not item.strip())
                for item in identities
            )
            or (self.key is None) != (self.transition is None)
            or (self.completed_key is None) != (self.completed_transition is None)
            or (self.completed_via and not self.completed_key)
            or (self.key and self.completed_key)
            or (self.requires_review and not self.key)
        ):
            raise ValueError("Inconsistent StateData identity")


@dataclass(frozen=True)
class PendingWrite:
    """Transient comparison data for the application's conditional write."""

    previous: StateData
    transition: str
    phase: str


@dataclass(frozen=True)
class Attempt:
    key: str
    reconcile: bool = False
    defer: bool = False
    target: Any = DEFAULT
    via: TransitionBoundMethod | None = None


class Execution:
    """Transient live target and callbacks shared by nested local calls."""

    def __init__(self, record: StateData, method: TransitionBoundMethod):
        self.transition = method._func.__name__
        self.descriptor = method._descriptor
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.depth = 0
        self.resolving = False
        self.notifications: list[Callable[[], Any]] = []
        self.writing = self.failed = self.claimed = False


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State, callback: Callable[..., Any]):
        self.state = state
        self.callback = callback
        # The owner thread ID reserves the instance during the initial getter.
        self.active: dict[int, Execution | int] = {}
        self.lock = Lock()

    def current(self, obj: Any) -> Execution | None:
        with self.lock:
            if id(obj) not in self.active:
                return None
            execution = self.active[id(obj)]
        if isinstance(execution, int):
            if execution == get_ident():
                raise RuntimeError("Cannot reenter a state getter")
            raise RuntimeError("Another thread is executing this state")
        if execution.owner != get_ident():
            raise RuntimeError("Another thread is executing this state")
        return execution

    def inspect(self, obj: Any) -> tuple[Any, StateData | None]:
        """Only the owner sees the live target and may enter nested calls."""
        with self.lock:
            active = self.active.get(id(obj))
            if isinstance(active, Execution):
                if active.owner != get_ident():
                    return active.record.value, active.record
                return active.value, None
            if active == get_ident():
                raise RuntimeError("Cannot reenter a state getter")
        # No snapshot yet. Read independently, outside the registry lock.
        record = self.read(obj)
        with self.lock:
            current = self.active.get(id(obj))
            if isinstance(current, Execution):
                return current.record.value, current.record
        busy = current is not None or record.transition is not None
        return record.value, record if busy else None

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
        proposed.validate()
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
        with self.lock:
            execution.record = proposed

    def key(self, method: TransitionBoundMethod) -> str:
        from .base import TransitionNotAllowed

        obj = method._instance
        run = self.current(obj)
        if run and run.resolving:
            raise TransitionNotAllowed("A recovery transition cannot claim an effect")
        if not run or not run.depth or run.writing or run.failed:
            raise RuntimeError("No active persistent transition")
        if run.depth != 1:
            raise TransitionNotAllowed(
                "An external effect requires an outer transition"
            )
        if method._descriptor is not run.descriptor:
            raise RuntimeError("Key belongs to a different transition")
        if not run.claimed:
            self.write(
                obj,
                run,
                "claim",
                key=run.record.key or uuid4().hex,
                transition=run.transition,
                completed_key=None,
                completed_transition=None,
                completed_via=None,
            )
            run.claimed = True
        assert run.record.key
        return run.record.key

    def _validate_via(self, method: TransitionBoundMethod, attempt: Attempt) -> None:
        from .base import RecoveryConflict, TransitionBoundMethod

        via = attempt.via
        if via is not None and (
            attempt.target is not DEFAULT
            or not isinstance(via, TransitionBoundMethod)
            or via._instance is not method._instance
            or via._state is not self.state
            or via._descriptor is method._descriptor
            or via.is_async
        ):
            raise RecoveryConflict(
                "Expected a different local transition on the same state"
            )

    @staticmethod
    def _reconcile(wrapper: TransitionBoundMethod.Wrapper, attempt: Attempt) -> None:
        from .base import RecoveryConflict, State

        target = wrapper.transition.target
        if isinstance(target, (State.GET_STATE, State.RETURN_VALUE)):
            if attempt.target is DEFAULT:
                raise RecoveryConflict(
                    f"A verified {type(target).__name__} target is required"
                )
            wrapper.transition._check_allowed(
                attempt.target, wrapper.transition.declared_targets()
            )
            wrapper.apply_target(attempt.target)
        elif attempt.target is not DEFAULT:
            raise RecoveryConflict("A fixed target cannot be overridden")
        else:
            wrapper.apply_target(target)

    @staticmethod
    def _check_replay(
        method: TransitionBoundMethod, attempt: Attempt, record: StateData
    ) -> None:
        from .base import RecoveryConflict, State

        # The original source has been replaced. Never run a resolver or guess
        # the signature of a method with mixed fixed and dynamic declarations.
        explicit = attempt.target is not DEFAULT
        for transition in method.get_transitions():
            dynamic = isinstance(
                transition.target, (State.GET_STATE, State.RETURN_VALUE)
            )
            if explicit != dynamic:
                raise RecoveryConflict("Incompatible completed recovery arguments")
        if explicit and attempt.target != record.value:
            raise RecoveryConflict("Already completed with a different target")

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
                self.active[id(obj)] = get_ident()
            try:
                execution = Execution(self.read(obj), method)
                with self.lock:
                    self.active[id(obj)] = execution
            except BaseException:
                with self.lock:
                    del self.active[id(obj)]
                raise
        elif not execution.depth or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")

        if (
            not outer
            and execution.resolving
            and method._descriptor is execution.descriptor
        ):
            raise RecoveryConflict("Cannot reenter the interrupted transition")

        source = execution.value
        mark = len(execution.notifications)
        record = execution.record
        try:
            via_name = None
            if attempt:
                self._validate_via(method, attempt)
                if attempt.via is not None:
                    via_name = attempt.via._func.__name__
                if not attempt.key:
                    raise RecoveryConflict("Missing operation key")
                if (record.completed_key, record.completed_transition) == (
                    attempt.key,
                    execution.transition,
                ):
                    if attempt.defer or (
                        attempt.reconcile and via_name != record.completed_via
                    ):
                        raise RecoveryConflict("Already completed")
                    if attempt.reconcile and via_name is None:
                        self._check_replay(method, attempt, record)
                    return None
                if (record.key, record.transition) != (
                    attempt.key,
                    execution.transition,
                ):
                    raise RecoveryConflict("Unknown operation or transition")
            wrapper = method.Wrapper(method, args, kwargs)
            wrapper.lookup()
            if outer and record.transition and not attempt:
                if record.transition != execution.transition:
                    raise TransitionNotAllowed(
                        f"Unfinished transition: {record.transition}"
                    )
                raise RecoveryRequired("Verify the outcome before retrying")
            if attempt and attempt.defer:
                if not record.requires_review:
                    self.write(obj, execution, "review", requires_review=True)
                return None

            if attempt and attempt.reconcile and attempt.via is None:
                self._reconcile(wrapper, attempt)
                result = None
            else:
                if attempt and attempt.via is not None:
                    execution.resolving = True
                    method = attempt.via
                    execution.transition = method._func.__name__
                    wrapper = method.Wrapper(method, (), {})
                    wrapper.lookup()
                wrapper.prepare()
                execution.depth += 1
                try:
                    result = _require_sync(
                        method.original(*args, **kwargs), "a synchronous transition"
                    )
                finally:
                    execution.depth -= 1
                if attempt and not attempt.reconcile and not execution.claimed:
                    raise RecoveryConflict(
                        "Retry did not use the original operation key"
                    )
                wrapper.resolve_result(result)
            if attempt and attempt.reconcile:
                # A declared self-loop already has a known successful outcome.
                chosen = attempt.via is not None or attempt.target is not DEFAULT
                if chosen and execution.value == source:
                    raise RecoveryConflict("Recovery must leave the original state")
                result = None
            execution.notifications.append(wrapper.notify_success)
            if outer:
                key = execution.record.key
                self.write(
                    obj,
                    execution,
                    "complete",
                    value=execution.value,
                    key=None,
                    transition=None,
                    requires_review=False,
                    completed_key=key,
                    completed_transition=execution.record.transition,
                    completed_via=via_name,
                )
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
            raise
        finally:
            if outer:
                with self.lock:
                    del self.active[id(obj)]
        if outer:
            for notify in execution.notifications:
                _require_sync(notify(), "a synchronous success hook")
        return result
