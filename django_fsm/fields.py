"""Backward-compatible ``FSMField``, ported from django-fsm.

Reuses the ``Transition``/``TransitionDescriptor``/``TransitionBoundMethod``
core in :mod:`django_fsm.base` -- the field adapter supplies a
storage location (the model instance's own attribute slot) instead of the
``State.propname``-mangled slot a plain :class:`~django_fsm.State` uses,
so a value survives Django's normal field machinery (``pre_save``,
filtering, serialization) as-is.
"""

from __future__ import annotations

import asyncio
import inspect
import warnings
from concurrent.futures import Future
from contextlib import contextmanager
from copy import deepcopy
from functools import partial, partialmethod, wraps
from threading import get_ident
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Generic,
    List,
    Literal,
    Optional,
    Self,
    TypeVar,
    cast,
    overload,
)

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.files import File
from django.db import models, router, transaction
from django.db.models.expressions import DatabaseDefault, NegatedExpression
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import class_prepared
from django.http import HttpResponse
from django.utils.translation import gettext_lazy as _

from .base import (
    DEFAULT,
    _AsyncDurableMethod,
    _DurableMethod,
    _is_async,
    _is_async_or_generator,
    _require_sync,
    State,
    StateDescriptor,
    StateValue,
    Transition,
    TransitionBoundMethod,
    TransitionDescriptor,
    TransitionMethod,
    TransitionNotAllowed,
    acan_proceed as acan_proceed,
    ahas_transition_perm as ahas_transition_perm,
    can_proceed as can_proceed,
    has_transition_perm as has_transition_perm,
)
from .persistence import (
    ConcurrentTransition as ConcurrentTransition,
    Execution,
    StateData,
    _settle_write,
)
from .this_object import ThisObject, this
from .typing import Condition, Permission
from .signals import post_transition, pre_transition

if TYPE_CHECKING:
    from django.db.models import Model as _ModelBase
    from typing_extensions import TypeVar as _TypeVar

    from . import transitions

    # Only a durable field or a field resolved later by name can have a commit hook.
    _Decorator = _TypeVar(
        "_Decorator",
        bound=transitions.Decorator,
        default=transitions.Decorator,
        covariant=True,
    )

    _FieldMode = _TypeVar(
        "_FieldMode",
        bound=transitions.Decorator,
        default=transitions.NamedFieldDecorator,
    )

    class _FieldBase(models.Field, Generic[_Decorator]): ...

else:
    _Decorator = TypeVar("_Decorator")
    _FieldMode = TypeVar("_FieldMode")
    _ModelBase = object

    # Django copies a field by assigning __class__ on an empty object.
    # Keep typing.Generic out of the field's runtime layout.
    class _FieldBase:
        def __class_getitem__(cls, params):
            return cls


class NonInitialStateOnCreate(TransitionNotAllowed):
    """Raised creating a new row through ``FSMField(enforce_initial=True)``
    with a value other than the field's declared default.

    :ivar field: the FSM model field involved.
    :ivar value: the rejected value.
    """

    def __init__(self, field: "FSMFieldMixin", value: Any):
        self.field = field
        self.value = value
        super().__init__(
            f"Cannot create {field.model.__name__}.{field.name} as {value!r};"
            f" new rows must start at the declared initial state"
            f" {field.get_default()!r}"
        )


class _FSMFieldState(State):
    """A ``State`` whose storage is the owning field's own attribute slot on
    the model instance, instead of a plain ``State``'s private, name-mangled
    ``propname`` -- so the value lives exactly where Django's own field
    machinery expects it (``pre_save``, ``filter()``, serialization).

    Bound to the field, not a fixed attribute name, since ``FSMField.attname``
    and ``FSMField.get_default()`` are only valid after ``contribute_to_class``
    runs -- which happens *after* the class body's ``@field.transition(...)``
    decorators already needed a working ``State`` to register against.
    """

    def __init__(self, field: "FSMFieldMixin"):
        super().__init__(states=None, default=None, durable=field.durable)
        self._field = field
        if field.durable:
            self.getter()(partial(_read_state, field))
            self.setter()(partial(_store_state, field))

    @property
    def propname(self) -> str:
        return self._field.attname

    def get(self, instance: Any) -> Any:
        if self._persistence:
            execution = self._persistence.current(instance)
            if execution:
                return execution.value
        return self.stored_value(instance)

    def stored_value(self, instance: Any) -> Any:
        value = DeferredAttribute(self._field).__get__(instance)
        if isinstance(instance, ConcurrentTransitionMixin):
            instance._fsm_initial_states.setdefault(self.propname, value)
        if self._field.durable and isinstance(self._field.default, models.TextChoices):
            try:
                return type(self._field.default)(value)
            except ValueError:
                # Existing rows may contain NULL or a retired choice.
                return value
        return value

    def set(self, instance: object, value: StateValue) -> None:
        self._field.set_state(instance, value)


_Guard = Callable[[Any], "models.Exists | NegatedExpression[Any]"] | ThisObject
_FieldNames = list[str] | tuple[str, ...]


class _FSMTransition(Transition):
    def __init__(
        self, *args, on_error=None, inputs=(), results=(), guards=None, **kwargs
    ):
        self.inputs, self.results = inputs, results
        self.guards = tuple(guards or ())
        super().__init__(*args, **kwargs)
        self.on_error = on_error

    async def ahas_perm(self, instance, user):
        # Preserve object-only grants from backends without async support.
        permission = self.permission
        if (
            isinstance(permission, partial)
            and permission.func is _has_django_permission
        ):
            return await sync_to_async(permission)(instance, user)
        return await super().ahas_perm(instance, user)

    @property
    def name(self):
        return self.func.__name__

    @property
    def method(self):
        return self.func


class _FSMTransitionInfo(_FSMTransition):
    """Legacy metadata values without changing the engine's sentinels."""

    def __init__(self, item):
        super().__init__(
            item.func,
            "*" if item.source is State.ANY else item.source,
            None if item.target is DEFAULT else item.target,
            item._label,
            item.conditions,
            item.permission,
            item.custom,
            on_error=item.on_error,
            inputs=item.inputs,
            results=item.results,
            guards=item.guards,
        )

    def __eq__(self, other):
        if isinstance(other, str):
            return self.name == other
        if isinstance(other, Transition):
            return self.name == other.func.__name__
        return NotImplemented

    def __hash__(self):
        return hash(self.name)


class _FSMTransitionBoundMethod(TransitionBoundMethod):
    class Wrapper(TransitionBoundMethod.Wrapper):
        parent: Any
        transition: Any

        def begin(self):
            self.pre_sent = False
            try:
                super().begin()
            except Exception as exception:
                if self.pre_sent:
                    self.abort(exception)
                raise

        def prepare_signal(self):
            self.signal_kwargs = {
                "sender": self.initial_class,
                "instance": self.parent._instance,
                "name": self.transition.name,
                "field": self.parent._state._field,
                "source": self.initial_state,
                "target": (
                    None
                    if self.transition.target is DEFAULT
                    else self.transition.target
                ),
                "method_args": self.caller_args,
                "method_kwargs": self.caller_kwargs,
            }

        def before_transition(self):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                # Signal.send() cannot bridge async receivers on the loop thread.
                # Django's public has_listeners() doesn't distinguish receiver types.
                for signal in (pre_transition, post_transition):
                    _, async_receivers = signal._live_receivers(self.initial_class)
                    if async_receivers:
                        raise RuntimeError(
                            f"{self.transition.name} has async signal receivers "
                            "in a running event loop. Define the transition with "
                            "async def and await it."
                        )
            self.prepare_signal()
            pre_transition.send(**self.signal_kwargs)
            self.pre_sent = True

        async def abefore_transition(self):
            self.prepare_signal()
            await pre_transition.asend(**self.signal_kwargs)

        def restore(self):
            super().restore()
            self.parent._instance.__class__ = self.initial_class

        def apply_error(self, exception):
            self.parent._state.set(self.parent._instance, self.transition.on_error)
            self.signal_kwargs.update(
                target=self.transition.on_error, exception=exception
            )

        def abort(self, exception=None):
            self.restore()
            if (
                isinstance(exception, Exception)
                and self.transition.on_error is not None
            ):
                self.apply_error(exception)
                post_transition.send(**self.signal_kwargs)

        async def aon_error(self, exception):
            if self.transition.on_error is not None:
                self.apply_error(exception)
                await post_transition.asend(**self.signal_kwargs)

        def success_signal(self):
            self.signal_kwargs["target"] = (
                None if self.target_state is DEFAULT else self.target_state
            )
            return self.signal_kwargs

        async def aafter_transition(self):
            await post_transition.asend(**self.success_signal())

        def after_transition(self):
            post_transition.send(**self.success_signal())


class _DurableFieldBase(TransitionBoundMethod):
    async def _adeclared_transition(self) -> Optional[Transition]:
        # Only the source column is needed for metadata. Avoid lazy ORM reads.
        name = self._state.propname
        if name not in self._instance.__dict__:
            raise ValueError(f"Load {name} before inspecting a transition")
        return self._declared_transition()

    async def _acurrent_transition(self) -> Optional[Transition]:
        return self._current_transition()

    def _execution(self) -> Execution | None:
        persistence = self._state._persistence
        assert persistence is not None
        return persistence.current(self._instance)

    def _current_transition(self) -> Optional[Transition]:
        if _durable_model_error(self._instance):
            return None
        # Conditions can inspect other transitions before the body starts.
        execution = self._execution()
        if execution and not execution.preparing:
            return None
        return super()._current_transition()

    def _check_outer(self) -> None:
        # One conditional update can apply only one transition's guards and hook.
        if self._execution() is not None:
            raise TransitionNotAllowed(
                "Cannot nest transitions on the same durable FSMField"
            )

    class Wrapper(TransitionBoundMethod.Wrapper):
        @property
        def execution(self) -> Execution:
            assert isinstance(self.parent, _DurableFieldBase)
            execution = self.parent._execution()
            assert execution is not None
            return execution

        def lookup(self):
            obj = self.parent._instance
            assert isinstance(obj, models.Model)
            # The original method determines the execution mode, even when
            # an async reconciliation uses a synchronous local alternative.
            self.using = (
                obj._state.db if self.execution.asynchronous else _write_database(obj)
            )
            self.pk = obj.pk
            super().lookup()
            inputs, self.results = _field_selection(type(obj), self.transition)
            # Freeze only the declared inputs for this attempt, before conditions
            # or the transition body can change a mutable value in place.
            self.inputs = {name: deepcopy(_column_value(obj, name)) for name in inputs}

        async def aprepare(self) -> None:
            # Validate the transaction on the same connection as the writes,
            # before admitting an async body or a local recovery via method.
            await _on_database_thread(
                self.execution, _write_database, self.parent._instance
            )
            await super().aprepare()


class _DurableFieldMethod(_DurableFieldBase, _DurableMethod):
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._check_outer()
        return super().__call__(*args, **kwargs)


class _AsyncDurableFieldMethod(_DurableFieldBase, _AsyncDurableMethod):
    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._check_outer()
        return await super().__call__(*args, **kwargs)


class _FSMTransitionDescriptor(TransitionDescriptor):
    """Resolve the model field on binding, including inherited mixin methods."""

    def __init__(self, field, func):
        super().__init__(None, func)
        self._field = field
        self.commit_hook = None

    def commit(self, func):
        if _is_async_or_generator(func):
            raise TypeError("Expected a synchronous commit hook")
        if self.commit_hook is not None:
            raise TypeError("Only one commit hook per transition")
        self.commit_hook = func
        return func

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        if owner is None:
            owner = type(instance)
        name = self._field if isinstance(self._field, str) else self._field.name
        field = owner._meta.get_field(name)
        if not isinstance(field, FSMFieldMixin):
            raise TypeError(f"{owner.__name__}.{name} is not an FSM field")
        if instance is None:
            return TransitionMethod(field._state, self._func, self, owner)
        if field.durable:
            field._state._check_callback(self._func, "transition")
            for rule in self.get_transitions():
                field._state._check_transition_hooks(rule.conditions, rule.target)
                if rule.on_error is not None:
                    raise TypeError(
                        "Use reconcile(via=...) instead of on_error with durable transitions"
                    )
            method = (
                _AsyncDurableFieldMethod
                if _is_async(self._func)
                else _DurableFieldMethod
            )
            return method(field._state, self._func, self, instance)
        if self.commit_hook or any(
            isinstance(rule, _FSMTransition)
            and (rule.inputs or rule.results or rule.guards)
            for rule in self.get_transitions()
        ):
            raise TypeError("Storage options require durable=True")
        return _FSMTransitionBoundMethod(field._state, self._func, self, instance)

    def get_transition(self, source_state):
        result = super().get_transition(source_state)
        if result is None:
            result = self._transitions.get("+")
            if result is not None and result.target == source_state:
                return None
        return result


def _has_django_permission(permission, instance, user):
    return user.has_perm(permission, instance) or user.has_perm(permission)


def _field_transition(
    field: FSMFieldMixin[_FieldMode] | str,
    source,
    target,
    label,
    conditions,
    permission,
    custom,
    on_error,
    inputs,
    results,
    guards,
) -> _FieldMode:
    if target is None:
        raise ValueError(
            "target=None is ambiguous with 'no target'. Omit the target"
            " argument entirely for a transition that doesn't change state."
        )
    if isinstance(permission, str):
        permission = partial(_has_django_permission, permission)

    def decorate(func):
        if isinstance(func, _FSMTransitionDescriptor):
            descriptor = func
            previous = descriptor._field
            previous_name = previous if isinstance(previous, str) else previous.name
            field_name = field if isinstance(field, str) else field.name
            if previous is not field and (
                previous_name is None or previous_name != field_name
            ):
                raise ValueError("Stacked transitions must use the same FSM field")
        else:
            descriptor = _FSMTransitionDescriptor(field, func)
        sources = source if isinstance(source, (list, tuple, set)) else [source]
        for value in sources:
            descriptor.add_transition(
                _FSMTransition(
                    descriptor._func,
                    value,
                    target,
                    label,
                    conditions,
                    permission,
                    custom,
                    on_error=on_error,
                    inputs=inputs,
                    results=results,
                    guards=guards,
                )
            )
        return descriptor

    return cast("_FieldMode", decorate)


def get_all_FIELD_transitions(instance, field):
    return field.get_all_transitions(type(instance))


def get_available_FIELD_transitions(instance, field):
    for method in field._get_transition_methods(type(instance)):
        bound = getattr(instance, method.slug)
        if bound.can_proceed():
            yield _FSMTransitionInfo(
                method._descriptor.get_transition(field.get_state(instance))
            )


def get_available_user_FIELD_transitions(instance, user, field):
    for item in get_available_FIELD_transitions(instance, field):
        if item.has_perm(instance, user):
            yield item


class FSMFieldMixin(_FieldBase[_Decorator]):
    """State stored in a Django column, with optional assignment protection.

    ``protected=True`` blocks reassignment after initialization. Transitions
    write through the state adapter instead. ``enforce_initial=True`` checks
    inserted rows against the field default, including ``bulk_create()``.
    Raw SQL and fixture loading bypass that check. On existing rows,
    ``loaddata`` updates business fields and preserves durable workflow columns.

    On FSMField, ``durable=True`` reserves the state, version, key and
    transition name for transition writes. The application controls when
    business fields may be edited. A transition can also compare declared
    ``inputs`` and commit declared ``results`` alongside its state. Both lists
    default to empty. All three field options default to False and are
    preserved by field cloning and migrations.
    """

    def __init__(
        self,
        *args: Any,
        protected: bool = False,
        durable: bool = False,
        enforce_initial: bool = False,
        state_choices=None,
        **kwargs: Any,
    ):
        if durable and (not isinstance(self, FSMField) or state_choices is not None):
            raise TypeError("durable=True requires an FSMField without proxy states")
        if durable:
            kwargs["editable"] = False
        self.durable = durable
        self.protected = protected
        self.enforce_initial = enforce_initial
        self.state_choices = tuple(state_choices) if state_choices is not None else None
        self.state_proxy = {}
        if self.state_choices is not None:
            if kwargs.get("choices") is not None:
                raise ValueError("Use either choices or state_choices, not both")
            kwargs["choices"] = [
                (state, label) for state, label, _ in self.state_choices
            ]
            self.state_proxy = {state: proxy for state, _, proxy in self.state_choices}
        self._state = _FSMFieldState(self)
        super().__init__(*args, **kwargs)

    def __deepcopy__(self, memo: dict) -> Any:
        field = super().__deepcopy__(memo)
        field._state = _FSMFieldState(field)
        # Both the bound insert check and Django's cached default callable
        # can still refer to the original field after the shallow copy.
        if self.pre_save == self._validated_pre_save:
            setattr(field, "pre_save", field._validated_pre_save)
            field.__dict__.pop("_get_default", None)
        return field

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        if self.durable:
            kwargs["durable"] = True
            kwargs.pop("editable", None)
        if self.protected:
            kwargs["protected"] = True
        if self.enforce_initial:
            kwargs["enforce_initial"] = True
        if self.state_choices is not None:
            kwargs.pop("choices", None)
            kwargs["state_choices"] = self.state_choices
        return name, path, args, kwargs

    def contribute_to_class(
        self,
        cls: type[models.Model],
        name: str,
        private_only: bool = False,
        **kwargs: Any,
    ) -> None:
        super().contribute_to_class(cls, name, private_only=private_only, **kwargs)
        setattr(cls, self.attname, self)
        # update_or_create() adds every field with a class-level pre_save()
        # override to update_fields. Our checks are insert-only.
        if self.enforce_initial or self.durable:
            setattr(self, "pre_save", self._validated_pre_save)
        # Abstract fields are copied onto concrete models. Migration models
        # already have the companion columns as separate fields.
        if self.durable and not cls._meta.abstract and cls.__module__ != "__fake__":
            class_prepared.connect(_prepare_durable_model, sender=cls)
        for prefix, helper in (
            ("get_all", get_all_FIELD_transitions),
            ("get_available", get_available_FIELD_transitions),
            ("get_available_user", get_available_user_FIELD_transitions),
        ):
            setattr(
                cls, f"{prefix}_{name}_transitions", partialmethod(helper, field=self)
            )

    def ready(self, value: StateValue) -> models.Q:
        """Match the given state with no active operation key.

        A worker can claim a row after a read. For a state-dependent edit,
        use this predicate in the queryset's update() to check at write time.
        """
        if not self.durable:
            raise TypeError("ready() requires durable=True")
        return models.Q(**{self.attname: value, self.attname + "_key__isnull": True})

    def get_state(self, instance):
        return self._state.get(instance)

    def set_state(self, instance: Any, value: Any) -> None:
        if (
            isinstance(instance, ConcurrentTransitionMixin)
            and not instance._state.adding
            and not getattr(instance, "_fsm_refreshing", False)
            and self.attname not in instance._fsm_initial_states
        ):
            self.get_state(instance)
        self.set_proxy(instance, value)
        storage: Any = instance.__dict__
        storage[self.attname] = value

    def set_proxy(self, instance, value):
        if value not in self.state_proxy:
            return
        reference = self.state_proxy[value]
        if "." in reference:
            app_label, model_name = reference.split(".", 1)
        else:
            app_label, model_name = self.model._meta.app_label, reference
        proxy = instance._meta.apps.get_model(app_label, model_name)
        if (
            not proxy._meta.proxy
            or proxy._meta.concrete_model is not instance._meta.concrete_model
        ):
            raise ValueError(
                f"{reference} must be a proxy of {instance._meta.concrete_model.__name__}"
            )
        instance.__class__ = proxy

    def _get_transition_methods(self, owner):
        for _, method in inspect.getmembers(
            owner, lambda attr: isinstance(attr, TransitionMethod)
        ):
            if getattr(method._state, "_field", None) is self:
                yield method

    def get_all_transitions(self, owner):
        for method in self._get_transition_methods(owner):
            for item in method.get_transitions():
                yield _FSMTransitionInfo(item)

    # Class access returns this field directly, unlike Django's field descriptor.
    @overload  # type: ignore[override]
    def __get__(self, instance: None, owner: type | None = None) -> Self: ...
    @overload
    def __get__(self, instance: object, owner: type | None = None) -> Any: ...
    def __get__(self, instance: Optional[object], owner: Optional[type] = None) -> Any:
        if instance is None:
            return self
        return self._state.get(instance)

    def __set__(self, instance: object, value: StateValue) -> None:
        # Historical migration models have no transition methods.
        protected = (
            hasattr(instance, "_fsm_columns") if self.durable else self.protected
        )
        if (
            protected
            and self.attname in instance.__dict__
            and not getattr(instance, "_fsm_loading", False)
        ):
            previous = instance.__dict__[self.attname]
            # Model.full_clean() writes cleaned values back to the instance.
            if self.durable and previous == value:
                return
            # INSERT ... RETURNING may resolve a database default.
            returning = (
                self.has_db_default()
                and isinstance(instance, models.Model)
                and instance._state.adding
                and (isinstance(previous, DatabaseDefault) or previous == value)
            )
            if not returning:
                raise AttributeError(
                    f"Direct assignment to '{self.attname}' is not allowed;"
                    " use a transition method instead"
                )
        self.set_state(instance, value)

    def _validated_pre_save(self, model_instance: models.Model, add: bool) -> Any:
        # Dispatch through the class so a field subclass keeps its pre_save().
        value = type(self).pre_save(self, model_instance, add)
        if not add:
            return value
        if self.durable and any(
            model_instance.__dict__.get(self.attname + suffix) is not None
            for suffix in ("_key", "_transition")
        ):
            raise ValueError("Cannot insert a row with an active durable operation")
        if self.enforce_initial and value != self.get_default():
            raise NonInitialStateOnCreate(self, value)
        return value

    def transition(
        self,
        source: StateValue,
        target: Optional[StateValue] = DEFAULT,
        label: Optional[str] = None,
        conditions: Optional[List[Condition[Any]]] = None,
        permission: Optional[Permission[Any] | str] = DEFAULT,
        custom: Optional[Any] = None,
        on_error: Optional[StateValue] = None,
        *,
        inputs: _FieldNames = (),
        results: _FieldNames = (),
        guards: Optional[List[_Guard]] = None,
    ) -> _Decorator:
        return _field_transition(
            self,
            source,
            target,
            label,
            conditions,
            permission,
            custom,
            on_error,
            inputs,
            results,
            guards,
        )


class FSMField(FSMFieldMixin[_Decorator], models.CharField):
    """A character state column. Use ``durable=True`` for recoverable transitions."""

    @overload
    def __init__(
        self: FSMField[transitions.DurableFieldDecorator],
        *args: Any,
        durable: Literal[True],
        **kwargs: Any,
    ) -> None: ...

    @overload
    def __init__(
        self: FSMField[transitions.Decorator],
        *args: Any,
        durable: bool = False,
        **kwargs: Any,
    ) -> None: ...

    def __init__(self, *args: Any, durable: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 50)
        super().__init__(*args, durable=durable, **kwargs)


class FSMIntegerField(FSMFieldMixin["transitions.Decorator"], models.IntegerField):
    """An integer state column with the same transition API as FSMField."""


# contribute_to_class replaces Django's relation descriptor with the FSM field.
class FSMKeyField(FSMFieldMixin["transitions.Decorator"], models.ForeignKey):  # type: ignore[misc]
    """A foreign key whose model attribute exposes the state key, not an object."""

    def contribute_to_class(self, cls, name, private_only=False, **kwargs):
        super().contribute_to_class(cls, name, private_only=private_only, **kwargs)
        setattr(cls, self.name, self)

    def set_state(self, instance, value):
        if isinstance(value, models.Model):
            if not isinstance(value, self.remote_field.model):
                raise ValueError(
                    f"Expected an instance of {self.remote_field.model.__name__}"
                )
            value = getattr(value, self.target_field.attname)
            if value is None:
                raise ValueError("Cannot assign an unsaved state object")
        value = self.target_field.to_python(value)
        super().set_state(instance, value)

    def set_cached_value(self, instance, value):
        # There is no forward object accessor: both name and attname return
        # the key. A related-object cache would make Model.save() treat that
        # scalar as a model instance after select_related().
        pass


# Storage for durable FSMField transitions


def _column_value(obj, name):
    if name not in obj.__dict__:
        raise ValueError(f"Load {name} before running a durable transition")
    value = obj.__dict__[name]
    if isinstance(value, File):
        if not getattr(value, "_committed", False):
            raise ValueError(f"Save {name} before running a durable transition")
        value = value.name
    if value is None:
        field = obj._meta.get_field(name)
        if isinstance(field, models.FileField) and not field.null:
            return ""
    if isinstance(value, memoryview):
        return bytes(value)
    if hasattr(value, "resolve_expression"):
        raise ValueError(f"Expected a concrete value for {name}")
    return value


def _prepare_durable_model(sender, **kwargs):
    """Install companion columns once, after all user fields have been bound."""
    # Django 5.2 keeps the sender's id after a temporary model is collected.
    class_prepared.disconnect(_prepare_durable_model, sender=sender)
    opts = sender._meta
    columns = set()
    for field in tuple(opts.local_concrete_fields):
        if not isinstance(field, FSMField) or not field.durable:
            continue
        name = field.attname
        columns.add(name)
        companions = {
            "version": models.PositiveBigIntegerField(default=0, editable=False),
            "key": models.CharField(max_length=32, null=True, editable=False),
            "transition": models.CharField(max_length=255, null=True, editable=False),
        }
        for suffix, companion in companions.items():
            attr = f"{name}_{suffix}"
            if hasattr(sender, attr):
                raise ImproperlyConfigured(
                    f"{sender.__name__}.{attr} is reserved by {name}"
                )
            sender.add_to_class(attr, companion)
            columns.add(attr)
        index = models.Index(fields=[name, name + "_key"])
        index.set_name_with_model(sender)
        opts.indexes = [*opts.indexes, index]
        opts.original_attrs["indexes"] = opts.indexes

    if not columns:
        return
    sender._fsm_columns = frozenset(columns)

    # update_or_create() adds fields with a custom pre_save() to update_fields.
    # They still get filtered out of the UPDATE below.
    checked = {
        name
        for name in columns
        if type(opts.get_field(name)).pre_save is models.Field.pre_save
    }
    save = sender.save

    @wraps(save)
    def save_model(self, *args, **kwargs):
        fields = args[3] if len(args) > 3 else kwargs.get("update_fields")
        if fields is not None:
            # Materialize single-use iterators only. A custom save() may
            # extend the list or set supplied by the caller.
            if iter(fields) is fields:
                fields = tuple(fields)
                if len(args) > 3:
                    args = (*args[:3], fields, *args[4:])
                else:
                    kwargs["update_fields"] = fields
            if not checked.isdisjoint(fields):
                raise ValueError(
                    "Only transitions can update durable state and operation fields"
                )
        return save(self, *args, **kwargs)

    sender.save = save_model
    do_update = sender._do_update

    @wraps(do_update)
    def update_model(self, base_qs, using, pk_val, values, *args, **kwargs):
        # Only workflow columns belong to the field. The application decides
        # whether a business edit is still allowed if a transition has run.
        values = [item for item in values if item[0].attname not in columns]
        return do_update(self, base_qs, using, pk_val, values, *args, **kwargs)

    sender._do_update = update_model

    # Let Django reload protected state, including deferred reads.
    refresh = sender.refresh_from_db

    @wraps(refresh)
    def refresh_from_db(self, using=None, fields=None, **kw):
        loading = getattr(self, "_fsm_loading", False)
        self._fsm_loading = True
        try:
            return refresh(self, using=using, fields=fields, **kw)
        finally:
            self._fsm_loading = loading

    sender.refresh_from_db = refresh_from_db


def _read_state(field, obj) -> StateData:
    name = field.attname
    columns = (name, name + "_version", name + "_key", name + "_transition")
    if any(column not in obj.__dict__ for column in columns):
        raise ValueError(f"Load {', '.join(columns)} together for a durable transition")
    return StateData(
        field._state.stored_value(obj),
        getattr(obj, name + "_version"),
        getattr(obj, name + "_key"),
        getattr(obj, name + "_transition"),
    )


def _columns(name, data):
    return {
        name: data.value,
        name + "_version": data.version,
        name + "_key": data.key,
        name + "_transition": data.transition,
    }


def _field_selection(model, transition):
    inputs, results = transition.inputs, transition.results
    if not all(isinstance(names, (list, tuple)) for names in (inputs, results)):
        raise TypeError("Expected a list or tuple of local field names")
    if not inputs and not results:
        return (), ()
    business = {
        field.attname
        for field in model._meta.local_concrete_fields
        if not field.primary_key and not field.generated
    } - model._fsm_columns
    unknown = set(inputs).union(results) - business
    if unknown:
        raise ValueError(f"Expected local business fields, got {unknown}")
    return inputs, results


def _durable_model_error(obj):
    if obj._meta.proxy:
        return "Durable transitions are unsupported on proxy models"
    if obj._meta.parents or len(obj._meta.pk_fields) != 1:
        return "Durable transitions require a single table and primary key"
    return None


def _write_database(obj):
    if obj._state.adding or obj.pk is None:
        raise ValueError("Save the model before running a durable transition")
    if error := _durable_model_error(obj):
        raise ValueError(error)
    using = router.db_for_write(type(obj), instance=obj)
    if using != obj._state.db:
        raise ValueError(
            "Load the instance from the write database before transitioning"
        )
    if not transaction.get_autocommit(using):
        raise RuntimeError("Run durable transitions outside a database transaction")
    return using


def _store_state(field, obj, previous, current, transition):
    execution = field._state._persistence.current(obj)
    if execution.asynchronous:
        return _on_database_thread(
            execution, _commit_state, field, obj, previous, current, execution
        )
    return _commit_state(field, obj, previous, current, execution)


async def _on_database_thread(
    execution: Execution, operation: Callable[..., Any], *args: Any
) -> None:
    # Loop shutdown can cancel both the caller and the setter task. Cancelling
    # sync_to_async does not stop a transaction already running in its thread.
    finished: Future[None] = Future()

    def run() -> None:
        if not finished.set_running_or_notify_cancel():
            return
        try:
            execution.storage_thread = get_ident()
            try:
                operation(*args)
            finally:
                # Resolving finished can immediately wake a cancelled caller.
                execution.storage_thread = None
        except BaseException as error:
            finished.set_exception(error)
        else:
            finished.set_result(None)

    try:
        await sync_to_async(run)()
    except asyncio.CancelledError as cancelled:
        # Either prevent a queued call from starting, or join the actual
        # database work before releasing the instance to another transition.
        if not finished.cancel():
            await _settle_write(asyncio.wrap_future(finished), cancelled)
        raise
    finished.result()


def _commit_state(field, obj, previous, current, execution):
    using = _write_database(obj)
    model = type(obj)
    persistence = field._state._persistence
    wrapper = execution.wrapper
    if obj.pk != wrapper.pk or using != wrapper.using:
        raise ValueError("Cannot change rows during a durable transition")
    expected = models.Q(**_columns(field.attname, previous))
    for name, value in wrapper.inputs.items():
        if value is None:
            condition = models.Q(**{name + "__isnull": True})
            if isinstance(model._meta.get_field(name), models.JSONField):
                # Django loads both SQL NULL and JSON null as Python None.
                json_null_type = getattr(models, "JSONNull", None)
                json_null = (
                    json_null_type()
                    if json_null_type is not None
                    else models.Value(None, output_field=models.JSONField())
                )
                condition |= models.Q(**{name: json_null})
            expected &= condition
        else:
            expected &= models.Q(**{name: value})
    changes = _columns(field.attname, current)
    if current.key is None:
        changes.update({name: _column_value(obj, name) for name in wrapper.results})

    # Bypass default manager joins. A joined UPDATE may put the version check
    # in a snapshot subquery, allowing two waiting PostgreSQL writers to win.
    rows = models.QuerySet(model=model, using=using).filter(pk=wrapper.pk)
    for guard in wrapper.transition.guards:
        condition = _require_sync(
            this.resolve(model, guard)(obj), "a synchronous guard"
        )
        if not isinstance(condition, models.Exists) and not (
            isinstance(condition, NegatedExpression)
            and isinstance(condition.expression, models.Exists)
        ):
            raise TypeError("A transition guard must return Exists or ~Exists")
        rows = rows.filter(condition)

    # Even an Exists can introduce a join through OuterRef("parent__field").
    matched = rows.filter(expected)
    if matched.query.count_active_tables() != 1:
        raise ValueError("Durable updates cannot join related tables")

    def sync_instance():
        obj.__dict__.update(_columns(field.attname, current))
        if isinstance(obj, ConcurrentTransitionMixin):
            obj._update_initial_state((field.attname,))
        # Publish and release before application on_commit callbacks so they
        # can start the next transition. A claim still has a running body.
        if current.key is None:
            persistence.release(obj, execution)

    with transaction.atomic(using=using, durable=True):
        if matched.update(**changes) != 1:
            raise ConcurrentTransition("Durable state or inputs changed")
        # Run first, even when an application callback subsequently raises.
        transaction.on_commit(sync_instance, using=using)
        hook = wrapper.parent._descriptor.commit_hook
        if current.key is None and hook is not None:
            _require_sync(hook(obj), "a synchronous commit hook")
            if transaction.get_rollback(using):
                raise transaction.TransactionManagementError(
                    "The commit hook marked the transaction for rollback"
                )


def _skip_refresh(field):
    # Durable models allow Django to reload protected state.
    return (
        isinstance(field, FSMFieldMixin)
        and field.protected
        and not hasattr(field.model, "_fsm_columns")
    )


def _configured_flow_state(view):
    # A model field is a descriptor. Do not bind it to the view.
    field = inspect.getattr_static(view, "flow_state", None)
    if isinstance(field, FSMFieldMixin):
        return field
    return getattr(view, "flow_state", None)


class _ModelFlowMixin:
    """Bind admin and Viewflow actions to a flow class or a durable model."""

    flow_state: Any
    _conflict_message = _("The object changed. Reload it to check its current state.")

    def _transition_conflict(self):
        return HttpResponse(
            self._conflict_message, content_type="text/plain", status=409
        )

    def get_flow_state(self, request):
        return _configured_flow_state(self)

    def _state_descriptor(self, request):
        state = self.get_flow_state(request)
        if isinstance(state, FSMFieldMixin):
            if not state.durable:
                raise ImproperlyConfigured(
                    "Direct model actions require a durable FSMField"
                )
            return StateDescriptor(state._state, state.model)
        if state is None:
            raise ValueError("flow_state attribute is not defined.")
        return state

    def get_object_flow(self, request, obj):
        state = self._state_descriptor(request)
        if isinstance(state._state, _FSMFieldState):
            return obj
        try:
            return state._owner(obj)
        except TypeError:
            raise ValueError(
                f"{state._owner} has no constructor with a single argument. "
                "Override get_object_flow() to construct the flow."
            )

    def _transition_actions(self, state, flow, user):
        persistence = state._state._persistence
        if persistence:
            if isinstance(state._state, _FSMFieldState) and _durable_model_error(flow):
                return []
            value, active = persistence.inspect(flow)
            if active:
                return []
        else:
            value = state.get(flow)
        return [
            (rule, rule.conditions_met(flow), rule.has_perm(flow, user))
            for rule in state.get_outgoing_transitions(value)
            if not getattr(flow, rule.slug).is_async
        ]

    def _transition_queryset(self, request, queryset):
        # Bind permissions, the form and the durable snapshot to the same row.
        if self._state_descriptor(request)._state._persistence:
            return queryset.using(router.db_for_write(queryset.model))
        return queryset

    def _check_transition(self, request, method, expected=None):
        state = self._state_descriptor(request)
        if method.is_async or not state._matches_state(method._state):
            raise PermissionDenied

        # A custom getter can read a separate store on every invocation.
        # Authorize the action against one record and keep it through commit.
        flow = method._instance
        storage = method._state._persistence
        if storage:
            if isinstance(method._state, _FSMFieldState) and _durable_model_error(flow):
                raise PermissionDenied
            record = storage.read(flow)
            if expected is not None and record != expected:
                raise ConcurrentTransition("Durable state changed during form save")
            if record.key is not None:
                raise PermissionDenied
            rule = method._descriptor.get_transition(record.value)
        else:
            record = None
            rule = method._current_transition()
        if rule is None or not rule.has_perm(flow, request.user):
            raise PermissionDenied
        if not rule.conditions_met(flow):
            raise PermissionDenied(_("Transition is not allowed"))
        return record

    @contextmanager
    def _submit_durable(self, request, form, method, save, expected):
        # The form's snapshot must be committed before the first claim.
        # on_commit also respects an enclosing ATOMIC_REQUESTS transaction.
        obj = form.instance
        model = type(obj)
        using = router.db_for_write(model, instance=obj)
        storage = method._state._persistence
        run = partial(storage.run, method, (), {}, expected=expected)

        def run_deferred():
            # With ATOMIC_REQUESTS the view has already returned its redirect.
            try:
                run()
            except ConcurrentTransition:
                messages.warning(request, self._conflict_message, fail_silently=True)

        callback = run if transaction.get_autocommit(using) else run_deferred

        def submit():
            if form.has_changed():
                # A full form save can overwrite a claim in custom State storage.
                rows = models.QuerySet(model=model, using=using)
                try:
                    locked = rows.select_for_update().get(pk=obj.pk)
                except model.DoesNotExist:
                    raise ConcurrentTransition("Row deleted before form save") from None
                current = storage.read(self.get_object_flow(request, locked))
                if current != expected:
                    raise ConcurrentTransition("Durable state changed before form save")
                save()
                # Edits can invalidate both conditions and permissions.
                self._check_transition(request, method, expected)
            transaction.on_commit(callback, using=using)

        # Keep locks taken in clean() through the form save. The caller
        # submits only if its normal form validation and hooks allow it.
        with transaction.atomic(using=using):
            yield submit


class FSMModelMixin(_ModelBase):
    """Skip deferred fields and ordinary protected states on a default refresh."""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            """Field-name-specific helpers are attached to models dynamically."""
            raise AttributeError(name)

    def refresh_from_db(
        self,
        using: Any = None,
        fields: Any = None,
        from_queryset: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not fields:
            deferred = self.get_deferred_fields()
            fields = [
                field.attname
                for field in self._meta.concrete_fields
                if field.attname not in deferred and not _skip_refresh(field)
            ]
        if from_queryset is not None:
            kwargs["from_queryset"] = from_queryset
        return super().refresh_from_db(using=using, fields=fields, **kwargs)


class ConcurrentTransitionMixin(_ModelBase):
    """Deprecated mixin for optimistic locking on model saves.

    Save in a transaction to roll back other database changes on conflict.
    Only state columns are compared. Durable transitions check for conflicts
    independently of this mixin.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if ConcurrentTransitionMixin in cls.__bases__ and cls.__module__ != "__fake__":
            warnings.warn(
                "ConcurrentTransitionMixin is deprecated. Move optimistic locking "
                "for save() into your application before removing the mixin.",
                DeprecationWarning,
                # Django constructs model classes through ModelBase.__new__().
                stacklevel=3 if issubclass(cls, models.Model) else 2,
            )

    def __init__(self, *args, **kwargs):
        self._fsm_initial_states = {}
        super().__init__(*args, **kwargs)
        self._update_initial_state()

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            """Field-name-specific helpers are attached to models dynamically."""
            raise AttributeError(name)

    @property
    def state_fields(self):
        return tuple(
            field
            for field in self._meta.concrete_fields
            if isinstance(field, FSMFieldMixin)
        )

    def _update_initial_state(self, fields=None):
        for field in self.state_fields:
            if (
                fields is not None
                and field.name not in fields
                and field.attname not in fields
            ):
                continue
            if field.attname in self.__dict__:
                self._fsm_initial_states[field.attname] = self.__dict__[field.attname]

    def _do_update(
        self,
        base_qs,
        using,
        pk_val,
        values,
        update_fields,
        forced_update,
        *args,
        **kwargs,
    ):
        state_fields = [
            field for field in self.state_fields if field.model == base_qs.model
        ]
        missing = [
            field.attname
            for field in state_fields
            if field.attname not in self._fsm_initial_states
        ]
        if missing:
            # Deferred states that have never been observed acquire a baseline
            # at save time. Read them together without loading model attributes.
            initial = base_qs.using(using).filter(pk=pk_val).values(*missing).first()
            if initial is not None:
                self._fsm_initial_states.update(initial)
        state_filter = {
            field.attname: self._fsm_initial_states[field.attname]
            for field in state_fields
            if field.attname in self._fsm_initial_states
        }
        updated = super()._do_update(
            base_qs.filter(**state_filter),
            using,
            pk_val,
            values,
            update_fields,
            forced_update,
            *args,
            **kwargs,
        )
        if not updated and base_qs.using(using).filter(pk=pk_val).exists():
            raise ConcurrentTransition(
                "Cannot save object: its state has changed since it was observed"
            )
        return updated

    def refresh_from_db(
        self,
        using: Any = None,
        fields: Any = None,
        from_queryset: Any = None,
        **kwargs: Any,
    ) -> Any:
        if fields is None:
            refreshed = set(self.__dict__)
            if isinstance(self, FSMModelMixin):
                refreshed.difference_update(
                    field.attname for field in self.state_fields if _skip_refresh(field)
                )
        else:
            fields = frozenset(fields)
            refreshed = fields
        previous = getattr(self, "_fsm_refreshing", False)
        self._fsm_refreshing = True
        if from_queryset is not None:
            kwargs["from_queryset"] = from_queryset
        try:
            result = super().refresh_from_db(using=using, fields=fields, **kwargs)
        finally:
            self._fsm_refreshing = previous
        self._update_initial_state(refreshed)
        return result

    def save(self, *args, **kwargs):
        # Django 5.2 still accepts update_fields as the fourth positional
        # argument; newer Django versions accept it only as a keyword.
        fields = args[3] if len(args) > 3 else kwargs.get("update_fields")
        if fields is not None:
            fields = frozenset(fields)
            if len(args) > 3:
                args = (*args[:3], fields, *args[4:])
            else:
                kwargs["update_fields"] = fields
        elif not self._state.adding:
            fields = set(self.__dict__)
        result = super().save(*args, **kwargs)
        self._update_initial_state(fields)
        return result


RETURN_VALUE = State.RETURN_VALUE
GET_STATE = State.GET_STATE


def transition(
    field: FSMFieldMixin[_FieldMode] | str,
    source: StateValue = "*",
    target: Optional[StateValue] = DEFAULT,
    on_error: Optional[StateValue] = None,
    conditions: Optional[List[Condition[Any]]] = None,
    permission: Optional[Permission[Any] | str] = None,
    custom: Optional[Any] = None,
    *,
    label: Optional[str] = None,
    inputs: _FieldNames = (),
    results: _FieldNames = (),
    guards: Optional[List[_Guard]] = None,
) -> _FieldMode:
    """django-fsm-compatible decorator: ``@transition(field=state, source=..., target=...)``.

    Supports field objects or names, wildcard sources and Django permission
    names. Transition execution follows Viewflow semantics.
    """
    if isinstance(source, (list, tuple, set)):
        source = [State.ANY if value == "*" else value for value in source]
    elif source == "*":
        source = State.ANY
    if target is None:
        target = DEFAULT
    return _field_transition(
        field,
        source,
        target,
        label,
        conditions,
        permission,
        custom,
        on_error,
        inputs,
        results,
        guards,
    )
