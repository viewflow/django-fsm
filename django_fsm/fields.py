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
from copy import deepcopy
from functools import partial, partialmethod, wraps
from typing import Any, Callable, List, Optional, TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.core.exceptions import ImproperlyConfigured
from django.core.files import File
from django.db import models, router, transaction
from django.db.models.functions import Cast
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import class_prepared, post_init, post_save, pre_save

from .base import (
    DEFAULT,
    _DurableMethod,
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
from .persistence import StateData
from .this_object import ThisObject, this
from .typing import Condition, Permission
from .signals import post_transition, pre_transition

if TYPE_CHECKING:
    # These mixins use Django's APIs but must stay plain mixins at runtime.
    from django.db.models import Field as _FieldBase, Model as _ModelBase
else:
    _FieldBase = _ModelBase = object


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


class ConcurrentTransition(Exception):
    """The persisted state changed after this model observed it."""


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


_Guard = Callable[[Any], models.Exists] | ThisObject


class _FSMTransition(Transition):
    def __init__(
        self, *args, on_error=None, inputs=None, results=None, guards=None, **kwargs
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


class _DurableFieldMethod(_DurableMethod):
    # One conditional update can apply only one transition's guards and hook.
    def _is_active(self) -> bool:
        persistence = self._state._persistence
        assert persistence is not None
        return persistence.current(self._instance) is not None

    def _current_transition(self) -> Optional[Transition]:
        return None if self._is_active() else super()._current_transition()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._is_active():
            raise TransitionNotAllowed(
                "Cannot nest transitions on the same durable FSMField"
            )
        return super().__call__(*args, **kwargs)

    class Wrapper(TransitionBoundMethod.Wrapper):
        def lookup(self):
            obj = self.parent._instance
            _write_database(obj)
            super().lookup()
            _field_selection(type(obj), self.transition)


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
            field._state._check_sync(self._func, "transition")
            for rule in self.get_transitions():
                field._state._check_transition_hooks(rule.conditions, rule.target)
                if rule.on_error is not None:
                    raise TypeError(
                        "Use reconcile(via=...) instead of on_error with durable transitions"
                    )
            return _DurableFieldMethod(field._state, self._func, self, instance)
        if self.commit_hook or any(
            isinstance(rule, _FSMTransition)
            and (rule.inputs is not None or rule.results is not None or rule.guards)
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
):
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

    return decorate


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


class FSMFieldMixin(_FieldBase):
    """State stored in a Django column, with optional assignment protection.

    ``protected=True`` blocks reassignment after initialization. Transitions
    write through the state adapter instead. ``enforce_initial=True`` checks
    inserted rows against the field default, including ``bulk_create()``.
    Raw SQL and fixture loading bypass that check. On FSMField, ``durable=True``
    saves the operation key before external work and commits transition
    results with the state. All three options default to False and are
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
        self, cls: type, name: str, private_only: bool = False, **kwargs: Any
    ) -> None:
        super().contribute_to_class(cls, name, private_only=private_only, **kwargs)
        setattr(cls, self.attname, self)
        if self.durable:
            class_prepared.connect(_prepare_durable_model, sender=cls)
        for prefix, helper in (
            ("get_all", get_all_FIELD_transitions),
            ("get_available", get_available_FIELD_transitions),
            ("get_available_user", get_available_user_FIELD_transitions),
        ):
            setattr(
                cls, f"{prefix}_{name}_transitions", partialmethod(helper, field=self)
            )

    def ready(self, value):
        """Filter fresh work. A competing worker may still win the claim."""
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
            raise AttributeError(
                f"Direct assignment to '{self.attname}' is not allowed;"
                " use a transition method instead"
            )
        self.set_state(instance, value)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        if self.durable and not add and hasattr(model_instance, "_fsm_columns"):
            if model_instance._state.adding:
                raise ValueError(
                    "Use objects.create() or save(force_insert=True) to create a "
                    "durable model with an explicit primary key"
                )
            raise ValueError("Durable state can only be updated by a transition")
        value = super().pre_save(model_instance, add)
        if self.enforce_initial and add and value != self.get_default():
            raise NonInitialStateOnCreate(self, value)
        return value

    def transition(
        self,
        source: StateValue,
        target: Optional[StateValue] = DEFAULT,
        label: Optional[str] = None,
        conditions: Optional[List[Condition]] = None,
        permission: Optional[Permission | str] = DEFAULT,
        custom: Optional[Any] = None,
        on_error: Optional[StateValue] = None,
        *,
        inputs: Optional[List[str]] = None,
        results: Optional[List[str]] = None,
        guards: Optional[List[_Guard]] = None,
    ) -> Any:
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


class FSMField(FSMFieldMixin, models.CharField):
    """A character state column. Use ``durable=True`` for recoverable transitions."""

    def __init__(self, *args: Any, durable: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 50)
        super().__init__(*args, durable=durable, **kwargs)


class FSMIntegerField(FSMFieldMixin, models.IntegerField):
    """An integer state column with the same transition API as FSMField."""


class FSMKeyField(FSMFieldMixin, models.ForeignKey):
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


def _snapshot_value(value):
    if isinstance(value, File):
        return value.name
    if isinstance(value, memoryview):
        if value.readonly and isinstance(value.obj, bytes):
            return value
        return bytes(value)
    if value is None or type(value) in (str, bytes, int, float, bool):
        return value
    return deepcopy(value)


class _PendingSave:
    """Django drops this callback on rollback, including savepoint rollback."""

    def __init__(self, original, values):
        self.original = original
        self.values = values

    def __call__(self):
        self.original.update(self.values)


def _snapshot(sender, instance, update_fields=None, using=None, **kwargs):
    """Remember loaded values, never alias an in-place edit to a JSON field."""
    original = instance.__dict__.setdefault("_fsm_original", {})
    values = {}
    for field in sender._meta.local_concrete_fields:
        name = field.attname
        if name in instance.__dict__ and (
            update_fields is None
            or name in update_fields
            or field.name in update_fields
        ):
            values[name] = _snapshot_value(instance.__dict__[name])

    # Under manual transaction management even the outer atomic() is only a
    # savepoint. Its callback could overwrite a later save outside that block.
    db = transaction.get_connection(using) if using is not None else None
    if db is not None and db.in_atomic_block and db.commit_on_exit:
        instance._fsm_pending = True
        transaction.on_commit(_PendingSave(original, values), using=using)
    else:
        original.update(values)


def _protect_save(sender, instance, update_fields, raw, **kwargs):
    if raw or (instance._state.adding and update_fields is None):
        return
    if update_fields is None or sender._fsm_columns.intersection(update_fields):
        raise ValueError(
            "Only transitions can update durable state and operation fields"
        )


def _prepare_durable_model(sender, **kwargs):
    """Install companion columns once, after all user fields have been bound."""
    opts = sender._meta
    # Historical models already contain the columns as separate migration fields.
    if sender.__module__ == "__fake__":
        return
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

    sender._fsm_columns = frozenset(columns)
    post_init.connect(_snapshot, sender=sender)
    post_save.connect(_snapshot, sender=sender)
    pre_save.connect(_protect_save, sender=sender)

    # Django turns an implicit save() on a deferred instance into a partial
    # save before calling save_base(). Remember which calls were implicit.
    save = sender.save

    @wraps(save)
    def save_deferred(self, *args, **kwargs):
        fields = args[3] if len(args) > 3 else kwargs.get("update_fields")
        if fields is not None or self._state.adding or not self.get_deferred_fields():
            return save(self, *args, **kwargs)
        self._fsm_deferred_save = True
        try:
            return save(self, *args, **kwargs)
        finally:
            del self._fsm_deferred_save

    sender.save = save_deferred
    save_base = sender.save_base

    @wraps(save_base)
    def save_changes(
        self,
        raw=False,
        force_insert=False,
        force_update=False,
        using=None,
        update_fields=None,
    ):
        # A custom save() has now populated any derived fields.
        if (
            not raw
            and not self._state.adding
            and type(self) is sender
            and (update_fields is None or getattr(self, "_fsm_deferred_save", False))
        ):
            using = using or router.db_for_write(sender, instance=self)
            changed = _changed_fields(self, using)
            if update_fields is not None:
                # A custom save() can specify a ForeignKey by name or attname.
                changed.intersection_update(
                    opts.get_field(name).attname for name in update_fields
                )
            if not changed:
                return
            update_fields = frozenset(changed)
        return save_base(
            self,
            raw=raw,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    sender.save_base = save_changes

    # Django doesn't emit a signal for refresh_from_db (including deferred reads).
    refresh = sender.refresh_from_db

    @wraps(refresh)
    def refresh_from_db(self, using=None, fields=None, **kw):
        if getattr(self, "_fsm_committing", False):
            raise ValueError("Do not refresh the instance inside its commit hook")
        if fields is not None:
            fields = tuple(fields)
        self._fsm_loading = True
        try:
            result = refresh(self, using=using, fields=fields, **kw)
        finally:
            self._fsm_loading = False
        _snapshot(sender, self, fields, using=using or self._state.db)
        return result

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
    fields = {
        field.attname: field
        for field in model._meta.local_concrete_fields
        if not field.primary_key
        and not field.generated
        and field.attname not in model._fsm_columns
    }

    def resolve(names):
        if names is None:
            return {
                name
                for name, field in fields.items()
                if not isinstance(field, (models.FileField, models.BinaryField))
            }
        if isinstance(names, str) or not isinstance(names, (list, tuple)):
            raise TypeError("Expected a list or tuple of local field names")
        unknown = set(names).difference(fields)
        if unknown:
            raise ValueError(f"Expected local business fields, got {unknown}")
        return set(names)

    inputs = resolve(transition.inputs)
    results = resolve(transition.results)
    return inputs | results, results


def _write_database(obj):
    if obj._state.adding or obj.pk is None:
        raise ValueError("Save the model before running a durable transition")
    if obj._meta.proxy:
        raise ValueError("Durable transitions are unsupported on proxy models")
    if obj._meta.parents or len(obj._meta.pk_fields) != 1:
        raise ValueError("Durable transitions require a single table and primary key")
    using = router.db_for_write(type(obj), instance=obj)
    if using != obj._state.db:
        raise ValueError(
            "Load the instance from the write database before transitioning"
        )
    if not transaction.get_autocommit(using):
        raise RuntimeError("Run durable transitions outside a database transaction")
    return using


def _same_json(left, right):
    """Compare nested JSON without treating false as 0 or true as 1."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_json(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right)
        )
    return left == right


def _same_value(field, left, right):
    if isinstance(field, models.FileField) and isinstance(left, File):
        return getattr(left, "_committed", False) and left.name == right
    if isinstance(field, models.JSONField):
        return _same_json(left, right)
    return left == right


def _changed_fields(obj, using):
    original = obj._fsm_original
    # A successful inner atomic() leaves its callbacks queued until the
    # outer commit. Only pending writes on this connection are visible.
    if getattr(obj, "_fsm_pending", False):
        pending = {}
        for _, callback, _ in transaction.get_connection(using).run_on_commit:
            if isinstance(callback, _PendingSave) and callback.original is original:
                pending.update(callback.values)
        if pending:
            original = original | pending
        elif transaction.get_autocommit(using) and using == obj._state.db:
            del obj._fsm_pending
    changed = set()
    timestamps = set()
    for field in obj._meta.local_concrete_fields:
        name = field.attname
        if isinstance(field, FSMField) and field.durable:
            persistence = field._state._persistence
            if persistence and persistence.current(obj) is not None:
                raise ValueError("Do not call save() during a durable transition")
        if field.primary_key or field.generated or name in obj._fsm_columns:
            continue
        if getattr(field, "auto_now", False) and name in obj.__dict__:
            timestamps.add(name)
        if name in obj.__dict__ and (
            name not in original
            or not _same_value(field, obj.__dict__[name], original[name])
        ):
            changed.add(name)
    return changed | timestamps if changed else changed


def _retry_sqlite_update(rows, expected, changes):
    """Retry a conditional update if only the SQLite text representation differs."""
    if transaction.get_connection(rows.db).vendor != "sqlite":
        return False
    text_types = (models.DateTimeField, models.TimeField, models.JSONField)
    fields = {
        field.attname: field
        for field in rows.model._meta.local_concrete_fields
        if field.attname in expected and isinstance(field, text_types)
    }
    if not fields:
        return False

    # Keep the version, claim, guards and all other inputs on both queries.
    other = {name: value for name, value in expected.items() if name not in fields}
    rows = rows.filter(**other)
    as_text = [Cast(name, models.TextField()) for name in fields]
    stored = rows.order_by("pk").values_list(*fields, *as_text).first()
    if stored is None:
        return False

    values, texts = stored[: len(fields)], stored[len(fields) :]
    exact = {}
    for (name, field), value, text in zip(fields.items(), values, texts):
        if not _same_value(field, value, expected[name]):
            return False
        # Pass the stored text through without re-encoding it.
        exact[name] = models.Value(text)
    return rows.filter(**exact).update(**changes) == 1


def _store_state(field, obj, previous, current, transition):
    using = _write_database(obj)
    model = type(obj)
    execution = field._state._persistence.current(obj)
    descriptor = execution.descriptor
    rule = descriptor.get_transition(previous.value)
    compared, results = _field_selection(model, rule)
    original = obj._fsm_original
    expected = _columns(field.attname, previous)
    if any(
        name not in original or original[name] != value
        for name, value in expected.items()
    ):
        raise ValueError("State or operation metadata changed on the instance")

    changes = _columns(field.attname, current)
    for column in model._meta.local_concrete_fields:
        if isinstance(column, models.FileField):
            file = obj.__dict__.get(column.attname)
            if isinstance(file, File) and not getattr(file, "_committed", False):
                raise ValueError(
                    f"Save {column.name} before running a durable transition"
                )
    nulls = models.Q()
    for name in compared:
        if name not in original or name not in obj.__dict__:
            raise ValueError(f"Load {name} before running a durable transition")
        value = obj.__dict__[name]
        column = model._meta.get_field(name)
        if original[name] is None:
            # SQL NULL and JSON null both load as Python None.
            match = models.Q(**{name + "__isnull": True})
            if isinstance(column, models.JSONField):
                json_null = models.JSONNull() if hasattr(models, "JSONNull") else None
                match |= models.Q(**{name: json_null})
            nulls &= match
        else:
            if hasattr(original[name], "resolve_expression"):
                raise ValueError(f"Reload {name} before running a durable transition")
            expected[name] = original[name]
        if not _same_value(column, value, original[name]):
            if current.key is not None:
                raise ValueError(f"Read the operation key before changing {name}")
            if name not in results:
                raise ValueError(f"Changed field {name} is not a transition result")
            if hasattr(value, "resolve_expression"):
                raise ValueError("Transition results must be concrete values")
            changes[name] = value.name if isinstance(value, File) else value

    # Bypass default manager joins. A joined UPDATE may put the version check
    # in a snapshot subquery, allowing two waiting PostgreSQL writers to win.
    rows = models.QuerySet(model=model, using=using).filter(nulls, pk=obj.pk)
    for guard in rule.guards:
        condition = _require_sync(
            this.resolve(model, guard)(obj), "a synchronous guard"
        )
        if not isinstance(condition, models.Exists):
            raise TypeError("A transition guard must return Exists")
        rows = rows.filter(condition)

    # Even an Exists can introduce a join through OuterRef("parent__field").
    matched = rows.filter(**expected)
    if matched.query.count_active_tables() != 1:
        raise ValueError("Durable updates cannot join related tables")

    # Freeze the actual values to be written before hooks can mutate them.
    snapshot = {name: _snapshot_value(value) for name, value in changes.items()}

    def sync_instance():
        obj.__dict__.update(changes)
        original.update(snapshot)
        if isinstance(obj, ConcurrentTransitionMixin):
            obj._update_initial_state((field.attname,))

    with transaction.atomic(using=using, durable=True):
        if matched.update(**changes) != 1 and not _retry_sqlite_update(
            rows, expected, changes
        ):
            raise ConcurrentTransition("Durable state or inputs changed")
        # Run first, even when an application callback subsequently raises.
        transaction.on_commit(sync_instance, using=using)
        if current.key is None and descriptor.commit_hook is not None:
            obj._fsm_committing = True
            try:
                _require_sync(descriptor.commit_hook(obj), "a synchronous commit hook")
            finally:
                del obj._fsm_committing
            if transaction.get_rollback(using):
                raise transaction.TransactionManagementError(
                    "The commit hook marked the transaction for rollback"
                )


def _skip_refresh(field):
    # A durable model compares ordinary protected fields in its row snapshot too.
    return (
        isinstance(field, FSMFieldMixin)
        and field.protected
        and not hasattr(field.model, "_fsm_columns")
    )


class _ModelFlowMixin:
    """Bind admin and Viewflow actions to a flow class or a durable model."""

    flow_state: Any = None

    def get_flow_state(self, request):
        # A model field is a descriptor. Do not bind it to the view.
        field = inspect.getattr_static(self, "flow_state")
        if isinstance(field, FSMFieldMixin):
            if not field.durable:
                raise ImproperlyConfigured(
                    "Direct model actions require a durable FSMField"
                )
            return StateDescriptor(field._state, field.model)
        if self.flow_state is None:
            raise ValueError("flow_state attribute is not defined.")
        return self.flow_state

    def get_object_flow(self, request, obj):
        state = self.get_flow_state(request)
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
        if self.get_flow_state(request)._state._persistence:
            return queryset.using(router.db_for_write(queryset.model))
        return queryset

    def _submit_durable(self, obj, form, method, save):
        # The form's snapshot must be committed before the first claim.
        # on_commit also respects an enclosing ATOMIC_REQUESTS transaction.
        using = router.db_for_write(type(obj), instance=obj)
        with transaction.atomic(using=using):
            if form.has_changed():
                save()
            transaction.on_commit(method, using=using)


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
    """Compare observed FSM states in the UPDATE predicate before saving.

    Save in a transaction to roll back other database changes on conflict.
    Only state columns are compared; this is not a general model version.
    """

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
    field: FSMFieldMixin | str,
    source: StateValue = "*",
    target: Optional[StateValue] = DEFAULT,
    on_error: Optional[StateValue] = None,
    conditions: Optional[List[Condition]] = None,
    permission: Optional[Permission | str] = None,
    custom: Optional[Any] = None,
    *,
    label: Optional[str] = None,
    inputs: Optional[List[str]] = None,
    results: Optional[List[str]] = None,
    guards: Optional[List[_Guard]] = None,
) -> Any:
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
