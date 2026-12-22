"""Static views of transitions. The decorator removes the receiver at binding."""

from __future__ import annotations

from abc import abstractmethod
from typing import (
    Any,
    Callable,
    Concatenate,
    Coroutine,
    Generic,
    ParamSpec,
    Protocol,
    TypeVar,
    overload,
)

from .base import (
    State,
    StateDescriptor,
    TransitionBoundMethod,
    TransitionDescriptor,
    TransitionMethod,
)

_Decorator = TypeVar("_Decorator", bound="Decorator")
_B = TypeVar("_B", covariant=True)
_S = TypeVar("_S")
_P = ParamSpec("_P")
_R = TypeVar("_R")
# Any matches both sync and async return types. Match None first so Any
# defaults to sync. Bounded variables preserve the actual result (including
# Any) across overloads, keeping mypy from discarding the parameter list.
_NoneResult = TypeVar("_NoneResult", bound="None")
_C = TypeVar("_C", bound=Coroutine[Any, Any, Any])
_CommitHook = TypeVar("_CommitHook", bound=Callable[[Any], object])


class _Bound(TransitionBoundMethod, Generic[_P, _R]):
    @abstractmethod
    def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> _R: ...
    @abstractmethod
    def original(self, *args: _P.args, **kwargs: _P.kwargs) -> _R: ...


class _Recovery(Protocol):
    """A durable transition invocable with no arguments, including defaults."""

    _descriptor: TransitionDescriptor

    @property
    def key(self) -> str: ...
    def __call__(self) -> object: ...


class _AsyncRecovery(Protocol):
    _descriptor: TransitionDescriptor

    async def akey(self) -> str: ...
    def __call__(self) -> object: ...


class _AsyncDurable(_Bound[_P, _C]):
    @abstractmethod
    async def akey(self) -> str: ...
    @abstractmethod
    def aretry(self, key: str, /, *args: _P.args, **kwargs: _P.kwargs) -> _C: ...
    @abstractmethod
    async def areconcile(
        self,
        key: str,
        target: Any = ...,
        *,
        via: _Recovery | _AsyncRecovery | None = ...,
    ) -> None: ...


class _Durable(_Bound[_P, _R]):
    @property
    @abstractmethod
    def key(self) -> str: ...
    @abstractmethod
    def retry(self, key: str, /, *args: _P.args, **kwargs: _P.kwargs) -> _R: ...
    @abstractmethod
    def reconcile(
        self, key: str, target: Any = ..., *, via: _Recovery | None = ...
    ) -> None: ...


class _Descriptor(Generic[_B]):
    @overload
    def __get__(self, instance: None, owner: type) -> TransitionMethod: ...
    @overload
    def __get__(self, instance: object, owner: type | None = ...) -> _B: ...
    @abstractmethod
    def __get__(
        self, instance: object, owner: type | None = ...
    ) -> TransitionMethod | _B: ...


class _FieldDescriptor(_Descriptor[_B]):
    @abstractmethod
    def commit(self, func: _CommitHook, /) -> _CommitHook: ...


# Stacking adds a rule to the same descriptor. Only the innermost decorator
# consumes a callable and binds its first argument.
_Stack = TypeVar("_Stack", bound=_Descriptor[Any])


# Mirror the sync and async overloads so durable fields are also assignable
# to bare State and FSMField annotations.
class Decorator(Protocol):
    @overload
    def __call__(self, func: _Stack, /) -> _Stack: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _NoneResult], /
    ) -> _Descriptor[_Bound[_P, _NoneResult]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _C], /
    ) -> _Descriptor[_Bound[_P, _C]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _R], /
    ) -> _Descriptor[_Bound[_P, _R]]: ...


class DurableDecorator(Protocol):
    @overload
    def __call__(self, func: _Stack, /) -> _Stack: ...

    # Python has no type for "any return type except Coroutine", so the
    # coroutine overload overlaps the general fallback.
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _NoneResult], /
    ) -> _Descriptor[_Durable[_P, _NoneResult]]: ...
    @overload
    def __call__(  # type: ignore[overload-overlap]
        self, func: Callable[Concatenate[_S, _P], _C], /
    ) -> _Descriptor[_AsyncDurable[_P, _C]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _R], /
    ) -> _Descriptor[_Durable[_P, _R]]: ...


class NamedFieldDecorator(Protocol):
    @overload
    def __call__(self, func: _Stack, /) -> _Stack: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _NoneResult], /
    ) -> _FieldDescriptor[_Bound[_P, _NoneResult]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _C], /
    ) -> _FieldDescriptor[_Bound[_P, _C]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _R], /
    ) -> _FieldDescriptor[_Bound[_P, _R]]: ...


class DurableFieldDecorator(Protocol):
    @overload
    def __call__(self, func: _Stack, /) -> _Stack: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _NoneResult], /
    ) -> _FieldDescriptor[_Durable[_P, _NoneResult]]: ...
    @overload
    def __call__(  # type: ignore[overload-overlap]
        self, func: Callable[Concatenate[_S, _P], _C], /
    ) -> _FieldDescriptor[_AsyncDurable[_P, _C]]: ...
    @overload
    def __call__(
        self, func: Callable[Concatenate[_S, _P], _R], /
    ) -> _FieldDescriptor[_Durable[_P, _R]]: ...


# Class access forwards the decorator methods to the original State.
class ClassState(StateDescriptor, State[_Decorator]): ...
