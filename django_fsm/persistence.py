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

    def validate(self) -> None:
        identities = (
            self.key,
            self.transition,
            self.completed_key,
            self.completed_transition,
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
        """Only the owner sees the live target and may enter nested calls."""
        with self.lock:
            if id(obj) in self.active:
                execution = self.active[id(obj)]
                if execution is None:
                    raise RuntimeError("Cannot reenter a state getter")
                if execution.owner != get_ident():
                    return execution.record.value, execution.record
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
            )
            run.claimed = True
        assert run.record.key
        return run.record.key

    def _reconcile(
        self,
        execution: Execution,
        wrapper: TransitionBoundMethod.Wrapper,
        attempt: Attempt,
    ) -> TransitionBoundMethod.Wrapper:
        from .base import RecoveryConflict, State, TransitionBoundMethod, _require_sync

        target = wrapper.transition.target
        via = attempt.via
        if via is not None:
            parent = wrapper.parent
            if (
                attempt.target is not DEFAULT
                or not isinstance(via, TransitionBoundMethod)
                or via._instance is not parent._instance
                or via._state is not self.state
                or via._descriptor is parent._descriptor
                or via.is_async
            ):
                raise RecoveryConflict(
                    "Expected a different local transition on the same state"
                )
            # Keep the original claim until the alternative commits. Do not
            # dispatch another outer call or leave an unclaimed source row.
            execution.resolving = True
            alternative = via.Wrapper(via, (), {})
            alternative.begin()
            result = _require_sync(via.original(), "a synchronous recovery transition")
            alternative.resolve_result(result)
            if execution.value == execution.record.value:
                raise RecoveryConflict("Recovery must leave the original state")
            execution.transition = via._func.__name__
            return alternative

        if isinstance(target, State.RETURN_VALUE):
            if attempt.target is DEFAULT:
                raise RecoveryConflict("A verified RETURN_VALUE target is required")
            wrapper.resolve_result(attempt.target)
        elif isinstance(target, State.GET_STATE) or attempt.target is not DEFAULT:
            raise RecoveryConflict("Only RETURN_VALUE accepts an explicit target")
        else:
            wrapper.apply_target(target)
        return wrapper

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
                execution = Execution(self.read(obj), method)
                with self.lock:
                    self.active[id(obj)] = execution
            except BaseException:
                with self.lock:
                    del self.active[id(obj)]
                raise
        elif not execution.depth or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")

        source = execution.value
        mark = len(execution.notifications)
        record = execution.record
        try:
            if attempt:
                if not attempt.key:
                    raise RecoveryConflict("Missing operation key")
                if (record.completed_key, record.completed_transition) == (
                    attempt.key,
                    execution.transition,
                ):
                    if attempt.defer or (
                        attempt.target is not DEFAULT and attempt.target != record.value
                    ):
                        raise RecoveryConflict("Already completed")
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

            if attempt and attempt.reconcile:
                wrapper = self._reconcile(execution, wrapper, attempt)
                result = None
            else:
                wrapper.prepare()
                execution.depth += 1
                try:
                    result = _require_sync(
                        method.original(*args, **kwargs), "a synchronous transition"
                    )
                finally:
                    execution.depth -= 1
                if attempt and not execution.claimed:
                    raise RecoveryConflict(
                        "Retry did not use the original operation key"
                    )
                wrapper.resolve_result(result)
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
