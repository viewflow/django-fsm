"""Synchronous execution records for opt-in standalone state fields."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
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

    @property
    def expected_version(self) -> int:
        """Version to match when persisting this proposed write."""
        return self.version - 1


class Execution:
    """One outer call. Nested methods change the live value, not the record."""

    def __init__(self, record: StateData):
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.methods: list[Any] = []
        self.writing = False
        self.failed = False


class Persistence:
    """Coordinate the record exposed by the ordinary State getter and setter."""

    def __init__(self, state: State, record_type: type[StateData]):
        self.state = state
        self.record_type = record_type
        self.callback: Callable[..., Any] | None = None
        self.active: dict[int, Execution | None] = {}
        self.lock = Lock()

    def current(self, obj: Any) -> Execution | None:
        try:
            execution = self.active[id(obj)]
        except KeyError:
            return None
        if execution is None:
            raise RuntimeError("Cannot reenter a state getter")
        if execution.owner != get_ident():
            raise RuntimeError("Another thread is executing this state")
        return execution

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
        if (
            (record.transition is None) != (record.key is None)
            or (record.checkpoints and record.key is None)
            or record.key == ""
        ):
            raise ValueError("Incomplete StateData execution identity")
        return record

    def write(self, obj: Any, execution: Execution, **changes: Any) -> None:
        from .base import _require_sync

        if execution.failed or execution.writing:
            raise RuntimeError("Cannot persist after a failed or reentrant write")
        previous = execution.record
        proposed = replace(previous, version=previous.version + 1, **changes)
        execution.writing = True
        try:
            self.state._store(obj, proposed)
            if self.callback:
                _require_sync(self.callback(obj), "a synchronous persist hook")
        except BaseException:
            execution.failed = True
            self.state._store(obj, previous)
            raise
        finally:
            execution.writing = False
        execution.record = proposed

    def run(self, method: TransitionBoundMethod, args: Any, kwargs: Any) -> Any:
        from .base import TransitionNotAllowed

        obj = method._instance
        execution = self.current(obj)
        outer = execution is None
        if execution is None:
            with self.lock:
                if id(obj) in self.active:
                    raise RuntimeError("Concurrent transition on the same instance")
                self.active[id(obj)] = None
            try:
                execution = Execution(self.read(obj))
                self.active[id(obj)] = execution
            except BaseException:
                del self.active[id(obj)]
                raise
        elif not execution.methods or execution.writing or execution.failed:
            raise RuntimeError("Cannot nest a transition outside the active method")

        source = execution.value
        try:
            wrapper = method.Wrapper(method, args, kwargs)
            wrapper.begin()
            if outer:
                record = execution.record
                name = method._func.__name__
                if record.transition is not None and record.transition != name:
                    raise TransitionNotAllowed(
                        f"Unfinished transition: {record.transition}"
                    )
                self.write(
                    obj, execution, transition=name, key=record.key or uuid4().hex
                )
            execution.methods.append(method._descriptor)
            try:
                result = method.original(*args, **kwargs)
                wrapper.commit(result)
            finally:
                execution.methods.pop()
            if outer:
                self.write(
                    obj,
                    execution,
                    value=execution.value,
                    transition=None,
                    key=None,
                    checkpoints={},
                )
            return result
        except BaseException:
            execution.value = source
            raise
        finally:
            if outer:
                del self.active[id(obj)]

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
        from .base import _require_sync

        if not isinstance(name, str) or not name:
            raise ValueError("A step needs a nonempty name")
        saved = execution.record.checkpoints
        if name in saved:
            return saved[name]
        result = _require_sync(fn(*args, **kwargs), "a synchronous step")
        self.write(
            obj, execution, checkpoints={**execution.record.checkpoints, name: result}
        )
        return result
