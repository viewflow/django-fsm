"""Base FSM declarations."""

# Copyright (c) 2017-2020, Mikhail Podgurskiy
# All Rights Reserved.

# This work is licensed under AGPL defined in file 'LICENSE' with the
# additional permissions of 'LICENSE_EXCEPTION', both part of this package.

from __future__ import annotations

import asyncio
import inspect
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Generic,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
    cast,
    overload,
)

from .persistence import Attempt, Persistence
from .this_object import ThisObject
from .utils import DEFAULT, MARKER
from .typing import (
    UserModel,
    Condition,
    StateTransitions,
    Permission,
    StateValue,
    TransitionFunction,
)

if TYPE_CHECKING:
    from typing_extensions import TypeVar as _TypeVar

    from . import transitions

    # Bare State annotations accept both modes. Subclasses keep typed calls.
    _Decorator = _TypeVar(
        "_Decorator",
        bound=transitions.Decorator,
        default=transitions.Decorator,
        covariant=True,
    )
else:
    _Decorator = TypeVar("_Decorator")

#: Bound from the predicates passed to ``State.transition`` so typed
#: conditions/permissions keep their parameter type at the registration site.
T = TypeVar("T")
_Hook = TypeVar("_Hook", bound=Callable[..., Any])


async def _await_if_needed(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _is_generator_function(func: Any) -> bool:
    return inspect.isasyncgenfunction(func) or inspect.isgeneratorfunction(func)


def _unwrap_callback(func: Any) -> Any:
    # Follow transparent decorators. A coroutine or generator wrapper
    # determines what calling it returns, even if it wraps a different kind.
    if not hasattr(func, "__wrapped__"):
        return func
    return inspect.unwrap(
        func,
        stop=lambda f: inspect.iscoroutinefunction(f) or _is_generator_function(f),
    )


def _is_async(func: Any) -> bool:
    return inspect.iscoroutinefunction(_unwrap_callback(func))


def _is_async_or_generator(func: Any) -> bool:
    """A call that returns before running the body: awaitable or generator."""
    func = _unwrap_callback(func)
    return inspect.iscoroutinefunction(func) or _is_generator_function(func)


def _reject_generator(value: Any) -> Any:
    """A generator returns before running its body, and is always true."""
    if inspect.isgenerator(value) or inspect.isasyncgen(value):
        raise TypeError("Unexpected generator. Use a plain function.")
    return value


def _require_sync(value: Any, advice: str) -> Any:
    """The single run-time check of a hook, condition or transition result."""
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise TypeError(f"Unexpected awaitable. Use {advice}.")
    return _reject_generator(value)


async def _await_checked(value: Any) -> Any:
    """Await one callback and refuse unfinished work as its result."""
    return _require_sync(await _await_if_needed(value), "a resolved result")


class TransitionNotAllowed(Exception):
    """Exception raised when a state transition is not permitted.

    Base class for :class:`NoTransition` and :class:`TransitionConditionsUnmet`.
    Catch this to handle any transition failure, or catch a subclass to
    distinguish why the transition was refused.
    """


class RecoveryRequired(TransitionNotAllowed):
    """An interrupted provider call needs an explicit recovery decision."""


class RecoveryConflict(TransitionNotAllowed):
    """The operation cannot be recovered from the supplied identity or state."""


class NoTransition(TransitionNotAllowed):
    """Raised when the current state has no transition registered for the call.

    :ivar label: human-readable label of the transition method that was called.
    :ivar state: the state the instance was in when the call was made.
    """

    def __init__(self, label: str, state: StateValue):
        self.label = label
        self.state = state
        super().__init__(f'{label} :: no transition from "{state}"')


class TransitionConditionsUnmet(TransitionNotAllowed):
    """Raised when a transition's ``conditions`` callback returned false.

    :ivar transition: the :class:`Transition` that was attempted.
    :ivar failed_condition: the first condition callable that returned false.
    :ivar unmet_message: human-readable reason from a ``State.CONDITION``
        result, or ``""`` if the condition just returned a falsy value.
    """

    def __init__(
        self,
        transition: "Transition",
        failed_condition: Condition,
        unmet_message: str = "",
    ):
        self.transition = transition
        self.failed_condition = failed_condition
        self.unmet_message = unmet_message

        condition_name = getattr(failed_condition, "__name__", repr(failed_condition))
        message = f"'{transition.label}' transition conditions have not been met: {condition_name}"
        if unmet_message:
            message = f"{message} ({unmet_message})"
        super().__init__(message)


class InvalidTargetState(TransitionNotAllowed):
    """Raised when a ``State.RETURN_VALUE``/``State.GET_STATE`` target resolves
    to a state outside its declared allowed states.

    :ivar transition: the :class:`Transition` that was attempted.
    :ivar target: the resolved (invalid) state value.
    :ivar allowed_states: the declared allowed states.
    """

    def __init__(
        self,
        transition: "Transition",
        target: StateValue,
        allowed_states: Iterable[StateValue],
    ):
        self.transition = transition
        self.target = target
        self.allowed_states = allowed_states
        super().__init__(
            f"'{transition.label}' resolved to {target!r}, which is not in the"
            f" allowed target states {list(allowed_states)!r}"
        )


class Transition:
    """
    Represents a state transition with associated conditions and permissions.
    """

    def __init__(
        self,
        func: Optional[TransitionFunction] = None,
        source: StateValue = DEFAULT,
        target: Optional[StateValue] = DEFAULT,
        label: Optional[str] = None,
        conditions: Optional[List[Condition[Any]]] = None,
        permission: Optional[Permission[Any]] = DEFAULT,
        custom: Optional[Dict[Any, Any]] = None,
        *,
        method: Optional[TransitionFunction] = None,
        on_error: Optional[StateValue] = None,
    ):  # noqa D102
        self.func: Any = func if func is not None else method
        self.on_error = on_error
        self.source = source
        self.target = target
        self._label = label
        self.permission = permission
        self.conditions = conditions if conditions else []
        self.custom = custom if custom is not None else {}

    def __repr__(self) -> str:
        return f"<Transition({self.label} {self.source} -> {self.target}) object at {id(self)}>"

    def __str__(self) -> str:
        return f"{self.label} Transition"

    def __lt__(self, other) -> bool:
        return self.label < other.label

    def __hash__(self) -> int:
        # Field metadata compares transitions by name for legacy lookup.
        return hash(self.func.__name__)

    @property
    def label(self) -> str:
        """Return the human-readable label for the transition."""
        if self._label:
            return self._label
        else:
            try:
                return self.func.label  # type: ignore
            except AttributeError:
                return self.func.__name__.title()

    @property
    def slug(self) -> str:
        """Return the slugified version of the transition function name."""
        return self.func.__name__

    def conditions_met(self, instance: object) -> bool:
        """Checks if all conditions are met for this transition."""
        return self.get_unmet_condition(instance) is None

    def get_unmet_condition(self, instance: object) -> Optional[Tuple[Condition, Any]]:
        """Return the first ``(condition, result)`` pair that fails, or ``None``.

        Conditions are evaluated in declaration order and short-circuit on
        the first falsy result, same as :meth:`conditions_met`.
        """
        for condition in self._conditions(instance):
            result = _require_sync(
                condition(instance),
                "a synchronous condition or acan_proceed()",
            )
            if not result:
                return condition, result
        return None

    async def aget_unmet_condition(
        self, instance: object
    ) -> Optional[Tuple[Condition, Any]]:
        for condition in self._conditions(instance):
            result = await _await_checked(condition(instance))
            if not result:
                return condition, result
        return None

    def _conditions(self, instance: object) -> Iterable[TransitionFunction]:
        for condition in self.conditions:
            if isinstance(condition, ThisObject):
                yield condition.resolve(type(instance))
            else:
                yield condition

    def resolve_precall_target(
        self, instance: object, args: Any, kwargs: Any
    ) -> StateValue:
        """Resolve the target before the transition method runs.

        Returns ``self.target`` unchanged for a plain target or ``DEFAULT``.
        For a ``State.GET_STATE`` target, calls its function and validates
        the result against its declared ``states`` (if any). A
        ``State.RETURN_VALUE`` target isn't resolvable here -- it is only
        known after the method returns; see :meth:`resolve_return_value_target`.
        """
        target = self.target
        if isinstance(target, State.GET_STATE):
            resolved = _require_sync(
                target.func(instance, *args, **kwargs),
                "a synchronous resolver or an async transition",
            )
            return self._check_allowed(resolved, target.states)
        return target

    def resolve_return_value_target(self, result: Any) -> StateValue:
        """Resolve a ``State.RETURN_VALUE`` target from the method's return value."""
        target = self.target
        assert isinstance(target, State.RETURN_VALUE)
        return self._check_allowed(result, target.allowed_states)

    def _check_allowed(
        self, value: StateValue, allowed_states: Iterable[StateValue]
    ) -> StateValue:
        """Return the declared state equal to value, so text becomes the enum member."""
        if not allowed_states:
            return value
        for state in allowed_states:
            if state == value:
                return state
        raise InvalidTargetState(self, value, allowed_states)

    def declared_targets(self) -> List[StateValue]:
        """Concrete states this transition can be known to lead to ahead of a call.

        A plain (or ``DEFAULT``) target is a single-element list. A
        ``State.RETURN_VALUE``/``State.GET_STATE`` target contributes its
        declared allowed states, or an empty list if left unrestricted --
        its real target is only known once resolved at call time.
        """
        target = self.target
        if isinstance(target, State.RETURN_VALUE):
            return list(target.allowed_states)
        if isinstance(target, State.GET_STATE):
            return list(target.states)
        return [target]

    def has_perm(self, instance: object, user: UserModel) -> bool:
        """Checks if the given user has permission to perform this transition."""
        return _require_sync(
            self._permission(instance, user),
            "ahas_perm() for permission alone or ahas_transition_perm() for availability",
        )

    async def ahas_perm(self, instance: object, user: UserModel) -> bool:
        return await _await_checked(self._permission(instance, user))

    def _permission(self, instance: object, user: UserModel) -> Any:
        if self.permission is DEFAULT:
            return False  # Protected by default
        if self.permission is None:
            return True  # Explicitly allowed to any
        elif callable(self.permission):
            return self.permission(instance, user)
        elif isinstance(self.permission, ThisObject):
            permission = self.permission.resolve(instance)
            return permission(user)  # type: ignore
        else:
            raise ValueError(f"Unknown permission type {type(self.permission)}")


class TransitionMethod:
    """Unbound transition method wrapper.

    Provides shortcut to enumerate all method transitions, ex::

        Review.publish.get_transitions()
    """

    do_not_call_in_templates = True

    def __init__(
        self,
        state: State,
        func: TransitionFunction,
        descriptor: TransitionDescriptor,
        owner: Type[object],
    ):
        self._state = state
        self._func = func
        self._descriptor = descriptor
        self._owner = owner

        self.__doc__ = func.__doc__

    def get_transitions(self) -> Iterable[Transition]:
        return self._descriptor.get_transitions()

    @property
    def slug(self) -> str:
        """Transition name."""
        return self._func.__name__


class TransitionBoundMethod:
    """Instance method wrapper that performs the transition."""

    do_not_call_in_templates = True

    class Wrapper:
        """Stateful helper driving one transition call, to simplify __call__ debug.

        A ``State.RETURN_VALUE`` target can only be resolved from the
        transition method's return value, so unlike a plain or
        ``State.GET_STATE`` target -- both resolved and applied up front in
        :meth:`begin` -- it is applied in :meth:`commit`, after the method
        has run.
        """

        def __init__(
            self,
            parent: "TransitionBoundMethod",
            args: Any,
            kwargs: Mapping[str, Any],
        ):
            self.parent = parent
            self.caller_args = args
            self.caller_kwargs = kwargs
            self.initial_state: StateValue
            self.target_state: StateValue
            self.transition: Transition

        def lookup(self) -> None:
            self.initial_state = self.parent._state.get(self.parent._instance)
            transition = self.parent._descriptor.get_transition(self.initial_state)

            if transition is None:
                raise NoTransition(self.parent.label, self.initial_state)

            self.transition = transition
            self.initial_class = type(self.parent._instance)

        def check(self, unmet: Optional[Tuple[Condition, Any]]) -> None:
            if unmet is not None:
                failed_condition, result = unmet
                raise TransitionConditionsUnmet(
                    self.transition, failed_condition, getattr(result, "message", "")
                )

        def apply_target(self, target: StateValue) -> None:
            self.target_state = target
            if target is not DEFAULT:
                self.parent._state._assign(self.parent._instance, target)

        def begin(self) -> None:
            self.lookup()
            self.prepare()

        def prepare(self) -> None:
            self.check(self.transition.get_unmet_condition(self.parent._instance))
            self.before_transition()
            if isinstance(self.transition.target, State.RETURN_VALUE):
                self.target_state = DEFAULT
            else:
                self.apply_target(
                    self.transition.resolve_precall_target(
                        self.parent._instance, self.caller_args, self.caller_kwargs
                    )
                )

        async def aprepare(self) -> None:
            self.check(
                await self.transition.aget_unmet_condition(self.parent._instance)
            )
            await self.aresolve_target()

        async def aresolve_target(self) -> None:
            target = self.transition.target
            if isinstance(target, State.GET_STATE):
                resolved = await _await_checked(
                    target.func(
                        self.parent._instance, *self.caller_args, **self.caller_kwargs
                    )
                )
                self.apply_target(
                    self.transition._check_allowed(resolved, target.states)
                )
            elif isinstance(target, State.RETURN_VALUE):
                self.target_state = DEFAULT
            else:
                self.apply_target(target)

        async def arun(self) -> Any:
            instance = self.parent._instance
            self.lookup()
            try:
                self.check(await self.transition.aget_unmet_condition(instance))
                await self.abefore_transition()
            except asyncio.CancelledError:
                self.restore()
                raise

            try:
                await self.aresolve_target()
                result = await self.parent.original(
                    *self.caller_args, **self.caller_kwargs
                )
                await _await_if_needed(self.finish(result))
            except BaseException as exception:
                self.restore()
                if isinstance(exception, Exception):
                    await self.aon_error(exception)
                raise

            # Receivers observe a committed transition, even if dispatch fails.
            await self.aafter_transition()
            return result

        async def abefore_transition(self) -> None:
            """Dispatch pre-transition callbacks."""

        async def aon_error(self, exception: Exception) -> None:
            """Handle a failure after successful pre-transition dispatch."""

        async def aafter_transition(self) -> None:
            """Dispatch post-transition callbacks."""

        def before_transition(self) -> None:
            """Hook after validation, before resolving or applying the target."""

        def abort(self, exception: Optional[BaseException] = None) -> None:
            self.restore()

        def restore(self) -> None:
            self.parent._state._assign(self.parent._instance, self.initial_state)

        def after_transition(self) -> None:
            """Dispatch post-transition callbacks after a successful commit."""

        def finish(self, result: Any) -> Any:
            self.resolve_result(result)
            return self.notify_success()

        def resolve_result(self, result: Any) -> None:
            if isinstance(self.transition.target, State.RETURN_VALUE):
                self.apply_target(self.transition.resolve_return_value_target(result))

        def notify_success(self) -> Any:
            return self.parent._state.transition_succeed(
                self.parent._instance,
                self.parent,
                self.initial_state,
                self.target_state,
                **self.caller_kwargs,
            )

    def __init__(
        self,
        state: State,
        func: TransitionFunction,
        descriptor: TransitionDescriptor,
        instance: object,
    ):
        self._state = state
        self._func = func
        self._descriptor = descriptor
        self._instance = instance

    def original(self, *args: Any, **kwargs: Any) -> Any:
        """Call the unwrapped class method."""
        return self._func(self._instance, *args, **kwargs)

    def _declared_transition(self) -> Optional[Transition]:
        """The transition declared for the current state, available or not."""
        return self._descriptor.get_transition(self._state.get(self._instance))

    async def _adeclared_transition(self) -> Optional[Transition]:
        value = await self._state.aget(self._instance)
        return self._descriptor.get_transition(value)

    def _current_transition(self) -> Optional[Transition]:
        persistence = self._state._persistence
        if persistence:
            value, unfinished = persistence.inspect(self._instance)
            if unfinished is not None:
                return None
            return self._descriptor.get_transition(value)
        return self._declared_transition()

    async def _acurrent_transition(self) -> Optional[Transition]:
        persistence = self._state._persistence
        if persistence:
            value, unfinished = await persistence.ainspect(self._instance)
            if unfinished is not None:
                return None
            return self._descriptor.get_transition(value)
        return self._current_transition()

    def can_proceed(self, check_conditions: bool = True) -> bool:
        """Check is transition available."""
        transition = self._current_transition()
        if transition:
            return (
                transition.conditions_met(self._instance) if check_conditions else True
            )
        return False

    def has_perm(self, user: UserModel) -> bool:
        # Permission is independent of an active operation: operators check it
        # before recovery. can_proceed() reports availability.
        transition = self._declared_transition()
        if transition:
            return transition.has_perm(self._instance, user)
        return False

    async def ahas_perm(self, user: UserModel) -> bool:
        """Check permission for the current source, even during recovery."""
        transition = await self._adeclared_transition()
        if transition:
            return await transition.ahas_perm(self._instance, user)
        return False

    def _label(self, transition: Optional[Transition]) -> str:
        if transition:
            return transition.label
        try:
            return self._func.label  # type: ignore
        except AttributeError:
            return self._func.__name__.title()

    @property
    def label(self) -> str:
        """Transition human-readable label."""
        return self._label(self._declared_transition())

    async def alabel(self) -> str:
        """Return the transition label, awaiting the state getter if needed."""
        return self._label(await self._adeclared_transition())

    @property
    def is_async(self) -> bool:
        return _is_async(self._func)

    @property
    def is_durable(self) -> bool:
        """Whether this transition belongs to a State with durable=True."""
        return self._state._persistence is not None

    async def _acall(self, *args: Any, **kwargs: Any) -> Any:
        # Identity matters even for equal model instances. Only the outermost
        # call owns the entry, so nested calls cannot release it prematurely.
        owners = self._state._owners
        key = id(self._instance)
        task = asyncio.current_task()
        wrapper = self.Wrapper(self, args, kwargs)
        if key in owners:
            if owners[key] is not task:
                raise RuntimeError("Another task is running a transition on this field")
            return await wrapper.arun()

        owners[key] = task
        try:
            return await wrapper.arun()
        finally:
            del owners[key]

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._state._persistence:
            if self.is_async:
                return self._state._persistence.arun(self, args, kwargs)
            return self._state._persistence.run(self, args, kwargs)
        if self.is_async:
            return self._acall(*args, **kwargs)
        owner = self._state._owners.get(id(self._instance))
        if owner is not None and owner is not asyncio.current_task():
            raise RuntimeError("Another task is running a transition on this field")
        wrapper = self.Wrapper(self, args, kwargs)
        wrapper.begin()
        try:
            result = self._func(self._instance, *args, **kwargs)
            _require_sync(wrapper.finish(result), "an async transition")
        except BaseException as exception:
            wrapper.abort(exception)
            raise

        wrapper.after_transition()
        return result

    def get_transitions(self) -> Iterable[Transition]:
        return self._descriptor.get_transitions()


class _DurableMethod(TransitionBoundMethod):
    """Only bound methods on a durable state expose effect operations."""

    def _run(self, attempt: Attempt, args: Any = (), kwargs: Any = None) -> Any:
        persistence = self._state._persistence
        assert persistence is not None
        return persistence.run(self, args, kwargs or {}, attempt)

    def retry(self, key: str, /, *args: Any, **kwargs: Any) -> Any:
        """Reuse the active key after the caller establishes that retry is safe."""
        return self._run(Attempt(key), args, kwargs)

    def reconcile(
        self,
        key: str,
        target: StateValue = DEFAULT,
        *,
        via: TransitionBoundMethod | None = None,
    ) -> None:
        """Commit the outcome verified by the caller or run a local alternative.

        The caller supplies any result values. The library checks that the
        key belongs to this transition without contacting the provider.
        """
        self._run(Attempt(key, reconcile=True, target=target, via=via))

    @property
    def key(self) -> str:
        """Claim one operation on first access, before sending its request."""
        persistence = self._state._persistence
        assert persistence is not None
        return persistence.key(self)


class _AsyncDurableMethod(TransitionBoundMethod):
    """Await storage before returning the operation key or a recovery result."""

    async def akey(self) -> str:
        persistence = self._state._persistence
        assert persistence is not None
        return await persistence.akey(self)

    async def aretry(self, key: str, /, *args: Any, **kwargs: Any) -> Any:
        persistence = self._state._persistence
        assert persistence is not None
        return await persistence.arun(self, args, kwargs, Attempt(key))

    async def areconcile(
        self,
        key: str,
        target: StateValue = DEFAULT,
        *,
        via: TransitionBoundMethod | None = None,
    ) -> None:
        persistence = self._state._persistence
        assert persistence is not None
        await persistence.arun(
            self, (), {}, Attempt(key, reconcile=True, target=target, via=via)
        )


def _bound_method(
    state: State, func: TransitionFunction
) -> type[TransitionBoundMethod]:
    if not state._persistence:
        return TransitionBoundMethod
    return _AsyncDurableMethod if _is_async(func) else _DurableMethod


class TransitionDescriptor:
    """Base transition definition descriptor."""

    do_not_call_in_templates = True

    def __init__(self, state: StateValue, func: TransitionFunction):  # noqa D102
        self._state = state
        self._func = func
        self._transitions: Dict[StateValue, Transition] = {}

    def __get__(
        self, instance: object, owner: Optional[Type[object]] = None
    ) -> TransitionMethod | TransitionBoundMethod:
        if instance is not None:
            bound = _bound_method(self._state, self._func)
            return bound(self._state, self._func, self, instance)
        else:
            assert owner is not None  # make mypy happy
            return TransitionMethod(self._state, self._func, self, owner)

    def add_transition(self, transition: Transition) -> None:
        self._transitions[transition.source] = transition

    def get_transitions(self) -> Iterable[Transition]:
        """List of all transitions."""
        return self._transitions.values()

    def get_transition(self, source_state: StateValue) -> Optional[Transition]:
        """Get a transition of a source_state.

        Returns None if there is no outgoing transitions.
        """
        transition = self._transitions.get(source_state, None)
        if transition is None:
            transition = self._transitions.get(State.ANY, None)
        return transition


class SuperTransitionDescriptor:
    do_not_call_in_templates = True

    def __init__(self, state: State, func: TransitionFunction):  # noqa D102
        self._state = state
        self._func = func

    def __get__(
        self, instance: object, owner: Optional[Type[object]] = None
    ) -> TransitionBoundMethod | TransitionMethod:
        if instance is not None:
            bound = _bound_method(self._state, self._func)
            return bound(
                self._state,
                self._func,
                self.get_descriptor(instance.__class__),
                instance,
            )
        else:
            assert owner is not None  # make mypy happy
            return TransitionMethod(
                self._state, self._func, self.get_descriptor(owner), owner
            )

    def get_descriptor(self, owner: Type[object]) -> TransitionDescriptor:
        """Lookup for the transition descriptor in the base classes."""
        for cls in owner.__mro__[1:]:
            if hasattr(cls, self._func.__name__):
                super_method = getattr(cls, self._func.__name__)
                if isinstance(super_method, TransitionMethod):
                    break
        else:
            raise ValueError("Base transition not found")

        return super_method._descriptor


class StateDescriptor:
    """Class-bound value for a state descriptor.

    Provides shortcut to enumerate all class transitions, ex::

        Review.state.get_transitions()
    """

    def __init__(self, state: "State", owner: type):
        self._state = state
        self._owner = owner

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._state, attr)

    def _matches_state(self, other: "State") -> bool:
        """A redeclared plain State can share its parent's instance attribute."""
        state = self._state
        if state is other:
            return True
        # Inherited methods still use the parent's descriptor. A name alone
        # cannot identify custom storage, model fields or durable operations.
        return (
            type(state) is type(other) is State
            and state._name is not None
            and state.propname == other.propname
            and state._default == other._default
            and state._persistence is other._persistence is None
            and state._getter is other._getter
            and state._setter is other._setter
        )

    def get_transitions(self) -> StateTransitions:
        propname = "__fsm_{}_transitions".format(self._state.propname)
        transitions: StateTransitions = self._owner.__dict__.get(propname, None)
        if transitions is None:
            transitions = {}

            methods = inspect.getmembers(
                self._owner, lambda attr: isinstance(attr, TransitionMethod)
            )
            transitions = {
                method: method.get_transitions()
                for _, method in methods
                if self._matches_state(method._state)
            }
            setattr(self._owner, propname, transitions)

        return transitions

    def get_outgoing_transitions(self, state: StateValue) -> List[Transition]:
        # Use the same source precedence as a direct call, including the
        # model field's "+" fallback when there is no exact match.
        return [
            transition
            for method in self.get_transitions()
            if (transition := method._descriptor.get_transition(state)) is not None
            if transition.source is not State.ANY
            or state not in transition.declared_targets()
        ]

    def get_available_transitions(self, flow, state: StateValue, user):
        unfinished = None
        if self._state._persistence:
            _, unfinished = self._state._persistence.inspect(flow)
        return [
            transition
            for transition in self.get_outgoing_transitions(state)
            if unfinished is None
            if transition.conditions_met(flow)
            if transition.has_perm(flow, user)
        ]


class State(Generic[_Decorator]):
    """State slot field.

    With ``durable=True``, the setter receives the previous and current
    StateData snapshots and the transition name for each conditional write.
    """

    ANY = MARKER("ANY")

    @overload
    def __init__(
        self: State[transitions.DurableDecorator],
        states: Any,
        default: StateValue = None,
        *,
        durable: Literal[True],
    ) -> None: ...

    @overload
    def __init__(
        self: State[transitions.Decorator],
        states: Any,
        default: StateValue = None,
        *,
        durable: bool = False,
    ) -> None: ...

    def __init__(
        self, states: Any, default: StateValue = None, *, durable: bool = False
    ):
        self._owners: Dict[int, Optional[asyncio.Task]] = {}
        self._persistence = Persistence(self) if durable else None
        self._default = default
        self._setter: Callable[..., Any] | None = None
        self._getter: Callable[..., Any] | None = None
        self._on_success: Callable[..., Any] | None = None
        self._name: Optional[str] = None

    def __set_name__(self, owner: Type[object], name: str) -> None:
        self._name = name

    @overload
    def __get__(
        self, instance: None, owner: type
    ) -> transitions.ClassState[_Decorator]: ...

    @overload
    def __get__(self, instance: object, owner: type | None = None) -> Any: ...

    def __get__(self, instance: object, owner: Optional[Type[object]] = None) -> Any:
        if instance is not None:
            return self.get(instance)
        assert owner is not None  # make mypy happy
        return StateDescriptor(self, owner)

    def __set__(self, instance: object, value: StateValue) -> None:
        raise AttributeError("Direct state modification is not allowed")

    def get(self, instance: object) -> Any:
        """Get the state from the underline class instance."""
        if self._persistence:
            return self._persistence.inspect(instance)[0]
        if self._getter:
            value = _require_sync(self._getter(instance), "a synchronous state getter")
            if self._default is not None:
                return self._default if value is None or value == "" else value
            else:
                return value
        return getattr(instance, self.propname, self._default)

    async def aget(self, instance: object) -> Any:
        """Read a durable snapshot, or the owning transition's live target."""
        if self._persistence:
            return (await self._persistence.ainspect(instance))[0]
        return self.get(instance)

    def set(self, instance: object, value: StateValue) -> None:
        """Get the state of the underline class instance."""
        if self._persistence:
            # Only transitions change it. Writing the current value back is
            # allowed, as admin does on creation.
            current, unfinished = self._persistence.inspect(instance)
            if unfinished is not None:
                raise RecoveryRequired(
                    f"Resolve the active operation {unfinished.transition} first"
                )
            if value != current:
                raise TransitionNotAllowed(
                    "Change a durable state through a transition"
                )
            return
        if self._setter:
            _require_sync(self._setter(instance, value), "a synchronous state setter")
        else:
            setattr(instance, self.propname, value)

    def _assign(self, instance: object, value: StateValue) -> None:
        """Apply a transition target or restore the source."""
        if not self._persistence:
            self.set(instance, value)
            return
        execution = self._persistence.current(instance)
        if execution is None:
            raise RuntimeError("A durable state changes only inside a transition")
        execution.value = value

    def _check_callback(self, func: Any, role: str) -> None:
        if self._persistence and _is_generator_function(_unwrap_callback(func)):
            raise TypeError(f"A durable {role} cannot be a generator")

    def _check_transition_hooks(self, conditions: Any, target: Any) -> None:
        if not self._persistence:
            return
        for condition in conditions or ():
            if not isinstance(condition, ThisObject):
                self._check_callback(condition, "condition")
        if isinstance(target, State.GET_STATE):
            self._check_callback(target.func, "target resolver")

    def transition_succeed(
        self,
        instance: object,
        descriptor: TransitionBoundMethod,
        source: State,
        target: State,
        /,
        **kwargs: Any,
    ) -> Any:
        # Positional-only: caller keyword arguments such as source= or
        # target= must not collide after the state is already committed.
        if self._on_success:
            return self._on_success(instance, descriptor, source, target, **kwargs)
        return None

    @property
    def propname(self) -> str:
        """State storage attribute."""
        return "__fsm_{}".format(self._name)

    def transition(
        self,
        source: StateValue,
        target: Optional[StateValue] = DEFAULT,
        label: Optional[str] = None,
        conditions: Optional[List[Condition[T]]] = None,
        permission: Optional[Permission[T]] = DEFAULT,
        custom: Optional[Dict[Any, Any]] = None,
    ) -> _Decorator:
        """Decorator to mark a method as a state transition."""
        if target is None:
            raise ValueError(
                "target=None is ambiguous with 'no target'. Omit the target"
                " argument entirely for a transition that doesn't change state."
            )

        if conditions is not None:
            # Check and keep the same conditions, even if given as an iterator.
            conditions = list(conditions)
        self._check_transition_hooks(conditions, target)

        def _wrapper(func: Any) -> Any:
            if isinstance(func, TransitionDescriptor):
                if func._state is not self:
                    raise ValueError("Stacked transitions must use the same State")
                descriptor = func
            else:
                self._check_callback(func, "transition")
                descriptor = TransitionDescriptor(self, func)

            source_list = source
            if not isinstance(source, (list, tuple, set)):
                source_list = [source]

            for src in source_list:
                transition = Transition(
                    func=descriptor._func,
                    source=src,
                    target=target,
                    label=label,
                    conditions=conditions,
                    permission=permission,
                    custom=custom,
                )
                descriptor.add_transition(transition)

            return descriptor

        return cast("_Decorator", _wrapper)

    def super(self) -> _Decorator:
        def _wrapper(func: Any) -> Any:
            self._check_callback(func, "transition")
            return SuperTransitionDescriptor(self, func)

        return cast("_Decorator", _wrapper)

    def setter(self) -> Callable[[_Hook], _Hook]:
        """Register a scalar setter or a durable (previous, current, transition) setter."""

        def _wrapper(func: _Hook) -> _Hook:
            self._check_callback(func, "setter")
            self._setter = func
            return func

        return _wrapper

    def getter(self) -> Callable[[_Hook], _Hook]:
        def _wrapper(func: _Hook) -> _Hook:
            self._check_callback(func, "getter")
            self._getter = func
            return func

        return _wrapper

    def on_success(self) -> Callable[[_Hook], _Hook]:
        def _wrapper(func: _Hook) -> _Hook:
            # The hook runs after the commit. Reject it before any operation.
            self._check_callback(func, "success hook")
            self._on_success = func
            return func

        return _wrapper

    class CONDITION:
        """Boolean-like object to return value accompanied with a message from fsm conditions."""

        def __init__(self, is_true: bool, unmet: str = ""):
            self.is_true = is_true
            self.unmet = unmet

        @property
        def message(self) -> str:
            return self.unmet if not self.is_true else ""

        def __bool__(self) -> bool:
            return self.is_true

    class RETURN_VALUE:
        """``target=State.RETURN_VALUE(*allowed_states)`` -- the transition
        target is the method's own return value, resolved only after it
        successfully returns (side effects in the method body already
        happened by then; there's no way to know the target any sooner).

        ``allowed_states``, if given, restricts and documents the possible
        targets: :func:`~django_fsm.chart` draws an edge for each, and a
        return value outside the set raises :class:`InvalidTargetState`
        instead of silently landing on an undeclared state. Omit it to allow
        any return value.
        """

        def __init__(self, *allowed_states: StateValue):
            self.allowed_states = allowed_states

        def __repr__(self) -> str:
            return f"RETURN_VALUE{self.allowed_states!r}"

    class GET_STATE:
        """``target=State.GET_STATE(func, states=[...])`` -- the transition
        target is computed by ``func(instance, *args, **kwargs)`` from the
        call's own arguments, resolved *before* the transition method runs
        -- so, unlike ``State.RETURN_VALUE``, the method body already
        observes the new state, and nothing runs if the computed target
        turns out invalid.

        ``states``, if given, restricts and documents the possible targets:
        :func:`~django_fsm.chart` draws an edge for each, and a computed
        target outside the set raises :class:`InvalidTargetState`. Omit it
        to allow any target ``func`` returns.
        """

        def __init__(
            self,
            func: TransitionFunction,
            states: Optional[List[StateValue]] = None,
        ):
            self.func = func
            self.states = states if states is not None else []

        def __repr__(self) -> str:
            name = getattr(self.func, "__name__", repr(self.func))
            return f"GET_STATE({name})"


RETURN_VALUE = State.RETURN_VALUE
GET_STATE = State.GET_STATE


def can_proceed(
    bound_method: TransitionBoundMethod, check_conditions: bool = True
) -> bool:
    """Check the source state and, optionally, the transition's conditions."""
    return bound_method.can_proceed(check_conditions=check_conditions)


def has_transition_perm(bound_method: TransitionBoundMethod, user: Any) -> bool:
    """Check the source state, conditions and the user's permission."""
    return bound_method.can_proceed() and bound_method.has_perm(user)


async def acan_proceed(
    bound_method: TransitionBoundMethod, check_conditions: bool = True
) -> bool:
    """Check the source and optionally await conditions in declaration order."""
    transition = await bound_method._acurrent_transition()
    if transition is None:
        return False
    if not check_conditions:
        return True
    return await transition.aget_unmet_condition(bound_method._instance) is None


async def ahas_transition_perm(bound_method: TransitionBoundMethod, user: Any) -> bool:
    """Check the source, conditions and permission, awaiting async predicates."""
    instance = bound_method._instance
    transition = await bound_method._acurrent_transition()
    if transition is None:
        return False
    if await transition.aget_unmet_condition(instance) is not None:
        return False
    return await transition.ahas_perm(instance, user)
