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
    """Durable state with at most one active invocation."""

    value: Any
    version: int = 0
    key: str | None = None
    transition: str | None = None

    def validate(self) -> None:
        if (
            type(self.version) is not int
            or self.version < 0
            or any(
                item is not None and (not isinstance(item, str) or not item.strip())
                for item in (self.key, self.transition)
            )
            or (self.key is None) != (self.transition is None)
        ):
            raise ValueError("Inconsistent StateData identity")


@dataclass(frozen=True)
class Attempt:
    key: str
    reconcile: bool = False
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
        # Conditions and target resolvers run while preparing a transition.
        self.preparing = False
        self.notifications: list[Callable[[], Any]] = []
        self.writing = self.failed = self.claimed = False


class Watch:
    """Cross-thread reads of one instance and executions that overlapped them."""

    def __init__(self):
        self.readers = 0
        self.overlaps = 0


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State):
        self.state = state
        # The owner thread ID reserves the instance during the initial getter.
        self.active: dict[int, Execution | int] = {}
        # Instances read by other threads right now. An execution that starts
        # or ends during a read may have mixed fields the setter was still
        # publishing, so the read is repeated. Only executions on the same
        # instance count, and the entry is gone once its last reader leaves.
        self.watched: dict[int, Watch] = {}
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

    def touch(self, key: int) -> None:
        """Mark reads in progress on this instance as overlapped. Hold the lock."""
        watch = self.watched.get(key)
        if watch is not None:
            watch.overlaps += 1

    def inspect(self, obj: Any) -> tuple[Any, StateData | None]:
        """Only the owner sees the live target and may enter nested calls."""
        key = id(obj)
        watch: Watch | None = None
        try:
            while True:
                with self.lock:
                    active = self.active.get(key)
                    if isinstance(active, Execution):
                        if active.owner != get_ident():
                            return active.record.value, active.record
                        return active.value, None
                    if active == get_ident():
                        raise RuntimeError("Cannot reenter a state getter")
                    if watch is None:
                        watch = self.watched.setdefault(key, Watch())
                        watch.readers += 1
                    overlaps = watch.overlaps
                # No snapshot yet. Read independently, outside the registry
                # lock. Validate only a read that no execution overlapped: a
                # torn mix of fields from before and after a claim is no
                # evidence of damage.
                record = self.load(obj)
                with self.lock:
                    current = self.active.get(key)
                    if isinstance(current, Execution):
                        return current.record.value, current.record
                    if watch.overlaps == overlaps:
                        break
                # An execution started and ended during the read. Read again.
        finally:
            if watch is not None:
                with self.lock:
                    watch.readers -= 1
                    if not watch.readers:
                        del self.watched[key]
        record.validate()
        busy = current is not None or record.transition is not None
        return record.value, record if busy else None

    def read(self, obj: Any) -> StateData:
        record = self.load(obj)
        record.validate()
        return record

    def load(self, obj: Any) -> StateData:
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
        return record

    def write(self, obj: Any, execution: Execution, **changes: Any) -> None:
        from .base import _require_sync

        if execution.failed or execution.writing:
            raise RuntimeError("Cannot persist after a failed or reentrant write")
        previous = execution.record
        previous.validate()
        proposed = replace(previous, version=previous.version + 1, **changes)
        proposed.validate()
        execution.writing = True
        try:
            setter = self.state._setter
            assert setter is not None
            _require_sync(
                setter(obj, previous, proposed, execution.transition),
                "a synchronous state setter",
            )
            if self.state._getter is None:
                setattr(obj, self.state.propname, proposed)
        except BaseException:
            execution.failed = True
            raise
        finally:
            execution.writing = False
        with self.lock:
            execution.record = proposed

    def key(self, method: TransitionBoundMethod) -> str:
        from .base import TransitionNotAllowed

        obj = method._instance
        run = self.current(obj)
        if run and run.preparing:
            raise TransitionNotAllowed(
                "Conditions and target resolvers cannot claim an effect"
            )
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
                key=run.record.key or uuid4().hex,
                transition=run.transition,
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
            # The stored operation is identified by name. A subclass can
            # redeclare it with a new descriptor under the same name.
            or via._func.__name__ == method._func.__name__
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

        if self.state._setter is None:
            raise TypeError("A persistent State requires a setter")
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
                self.touch(id(obj))
            try:
                execution = Execution(self.read(obj), method)
                with self.lock:
                    self.active[id(obj)] = execution
            except BaseException:
                with self.lock:
                    del self.active[id(obj)]
                    self.touch(id(obj))
                raise
        elif execution.preparing:
            raise TransitionNotAllowed(
                "Conditions and target resolvers cannot run transitions"
            )
        elif not execution.depth or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")

        if (
            not outer
            and execution.resolving
            and (
                method._descriptor is execution.descriptor
                or method._func.__name__ == execution.record.transition
            )
        ):
            raise RecoveryConflict("Cannot reenter the interrupted transition")

        source = execution.value
        mark = len(execution.notifications)
        record = execution.record
        try:
            if attempt:
                if not attempt.key:
                    raise RecoveryConflict("Missing operation key")
                if (record.key, record.transition) != (
                    attempt.key,
                    execution.transition,
                ):
                    raise RecoveryConflict("Unknown operation or transition")
                self._validate_via(method, attempt)
            wrapper = method.Wrapper(method, args, kwargs)
            wrapper.lookup()
            if outer and record.transition and not attempt:
                if record.transition != execution.transition:
                    raise TransitionNotAllowed(
                        f"Unfinished transition: {record.transition}"
                    )
                raise RecoveryRequired("Verify the outcome before retrying")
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
                execution.preparing = True
                try:
                    wrapper.prepare()
                finally:
                    execution.preparing = False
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
                self.write(
                    obj,
                    execution,
                    value=execution.value,
                    key=None,
                    transition=None,
                )
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
            raise
        finally:
            if outer:
                with self.lock:
                    del self.active[id(obj)]
                    self.touch(id(obj))
        if outer:
            for notify in execution.notifications:
                _require_sync(notify(), "a synchronous success hook")
        return result
