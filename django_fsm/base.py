"""Base FSM declarations."""

# Copyright (c) 2017-2020, Mikhail Podgurskiy
# All Rights Reserved.

# This work is licensed under AGPL defined in file 'LICENSE' with the
# additional permissions of 'LICENSE_EXCEPTION', both part of this package.

from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from typing import Any, Dict, Mapping, Iterable, List, Optional, Tuple, Type, TypeVar
from .persistence import (
    Execution,
    PendingWrite,
    Persistence,
    StateData,
    Recovery,
    Attempt,
)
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

#: Bound from the predicates passed to ``State.transition`` so typed
#: conditions/permissions keep their parameter type at the registration site.
T = TypeVar("T")


async def _await_if_needed(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _require_sync(value: Any, advice: str) -> Any:
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise TypeError(f"Unexpected awaitable. Use {advice}.")
    return value


class TransitionNotAllowed(Exception):
    """Exception raised when a state transition is not permitted.

    Base class for :class:`NoTransition` and :class:`TransitionConditionsUnmet`.
    Catch this to handle any transition failure, or catch a subclass to
    distinguish why the transition was refused.
    """


class RecoveryRequired(TransitionNotAllowed):
    """An interrupted provider call needs an explicit recovery decision."""


class RecoveryConflict(TransitionNotAllowed):
    """The supplied operation identity or input differs from the saved one."""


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
        conditions: Optional[List[Condition]] = None,
        permission: Optional[Permission] = DEFAULT,
        custom: Optional[Dict] = None,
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
            result = _require_sync(condition(instance), "acan_proceed()")
            if not result:
                return condition, result
        return None

    async def aget_unmet_condition(
        self, instance: object
    ) -> Optional[Tuple[Condition, Any]]:
        for condition in self._conditions(instance):
            result = await _await_if_needed(condition(instance))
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
                target.func(instance, *args, **kwargs), "an async transition"
            )
            self._check_allowed(resolved, target.states)
            return resolved
        return target

    def resolve_return_value_target(self, result: Any) -> StateValue:
        """Resolve a ``State.RETURN_VALUE`` target from the method's return value."""
        target = self.target
        assert isinstance(target, State.RETURN_VALUE)
        self._check_allowed(result, target.allowed_states)
        return result

    def _check_allowed(
        self, value: StateValue, allowed_states: Iterable[StateValue]
    ) -> None:
        if allowed_states and value not in allowed_states:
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
        return _require_sync(self._permission(instance, user), "ahas_transition_perm()")

    async def ahas_perm(self, instance: object, user: UserModel) -> bool:
        return await _await_if_needed(self._permission(instance, user))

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
                self.parent._state.set(self.parent._instance, target)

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
                target = self.transition.target
                if isinstance(target, State.GET_STATE):
                    resolved = await _await_if_needed(
                        target.func(instance, *self.caller_args, **self.caller_kwargs)
                    )
                    self.transition._check_allowed(resolved, target.states)
                    self.apply_target(resolved)
                elif not isinstance(target, State.RETURN_VALUE):
                    self.apply_target(target)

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
            self.parent._state.set(self.parent._instance, self.initial_state)

        def commit(self, result: Any) -> None:
            _require_sync(self.finish(result), "an async transition")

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

    def _execution(self) -> tuple[Persistence, Execution]:
        persistence = self._state._persistence
        if persistence:
            execution = persistence.current(self._instance)
            if (
                execution
                and self._descriptor in execution.methods
                and not execution.writing
                and not execution.failed
            ):
                return persistence, execution
        raise RuntimeError("No active persistent transition for this method")

    @property
    def key(self) -> str:
        """Idempotency key of the current outer invocation."""
        persistence, execution = self._execution()
        return execution.record.key or persistence.claim(self._instance, execution)

    @property
    def payload(self) -> dict[str, Any]:
        """Return an isolated copy of the inputs bound to this execution."""
        _, execution = self._execution()
        return execution.payload()

    def retry(self, key: str, /, *args: Any, **kwargs: Any) -> Any:
        """Retry only after confirming safe deduplication or definite absence."""
        persistence = self._state._persistence
        if not persistence or not self._descriptor.recovery:
            raise TypeError("retry requires a payload and result declaration")
        return persistence.run(self, args, kwargs, Attempt(key))

    def defer(self, key: str) -> None:
        """Mark an unresolved call for manual review without releasing its key."""
        persistence = self._state._persistence
        if not persistence or not self._descriptor.recovery:
            raise TypeError("defer requires a payload and result declaration")
        persistence.run(self, (), {}, Attempt(key, defer=True))

    def reconcile(self, key: str, result: Any) -> Any:
        """Finish with a verified result without calling the transition body."""
        persistence = self._state._persistence
        if not persistence or not self._descriptor.recovery:
            raise TypeError("reconcile requires a payload and result declaration")
        return persistence.run(self, (), {}, Attempt(key, result))

    def reconcile_step(self, key: str, name: str, result: Any) -> None:
        """Checkpoint verified evidence for one outstanding planned effect."""
        persistence = self._state._persistence
        recovery = self._descriptor.recovery
        if not persistence or not recovery or not recovery.steps:
            raise TypeError("reconcile_step requires declared steps")
        if not isinstance(name, str) or not name:
            raise ValueError("A step needs a nonempty name")
        persistence.run(self, (), {}, Attempt(key, result, name))

    def step(self, name: str, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        """Return an existing named result or execute and checkpoint the call."""
        persistence, execution = self._execution()
        return persistence.step(self._instance, execution, name, fn, *args, **kwargs)

    def _current_transition(self) -> Optional[Transition]:
        persistence = self._state._persistence
        if persistence:
            value, unfinished = persistence.inspect(self._instance)
            if unfinished is not None and not unfinished.allows_resume(
                self._func.__name__
            ):
                return None
            return self._descriptor.get_transition(value)
        return self._descriptor.get_transition(self._state.get(self._instance))

    def can_proceed(self, check_conditions: bool = True) -> bool:
        """Check is transition available."""
        transition = self._current_transition()
        if transition:
            return (
                transition.conditions_met(self._instance) if check_conditions else True
            )
        return False

    def has_perm(self, user: UserModel) -> bool:
        transition = self._current_transition()
        if transition:
            return transition.has_perm(self._instance, user)
        return False

    @property
    def label(self) -> str:
        """Transition human-readable label."""
        transition = self._current_transition()
        if transition:
            return transition.label
        else:
            try:
                return self._func.label  # type: ignore
            except AttributeError:
                return self._func.__name__.title()

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self._func)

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
                raise TypeError("StateData requires synchronous transitions")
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
        except BaseException as exception:
            wrapper.abort(exception)
            raise
        else:
            wrapper.commit(result)
            return result

    def get_transitions(self) -> Iterable[Transition]:
        return self._descriptor.get_transitions()


class TransitionDescriptor:
    """Base transition definition descriptor."""

    do_not_call_in_templates = True

    def __init__(self, state: StateValue, func: TransitionFunction):  # noqa D102
        self._state = state
        self._func = func
        self.recovery: Recovery | None = None
        self._transitions: Dict[StateValue, Transition] = {}

    def __get__(
        self, instance: object, owner: Optional[Type[object]] = None
    ) -> TransitionMethod | TransitionBoundMethod:
        if instance is not None:
            return TransitionBoundMethod(self._state, self._func, self, instance)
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
            return TransitionBoundMethod(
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

    def get_transitions(self) -> StateTransitions:
        propname = "__fsm_{}_transitions".format(self._state.propname)
        transitions: StateTransitions = self._owner.__dict__.get(propname, None)
        if transitions is None:
            transitions = {}

            methods = inspect.getmembers(
                self._owner, lambda attr: isinstance(attr, TransitionMethod)
            )
            transitions = {method: method.get_transitions() for _, method in methods}
            setattr(self._owner, propname, transitions)

        return transitions

    def get_outgoing_transitions(self, state: State) -> List[Transition]:
        return [
            transition
            for transitions in self.get_transitions().values()
            for transition in transitions
            if transition.source == state
            or (
                transition.source == State.ANY
                and state not in transition.declared_targets()
            )
        ]

    def get_available_transitions(self, flow, state: State, user):
        unfinished = None
        if self._state._persistence:
            _, unfinished = self._state._persistence.inspect(flow)
        return [
            transition
            for transition in self.get_outgoing_transitions(state)
            if unfinished is None or unfinished.allows_resume(transition.slug)
            if transition.conditions_met(flow)
            if transition.has_perm(flow, user)
        ]


class State:
    """State slot field."""

    ANY = MARKER("ANY")

    def __init__(self, states: Any, default: StateValue = None):
        self._owners: Dict[int, Optional[asyncio.Task]] = {}
        self._persistence = (
            Persistence(self, states)
            if isinstance(states, type) and issubclass(states, StateData)
            else None
        )
        self._default = default
        self._setter = None
        self._getter = None
        self._on_success = None
        self._name: Optional[str] = None

    def __set_name__(self, owner: Type[object], name: str) -> None:
        self._name = name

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

    def set(self, instance: object, value: StateValue) -> None:
        """Get the state of the underline class instance."""
        if self._persistence:
            execution = self._persistence.current(instance)
            if execution:
                execution.value = value
                return
            value = replace(self._persistence.read(instance), value=value)
        self._store(instance, value)

    def _store(self, instance: object, value: Any) -> None:
        if self._setter:
            _require_sync(self._setter(instance, value), "a synchronous state setter")
        else:
            setattr(instance, self.propname, value)

    def transition_succeed(
        self,
        instance: object,
        descriptor: TransitionBoundMethod,
        source: State,
        target: State,
        **kwargs: Any,
    ) -> Any:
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
        custom: Optional[Dict] = None,
        *,
        payload: tuple[str, ...] | None = None,
        result: str | None = None,
        steps: tuple[str, ...] | None = None,
        revision: int | None = None,
    ) -> Any:
        """Declare a transition. Bump revision when planned effects or schemas change."""
        if steps is not None or revision is not None:
            if (
                not isinstance(steps, tuple)
                or not steps
                or any(not isinstance(step, str) or not step for step in steps)
                or len(set(steps)) != len(steps)
                or type(revision) is not int
                or revision < 1
                or payload is None
                or result is None
            ):
                raise ValueError(
                    "Planned steps need unique names, a positive revision, payload and result"
                )
        if target is None:
            raise ValueError(
                "target=None is ambiguous with 'no target'. Omit the target"
                " argument entirely for a transition that doesn't change state."
            )

        def _wrapper(func: Any) -> Any:
            if isinstance(func, TransitionDescriptor):
                descriptor = func
            else:
                descriptor = TransitionDescriptor(self, func)

            if descriptor.recovery:
                raise TypeError("Recovery requires a single transition declaration")
            if payload is not None or result is not None:
                if (
                    not self._persistence
                    or descriptor._transitions
                    or target is DEFAULT
                    or isinstance(target, (State.GET_STATE, State.RETURN_VALUE))
                    or inspect.iscoroutinefunction(descriptor._func)
                ):
                    raise TypeError(
                        "Recovery requires one synchronous StateData transition with a fixed target"
                    )
                if (
                    not isinstance(payload, tuple)
                    or not payload
                    or not isinstance(result, str)
                ):
                    raise TypeError("Declare a nonempty payload tuple and result field")
                if (
                    any(
                        not isinstance(name, str) or not name.isidentifier()
                        for name in (*payload, result)
                    )
                    or result in payload
                    or len(set(payload)) != len(payload)
                ):
                    raise ValueError("Expected distinct payload and result fields")
                descriptor.recovery = Recovery(payload, result, steps or (), revision)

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

        return _wrapper

    def super(self) -> Any:
        def _wrapper(func: Any) -> Any:
            return SuperTransitionDescriptor(self, func)

        return _wrapper

    def pending_write(self, instance: object) -> PendingWrite:
        """Return the prior record, outer method name and phase inside persist()."""
        if self._persistence:
            execution = self._persistence.current(instance)
            if execution and execution.pending is not None:
                return execution.pending
        raise RuntimeError("No pending write outside the persist callback")

    def persist(self) -> Any:
        """Register a synchronous conditional save for StateData writes."""
        persistence = self._persistence
        if persistence is None:
            raise TypeError("persist requires State(StateData, ...)")

        def register(func: Any) -> Any:
            persistence.callback = func
            return func

        return register

    def setter(self) -> Any:
        def _wrapper(func: Any) -> Any:
            self._setter = func
            return func

        return _wrapper

    def getter(self) -> Any:
        def _wrapper(func: Any) -> Any:
            self._getter = func
            return func

        return _wrapper

    def on_success(self) -> Any:
        def _wrapper(func: Any) -> Any:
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
    transition = bound_method._current_transition()
    if transition is None:
        return False
    if not check_conditions:
        return True
    return await transition.aget_unmet_condition(bound_method._instance) is None


async def ahas_transition_perm(bound_method: TransitionBoundMethod, user: Any) -> bool:
    """Check the source, conditions and permission, awaiting async predicates."""
    instance = bound_method._instance
    transition = bound_method._current_transition()
    if transition is None:
        return False
    if await transition.aget_unmet_condition(instance) is not None:
        return False
    return await transition.ahas_perm(instance, user)
