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


@dataclass(frozen=True)
class PendingWrite:
    """Transient comparison data for the application's conditional write."""

    previous: StateData
    transition: str
    phase: str


class Execution:
    """One outer call. Nested methods change the live value, not the record."""

    def __init__(self, record: StateData, transition: str):
        self.transition = transition
        self.pending: PendingWrite | None = None
        self.steps: set[str] = set()
        self.owner = get_ident()
        self.value = record.value
        self.record = record
        self.methods: list[Any] = []
        self.notifications: list[Callable[[], Any]] = []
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
        with self.lock:
            if id(obj) not in self.active:
                return None
            execution = self.active[id(obj)]
        if execution is None:
            raise RuntimeError("Cannot reenter a state getter")
        if execution.owner != get_ident():
            raise RuntimeError("Another thread is executing this state")
        return execution

    def inspect(self, obj: Any) -> tuple[Any, str | None]:
        """Return the live state and any restriction on a new outer call."""
        execution = self.current(obj)
        if execution is not None:
            # Nested calls belong to the outer invocation.
            return execution.value, None
        record = self.read(obj)
        return record.value, record.transition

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
        self.write(obj, execution, "claim", transition=execution.transition, key=key)
        return key

    def run(self, method: TransitionBoundMethod, args: Any, kwargs: Any) -> Any:
        from .base import TransitionNotAllowed, _require_sync

        obj = method._instance
        execution = self.current(obj)
        outer = execution is None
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
        try:
            wrapper = method.Wrapper(method, args, kwargs)
            wrapper.lookup()
            unfinished = execution.record.transition if outer else None
            if unfinished is not None and unfinished != execution.transition:
                raise TransitionNotAllowed(f"Unfinished transition: {unfinished}")
            wrapper.prepare()
            if unfinished is not None:
                self.claim(obj, execution)
            execution.methods.append(method._descriptor)
            try:
                result = method.original(*args, **kwargs)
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
                )
        except BaseException:
            del execution.notifications[mark:]
            execution.value = source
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
        from .base import _require_sync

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
