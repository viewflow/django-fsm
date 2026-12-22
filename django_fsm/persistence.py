"""Conditional claims and completion for durable state fields."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, replace
from inspect import CORO_CREATED, getcoroutinestate, isawaitable, iscoroutine
from threading import Lock, get_ident
from typing import Any, Callable, Iterator, TYPE_CHECKING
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


def _task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # No event loop in a synchronous worker.
        return None


class Execution:
    """Reserve an instance before loading, then share its live target locally."""

    def __init__(self, method: TransitionBoundMethod):
        self.transition = method._func.__name__
        self.wrapper: TransitionBoundMethod.Wrapper
        self.owner = get_ident()
        self.task = _task()
        self.asynchronous = method.is_async
        self.storage_thread: int | None = None
        self.writer: asyncio.Task[Any] | None = None
        self.loading = True
        self.value: Any
        self.record: StateData
        self.depth = 0
        self.resolving = False
        # Conditions and target resolvers run while preparing a transition.
        self.preparing = False
        # reconcile cannot replay nested state changes, so an execution
        # either claims an external effect or runs nested transitions.
        self.nested = False
        self.notifications: list[Callable[[], Any]] = []
        self.writing = self.failed = self.claimed = False

    def load(self, record: StateData) -> None:
        self.value = record.value
        self.record = record
        self.loading = False

    def resolve(
        self,
        wrapper: TransitionBoundMethod.Wrapper,
        result: Any,
        attempt: Attempt | None,
    ) -> None:
        from .base import RecoveryConflict

        if attempt and not attempt.reconcile and not self.claimed:
            raise RecoveryConflict("Retry did not use the original operation key")
        wrapper.resolve_result(result)


async def _settle_write(
    writer: asyncio.Future[None], cancelled: asyncio.CancelledError | None = None
) -> asyncio.CancelledError | None:
    """Observe the write outcome even if the caller is cancelled repeatedly."""
    # Cancelling wait() leaves its input tasks running. Retrieve the setter
    # result exactly once, including a conflict concurrent with cancellation.
    while not writer.done():
        try:
            await asyncio.wait({writer})
        except asyncio.CancelledError as exc:
            cancelled = exc
    try:
        writer.result()
    except Exception as error:
        if cancelled is not None:
            raise cancelled from error
        raise
    return cancelled


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State):
        self.state = state
        self.active: dict[int, Execution] = {}
        self.lock = Lock()

    def current(self, obj: Any) -> Execution | None:
        with self.lock:
            execution = self.active.get(id(obj))
        if execution is None:
            return None
        if execution.owner != get_ident():
            # A synchronous adapter can inspect state during routing and
            # writes. Never extend this access to tasks on the storage thread.
            if execution.storage_thread == get_ident() and _task() is None:
                return execution
            raise RuntimeError("Another thread is executing this state")
        task = _task()
        if task is not execution.task and (
            task is None or task is not execution.writer
        ):
            raise RuntimeError("Another task is executing this state")
        if execution.loading:
            raise RuntimeError("Cannot reenter a state getter")
        return execution

    def release(self, obj: Any, execution: Execution) -> None:
        # A commit callback may already have started another execution.
        with self.lock:
            if self.active.get(id(obj)) is execution:
                del self.active[id(obj)]

    def inspect(self, obj: Any) -> tuple[Any, StateData | None]:
        execution = self.current(obj)
        if execution:
            return execution.value, None
        record = self.read(obj)
        return record.value, record if record.transition is not None else None

    async def ainspect(self, obj: Any) -> tuple[Any, StateData | None]:
        execution = self.current(obj)
        if execution:
            return execution.value, None
        record = await self.aread(obj)
        return record.value, record if record.transition is not None else None

    def _get(self, obj: Any) -> Any:
        getter = self.state._getter
        return getter(obj) if getter else getattr(obj, self.state.propname, None)

    def read(self, obj: Any) -> StateData:
        from .base import _require_sync

        name = self.state._name or "state"
        return self._record(
            _require_sync(
                self._get(obj), f"await {type(obj).__name__}.{name}.aget(obj)"
            )
        )

    async def aread(self, obj: Any) -> StateData:
        from .base import _await_checked

        return self._record(await _await_checked(self._get(obj)))

    def _record(self, record: Any) -> StateData:
        if record is None:
            return StateData(value=self.state._default)
        if not isinstance(record, StateData):
            raise TypeError("State getter must return the configured StateData type")
        record.validate()
        return record

    @contextmanager
    def _write(self, obj: Any, execution: Execution, **changes: Any) -> Iterator[Any]:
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
            yield setter(obj, previous, proposed, execution.transition)
            if self.state._getter is None:
                setattr(obj, self.state.propname, proposed)
        except BaseException:
            execution.failed = True
            raise
        finally:
            execution.writing = False
        execution.record = proposed

    def write(self, obj: Any, execution: Execution, **changes: Any) -> None:
        from .base import _require_sync

        with self._write(obj, execution, **changes) as result:
            _require_sync(result, "a synchronous state setter")

    async def awrite(self, obj: Any, execution: Execution, **changes: Any) -> None:
        from .base import _await_checked, _require_sync

        async def save() -> None:
            # Only the setter itself may inspect the live target while writing.
            execution.writer = asyncio.current_task()
            try:
                await _await_checked(result)
            finally:
                execution.writer = None

        with self._write(obj, execution, **changes) as result:
            if not isawaitable(result):
                _require_sync(result, "a state setter")
                return
            # Cancellation of the caller cannot tell us whether the write
            # committed. Keep ownership through repeated cancels and publish
            # a successful snapshot before propagating cancellation.
            try:
                cancelled = await _settle_write(asyncio.create_task(save()))
            except asyncio.CancelledError:
                # Shutdown can cancel save() before it first awaits the setter.
                if iscoroutine(result) and getcoroutinestate(result) == CORO_CREATED:
                    result.close()
                raise
        if cancelled is not None:
            execution.failed = True
            raise cancelled

    def _claim(self, method: TransitionBoundMethod) -> Execution:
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
        return run

    def key(self, method: TransitionBoundMethod) -> str:
        run = self._claim(method)
        if not run.claimed:
            self.write(
                method._instance,
                run,
                key=run.record.key or uuid4().hex,
                transition=run.transition,
            )
            run.claimed = True
        assert run.record.key
        return run.record.key

    async def akey(self, method: TransitionBoundMethod) -> str:
        run = self._claim(method)
        if not run.claimed:
            await self.awrite(
                method._instance,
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

    @contextmanager
    def _execution(
        self,
        method: TransitionBoundMethod,
        attempt: Attempt | None,
        expected: StateData | None = None,
    ) -> Iterator[Execution]:
        from .base import RecoveryConflict, TransitionNotAllowed, _is_async

        if self.state._setter is None:
            raise TypeError("A durable State requires a setter")
        obj = method._instance
        execution = self.current(obj)
        if execution is None:
            if not method.is_async and any(
                _is_async(hook)
                for hook in (
                    self.state._getter,
                    self.state._setter,
                    self.state._on_success,
                )
                if hook is not None
            ):
                raise TypeError("Async state hooks require an async transition")
            execution = Execution(method)
            with self.lock:
                if id(obj) in self.active:
                    raise RuntimeError("Concurrent transition on the same instance")
                self.active[id(obj)] = execution
            try:
                yield execution
            finally:
                self.release(obj, execution)
            return

        if expected is not None:
            raise ConcurrentTransition("A submitted transition cannot be nested")
        if attempt:
            raise TransitionNotAllowed("Only outer transitions can recover")
        if execution.preparing:
            raise TransitionNotAllowed(
                "Conditions and target resolvers cannot run transitions"
            )
        if not execution.depth or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")
        if execution.claimed:
            raise TransitionNotAllowed(
                "A transition with an external effect cannot run nested transitions"
            )
        if execution.resolving and method._func.__name__ == execution.record.transition:
            raise RecoveryConflict("Cannot reenter the interrupted transition")
        execution.nested = True
        yield execution

    @contextmanager
    def _transition(
        self,
        execution: Execution,
        method: TransitionBoundMethod,
        args: Any,
        kwargs: Any,
        attempt: Attempt | None,
    ) -> Iterator[TransitionBoundMethod.Wrapper | None]:
        """Share admission, recovery, target checks and nested rollback."""
        from .base import RecoveryConflict, RecoveryRequired, TransitionNotAllowed

        record = execution.record
        if attempt:
            if (record.key, record.transition) != (attempt.key, execution.transition):
                raise RecoveryConflict("Unknown operation or transition")
            self._validate_via(method, attempt)
            if attempt.via is not None:
                if not execution.asynchronous and attempt.via.is_async:
                    raise TypeError(
                        "reconcile() requires a synchronous transition for via"
                    )
                execution.resolving = True
                method = attempt.via
                execution.transition = method._func.__name__

        wrapper = method.Wrapper(method, args, kwargs)
        if not execution.depth:
            execution.wrapper = wrapper
        wrapper.lookup()
        if not execution.depth and record.transition and not attempt:
            if record.transition != execution.transition:
                raise TransitionNotAllowed(
                    f"Unfinished transition: {record.transition}"
                )
            raise RecoveryRequired("Verify the outcome before retrying")

        source = execution.value
        mark = len(execution.notifications)
        execution.depth += 1
        try:
            if attempt and attempt.reconcile and attempt.via is None:
                self._reconcile(wrapper, attempt)
                yield None
            else:
                execution.preparing = True
                yield wrapper
            execution.notifications.append(wrapper.notify_success)
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
            raise
        finally:
            execution.preparing = False
            execution.depth -= 1

    def run(
        self,
        method: TransitionBoundMethod,
        args: Any,
        kwargs: Any,
        attempt: Attempt | None = None,
        *,
        expected: StateData | None = None,
    ) -> Any:
        from .base import TransitionConditionsUnmet, _require_sync

        obj = method._instance
        result = None
        with self._execution(method, attempt, expected) as execution:
            if execution.loading:
                record = self.read(obj)
                if expected is not None and record != expected:
                    raise ConcurrentTransition("Durable state changed before execution")
                execution.load(record)
            with self._transition(execution, method, args, kwargs, attempt) as wrapper:
                if wrapper is not None:
                    try:
                        wrapper.prepare()
                    except TransitionConditionsUnmet as exc:
                        if expected is None:
                            raise
                        raise ConcurrentTransition(
                            "Transition conditions changed"
                        ) from exc
                    execution.preparing = False
                    result = _require_sync(
                        wrapper.parent.original(*args, **kwargs),
                        "a synchronous transition",
                    )
                    execution.resolve(wrapper, result, attempt)
            if execution.depth:
                return result
            self.write(obj, execution, value=execution.value, key=None, transition=None)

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

    async def arun(
        self,
        method: TransitionBoundMethod,
        args: Any,
        kwargs: Any,
        attempt: Attempt | None = None,
    ) -> Any:
        from .base import _await_checked

        obj = method._instance
        result = None
        with self._execution(method, attempt) as execution:
            if execution.loading:
                execution.load(await self.aread(obj))
            with self._transition(execution, method, args, kwargs, attempt) as wrapper:
                if wrapper is not None:
                    await wrapper.aprepare()
                    execution.preparing = False
                    result = await _await_checked(
                        wrapper.parent.original(*args, **kwargs)
                    )
                    execution.resolve(wrapper, result, attempt)
            if execution.depth:
                return result
            await self.awrite(
                obj, execution, value=execution.value, key=None, transition=None
            )

        errors = []
        for notify in execution.notifications:
            try:
                await _await_checked(notify())
            except Exception as error:
                errors.append(error)
        if errors:
            raise errors[0]
        return result
