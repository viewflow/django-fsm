"""Django storage adapter for the standalone persistent State protocol."""

from __future__ import annotations

from copy import deepcopy
from functools import wraps

from django.core.exceptions import ImproperlyConfigured
from django.db import models, router, transaction
from django.db.models.signals import post_init, post_save, pre_save

from .base import _require_sync
from .persistence import StateData


def _snapshot(sender, instance, update_fields=None, **kwargs):
    """Remember loaded values, never alias an in-place edit to a JSON field."""
    original = instance.__dict__.setdefault("_fsm_original", {})
    for field in sender._meta.local_concrete_fields:
        name = field.attname
        if name in instance.__dict__ and (
            update_fields is None
            or name in update_fields
            or field.name in update_fields
        ):
            original[name] = deepcopy(instance.__dict__[name])


def _protect_save(sender, instance, update_fields, raw, **kwargs):
    if raw or (instance._state.adding and update_fields is None):
        return
    if update_fields is None or sender._fsm_columns.intersection(update_fields):
        raise ValueError(
            "Use a transition to save persistent state, or save(update_fields=...) "
            "for unrelated fields"
        )


def prepare_model(sender, **kwargs):
    """Install companion columns once, after all user fields have been bound."""
    opts = sender._meta
    # Historical models already contain the columns as separate migration fields.
    if sender.__module__ == "__fake__":
        return
    from .fields import FSMField

    columns = set()
    for field in tuple(opts.local_concrete_fields):
        if not isinstance(field, FSMField) or not field.persistent:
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

    # Django doesn't emit a signal for refresh_from_db (including deferred reads).
    refresh = sender.refresh_from_db

    @wraps(refresh)
    def refresh_from_db(self, using=None, fields=None, **kw):
        if fields is not None:
            fields = tuple(fields)
        self._fsm_loading = True
        try:
            result = refresh(self, using=using, fields=fields, **kw)
        finally:
            self._fsm_loading = False
        _snapshot(sender, self, fields)
        return result

    sender.refresh_from_db = refresh_from_db


def record(field, obj) -> StateData:
    name = field.attname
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


def _business_fields(model):
    return {
        field.attname
        for field in model._meta.local_concrete_fields
        if not field.primary_key
        and not field.generated
        and field.attname not in model._fsm_columns
    }


def selection(model, transition):
    fields = _business_fields(model)

    def resolve(names):
        if names is None:
            return set(fields)
        if isinstance(names, str) or not isinstance(names, (list, tuple)):
            raise TypeError("Expected a list or tuple of local field names")
        unknown = set(names).difference(fields)
        if unknown:
            raise ValueError(f"Expected local business fields, got {unknown}")
        return set(names)

    inputs = resolve(transition.inputs)
    results = resolve(transition.results)
    return inputs | results, results


def write_database(obj):
    if obj._state.adding or obj.pk is None:
        raise ValueError("Save the model before running a persistent transition")
    if obj._meta.parents or len(obj._meta.pk_fields) != 1:
        raise ValueError(
            "Persistent transitions require a single table and primary key"
        )
    using = router.db_for_write(type(obj), instance=obj)
    if using != obj._state.db:
        raise ValueError(
            "Load the instance from the write database before transitioning"
        )
    if not transaction.get_autocommit(using):
        raise RuntimeError("Run persistent transitions outside a database transaction")
    return using


def store(field, obj, previous, current, transition):
    from .fields import ConcurrentTransition

    using = write_database(obj)
    model = type(obj)
    descriptor = getattr(model, transition)._descriptor
    rule = descriptor.get_transition(previous.value)
    compared, results = selection(model, rule)
    original = obj._fsm_original
    expected = _columns(field.attname, previous)
    expected[obj._meta.pk.attname] = obj.pk
    if any(
        name not in original or original[name] != value
        for name, value in expected.items()
    ):
        raise ConcurrentTransition("Persistent identity changed on the instance")

    changes = _columns(field.attname, current)
    for name in compared:
        if name not in original or name not in obj.__dict__:
            raise ValueError(f"Load {name} before running a persistent transition")
        value = obj.__dict__[name]
        if original[name] is None:
            # JSONField treats an exact None lookup as JSON null, not SQL NULL.
            expected[name + "__isnull"] = True
        else:
            if hasattr(original[name], "resolve_expression"):
                raise ValueError(
                    f"Reload {name} before running a persistent transition"
                )
            expected[name] = original[name]
        if value != original[name]:
            if name not in results or current.key is not None:
                raise ConcurrentTransition(f"Input {name} changed")
            if hasattr(value, "resolve_expression"):
                raise ValueError("Persistent results must be concrete values")
            changes[name] = value

    # Bypass default manager joins. A joined UPDATE may put the version check
    # in a snapshot subquery, allowing two waiting PostgreSQL writers to win.
    rows = models.QuerySet(model=model, using=using).filter(**expected)
    if descriptor.row_guard is not None:
        condition = _require_sync(descriptor.row_guard(obj), "a synchronous guard")
        if not isinstance(condition, models.Exists):
            raise TypeError("A persistent guard must return Exists")
        rows = rows.filter(condition)

    # Even an Exists can introduce a join through OuterRef("parent__field").
    if rows.query.count_active_tables() != 1:
        raise ValueError("Persistent updates cannot join related tables")

    with transaction.atomic(using=using, durable=True):
        if rows.update(**changes) != 1:
            raise ConcurrentTransition("Persistent state or inputs changed")
        if current.key is None and descriptor.commit_hook is not None:
            _require_sync(descriptor.commit_hook(obj), "a synchronous commit hook")

    obj.__dict__.update(changes)
    original.update(deepcopy(changes))
