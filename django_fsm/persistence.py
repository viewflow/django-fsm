"""Synchronous execution records for opt-in standalone state fields."""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Lock, get_ident
from typing import Any, Callable, TYPE_CHECKING
from uuid import uuid4

from .utils import DEFAULT

if TYPE_CHECKING:
    from .base import State, TransitionBoundMethod


class ConcurrentTransition(Exception):
    """The persisted state changed after it was observed."""


@dataclass(frozen=True)
class StateData:
    """Durable state with at most one active invocation.

    ``transition`` names the method that claimed ``key``. Both clear on completion.
    """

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
        self.wrapper: TransitionBoundMethod.Wrapper
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.depth = 0
        self.resolving = False
        # Conditions and target resolvers run while preparing a transition.
        self.preparing = False
        # reconcile cannot replay nested state changes, so an execution
        # either claims an external effect or runs nested transitions.
        self.nested = False
        self.notifications: list[Callable[[], Any]] = []
        self.writing = self.failed = self.claimed = False


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State):
        self.state = state
        # The owner thread ID reserves the instance during the initial getter.
        self.active: dict[int, Execution | int] = {}
        self.lock = Lock()

    def current(self, obj: Any) -> Execution | None:
        with self.lock:
            execution = self.active.get(id(obj))
        if execution is None:
            return None
        if isinstance(execution, int):
            if execution == get_ident():
                raise RuntimeError("Cannot reenter a state getter")
            raise RuntimeError("Another thread is executing this state")
        if execution.owner != get_ident():
            raise RuntimeError("Another thread is executing this state")
        return execution

    def release(self, obj: Any, execution: Execution) -> None:
        # A commit callback may already have started another execution.
        with self.lock:
            if self.active.get(id(obj)) is execution:
                del self.active[id(obj)]

    def inspect(self, obj: Any) -> tuple[Any, StateData | None]:
        """Return the state and the record of an unfinished operation.

        The owner sees its live target. An instance belongs to one thread,
        so current() refuses other threads while it executes.
        """
        execution = self.current(obj)
        if execution:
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

    def write(self, obj: Any, execution: Execution, **changes: Any) -> None:
        from .base import _require_sync

        # The body may have caught the error of a failed claim write.
        if execution.failed:
            raise RuntimeError("Cannot persist after a failed write")
        previous = execution.record
        execution.writing = True
        try:
            # A rejected record fails the execution like a failed setter.
            proposed = replace(previous, version=previous.version + 1, **changes)
            proposed.validate()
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
        # Only the owner thread reaches its execution.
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
            raise RuntimeError("No active durable transition")
        if run.depth != 1:
            raise TransitionNotAllowed(
                "An external effect requires an outer transition"
            )
        if method._descriptor is not run.wrapper.parent._descriptor:
            raise RuntimeError("Key belongs to a different transition")
        if run.nested:
            raise TransitionNotAllowed(
                "An external effect cannot follow nested transitions"
            )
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
            # The stored operation is identified by name. A subclass can
            # redeclare it with a new descriptor under the same name.
            or via._func.__name__ == method._func.__name__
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
            wrapper.apply_target(
                wrapper.transition._check_allowed(
                    attempt.target, wrapper.transition.declared_targets()
                )
            )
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
        *,
        expected: StateData | None = None,
    ) -> Any:
        from .base import (
            RecoveryConflict,
            RecoveryRequired,
            TransitionConditionsUnmet,
            TransitionNotAllowed,
            _require_sync,
        )

        if self.state._setter is None:
            raise TypeError("A durable State requires a setter")
        obj = method._instance
        execution = self.current(obj)
        outer = execution is None
        if not outer and expected is not None:
            raise ConcurrentTransition("A submitted transition cannot be nested")
        if not outer and attempt:
            raise TransitionNotAllowed("Only outer transitions can recover")
        if execution is None:
            with self.lock:
                if id(obj) in self.active:
                    raise RuntimeError("Concurrent transition on the same instance")
                self.active[id(obj)] = get_ident()
            try:
                record = self.read(obj)
                # A submitted action belongs to the version that was authorized.
                # Use this same read for execution, including the first claim.
                if expected is not None and record != expected:
                    raise ConcurrentTransition("Durable state changed before execution")
                execution = Execution(record, method)
                with self.lock:
                    self.active[id(obj)] = execution
            except BaseException:
                with self.lock:
                    del self.active[id(obj)]
                raise
        elif execution.preparing:
            raise TransitionNotAllowed(
                "Conditions and target resolvers cannot run transitions"
            )
        elif not execution.depth or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")
        elif execution.claimed:
            raise TransitionNotAllowed(
                "A transition with an external effect cannot run nested transitions"
            )
        else:
            execution.nested = True

        if execution.resolving and method._func.__name__ == execution.record.transition:
            raise RecoveryConflict("Cannot reenter the interrupted transition")

        source = execution.value
        mark = len(execution.notifications)
        record = execution.record
        try:
            if attempt:
                if (record.key, record.transition) != (
                    attempt.key,
                    execution.transition,
                ):
                    raise RecoveryConflict("Unknown operation or transition")
                self._validate_via(method, attempt)
                if attempt.via is not None:
                    # The recovery method has its own source, guards and results.
                    execution.resolving = True
                    method = attempt.via
                    execution.transition = method._func.__name__
            wrapper = method.Wrapper(method, args, kwargs)
            if outer:
                execution.wrapper = wrapper
            wrapper.lookup()
            if outer and record.transition and not attempt:
                if record.transition != execution.transition:
                    raise TransitionNotAllowed(
                        f"Unfinished transition: {record.transition}"
                    )
                raise RecoveryRequired("Verify the outcome before retrying")
            if attempt and attempt.reconcile and attempt.via is None:
                self._reconcile(wrapper, attempt)
            else:
                execution.preparing = True
                try:
                    wrapper.prepare()
                except TransitionConditionsUnmet as exc:
                    if expected is None:
                        raise
                    raise ConcurrentTransition("Transition conditions changed") from exc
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
                self.release(obj, execution)
        if outer:
            # Everything is committed. Run every hook, then report the first error.
            errors = []
            for notify in execution.notifications:
                try:
                    _require_sync(notify(), "a synchronous success hook")
                except Exception as error:
                    errors.append(error)
            if errors:
                raise errors[0]
        return result
