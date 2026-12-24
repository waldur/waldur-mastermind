"""Batch-loaded read-only serializer fields, both same-domain and cross-app.

Two layers share one batching engine:

1. **Same-domain ``batch_fields``**: a serializer inheriting
   :class:`BatchFieldsMixin` (or ``AugmentedSerializerMixin``) declares
   ``batch_fields = (FieldBatch(...), ...)`` directly on the class, keeping
   field declarations local without ``AppConfig.ready()`` registration or
   global registry state.
2. **Cross-app ``contributions.register``**: an app that owns data shown on
   another app's serializer (billing's price estimate on an organization, say)
   registers a :class:`Contribution` from its ``AppConfig.ready()`` so the
   upstream app never imports it::

       contributions.register(
           CustomerSerializer,
           Contribution(
               key="billing.price_estimate",
               load=load_customer_price_estimates,
               fields={"billing_price_estimate": Projection(PriceEstimateField())},
           ),
       )

Both layers load data for every object of a response at once. ``load`` is
given the objects the serializer renders (the page of a list, the one object
of a detail view, every nested object across the page) and returns their
values by object key. Rendering then only reads that mapping, so query count
does not grow with page size:

- an object missing from the mapping shows the projection's ``default``; there
  is no per-object fallback query;
- ``load`` runs only when one of the batch's fields is rendered, so a
  ``?field=`` that leaves them out costs nothing;
- ``visible`` turns a batch off for a response (a feature flag, say) without
  loading anything; its fields then show their defaults;
- a row of ``OMIT`` leaves the batch's fields out of that object's
  representation altogether, for data the user may not see;
- ``RenderContext.memo()`` provides response-scoped memoization without
  mutating model instances, ``request``, ``view``, or serializer classes.

A parent that renders objects one at a time, each with a serializer built in
a getter, loads them for the whole page with ``preload()`` first.
"""

from __future__ import annotations

import copy
import functools
from collections.abc import Callable, Generator, Hashable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from operator import attrgetter
from typing import TYPE_CHECKING, Any, cast

from django.core.exceptions import (
    FieldDoesNotExist,
    ImproperlyConfigured,
    ObjectDoesNotExist,
)
from django.db.models import Manager
from rest_framework import serializers
from rest_framework.fields import SkipField

_MISSING = object()


class _Omit:
    def __repr__(self):
        return "OMIT"


# A row that leaves the contribution's fields out of the object's
# representation: what the user is not to know exists, such as a project's
# costs the organization keeps from them.
OMIT: Any = _Omit()


class RenderContext:
    """What a loader may know about the response being rendered."""

    _MEMO_KEY = "_contributions_memo"

    def __init__(self, serializer_context: Mapping[str, Any]):
        # DRF types the context as a Mapping, but keeps it in a dict, which the
        # memo below is written to.
        self._context = cast("dict[str, Any]", serializer_context)

    @property
    def request(self):
        return self._context.get("request")

    @property
    def user(self):
        return getattr(self.request, "user", None)

    @property
    def serializer_context(self) -> dict:
        """The serializer context itself, for a loader that renders nested
        serializers of its own (``NestedCampaignSerializer(..., context=...)``)."""
        return self._context

    def get(self, key: str, default=None):
        """A value the view put in the serializer's context, such as the
        service provider a provider's consumers are listed for."""
        return self._context.get(key, default)

    def memo[V](self, key: Hashable, compute: Callable[[], V]) -> V:
        """``compute()`` once per response: what several loaders (and the
        serializer itself) need, such as the projects the user sees."""
        memo = self._context.setdefault(self._MEMO_KEY, {})
        if key not in memo:
            memo[key] = compute()
        return memo[key]


def _identity(value):
    return value


@dataclass(frozen=True, eq=False)
class Projection[R]:
    """One contributed field: how it is rendered and documented (``field``,
    read-only) and which part of the loaded row it shows (``get``)."""

    field: serializers.Field
    get: Callable[[R], Any] = _identity
    default: Any = None


type Loader[T, R] = Callable[[Sequence[T], RenderContext], Mapping[Any, R]]


# Compared and hashed by identity: one object per registered contribution.
@dataclass(frozen=True, eq=False)
class Contribution[T, R]:
    """Fields read from one batch load.

    ``load(objects, ctx)`` returns ``{obj_key(obj): row}`` for the objects that
    have a row; each projection then reads its value from that row.
    """

    key: str
    load: Loader[T, R]
    fields: Mapping[str, Projection[R]]
    obj_key: Callable[[T], Hashable] = attrgetter("pk")
    visible: Callable[[RenderContext], bool] | None = None

    def __post_init__(self):
        if not self.fields:
            raise ImproperlyConfigured(f"Contribution {self.key} has no fields.")
        for name, projection in self.fields.items():
            if not projection.field.read_only:
                raise ImproperlyConfigured(
                    f"Contribution {self.key}: field {name} must be read-only."
                )


# Semantic alias for same-domain ``batch_fields`` declared directly on a
# serializer class.
FieldBatch = Contribution


class ValueField(serializers.ReadOnlyField):
    """A loaded value rendered as it is, documented in OpenAPI as ``schema``:
    a field or serializer instance, or an OpenAPI schema written out as a
    dict; see ``openapi_extensions``."""

    def __init__(self, schema: serializers.Field | dict, **kwargs):
        self.schema = schema
        kwargs.setdefault("allow_null", getattr(schema, "allow_null", False))
        super().__init__(**kwargs)


@dataclass
class _Loaded:
    # Keys of the objects loaded; None when the contribution is turned off,
    # which stands for every object.
    keys: set | None
    values: dict = field(default_factory=dict)


_LOADED_ATTR = "_contributions_loaded"
_PRELOADED_KEY = "_contributions_preloaded"


def _clash(cls: type, name: str) -> str | None:
    """Why ``cls`` cannot take a contributed field ``name``, or None.

    A field ``cls`` declares, or a concrete model field its ``Meta.fields``
    lists, cannot be replaced. A reverse relation ``Meta.fields`` lists is a
    slot: it keeps the field's place in the response, and the contributed
    field fills it (catalog lists ``partitions`` there for slurm_qos).
    """
    if name in getattr(cls, "_declared_fields", {}):
        return "declares"
    meta = getattr(cls, "Meta", None)
    listed = getattr(meta, "fields", ())
    model = getattr(meta, "model", None)
    if model is None or not isinstance(listed, list | tuple) or name not in listed:
        return None
    try:
        model_field = model._meta.get_field(name)
    except FieldDoesNotExist:
        return None
    return "lists the model field" if model_field.concrete else None


def _class_batches(cls: type) -> list[Contribution]:
    """``batch_fields`` declared directly on ``cls`` and its bases, base-first.

    A subclass may override an inherited ``FieldBatch`` by reusing its ``key``
    (preserving its position). Duplicate keys on the same class remain an error.
    """
    batches: list[Contribution] = []
    index_by_key: dict[str, int] = {}
    for klass in reversed(cls.__mro__):
        raw = klass.__dict__.get("batch_fields")
        if not raw:
            continue
        own_keys: set[str] = set()
        for batch in raw:
            if not isinstance(batch, Contribution):
                raise ImproperlyConfigured(
                    f"{klass.__name__}.batch_fields entries must be "
                    f"FieldBatch/Contribution instances, got {type(batch).__name__}."
                )
            if batch.key in own_keys:
                raise ImproperlyConfigured(
                    f"{klass.__name__} defines duplicate batch_fields key "
                    f"{batch.key!r}."
                )
            own_keys.add(batch.key)
            if batch.key in index_by_key:
                batches[index_by_key[batch.key]] = batch
            else:
                index_by_key[batch.key] = len(batches)
                batches.append(batch)
    return batches


if TYPE_CHECKING:
    _SerializerHost = serializers.Serializer
else:
    _SerializerHost = object


class BatchFieldsMixin(_SerializerHost):
    """Serializer mixin enabling class-level ``batch_fields`` declarations.

    ``AugmentedSerializerMixin`` inherits this mixin, so serializers using
    ``AugmentedSerializerMixin`` get ``batch_fields`` automatically. Plain
    ``Serializer`` / ``ModelSerializer`` subclasses can inherit
    ``BatchFieldsMixin`` directly (place it after ``RestrictedSerializerMixin``
    in the base list so ``?field=`` filtering sees the batch fields).
    """

    batch_fields: tuple[Contribution, ...] = ()

    def get_fields(self):
        fields = super().get_fields()
        registry.extend_fields(cast(serializers.Serializer, self), fields)
        return fields


class Registry:
    def __init__(self):
        # Per target class: each contribution, and whether its subclasses
        # get it too.
        self._own: dict[type, list[tuple[Contribution, bool]]] = {}
        self._resolved: dict[
            type, tuple[tuple[str, Contribution, Projection], ...]
        ] = {}

    def register(
        self,
        target: type[serializers.BaseSerializer],
        *contributions: Contribution,
        subclasses: bool = True,
    ) -> None:
        """Contribute to ``target`` and, unless ``subclasses`` is False, to
        every subclass of it, declared now or later."""
        own = self._own.setdefault(target, [])
        for contribution in contributions:
            if any(c is contribution for c, _ in own):
                # Registering again from a second ready() call changes nothing.
                continue
            if any(c.key == contribution.key for c, _ in own):
                raise ImproperlyConfigured(
                    f"Contribution {contribution.key} is already registered "
                    f"for {target.__name__}."
                )
            own.append((contribution, subclasses))
        self._resolved.clear()
        # Fail at startup, not on the first request, on a name clash.
        for name, contribution, _ in self.bound_fields(target):
            if clash := _clash(target, name):
                raise ImproperlyConfigured(
                    f"{contribution.key} contributes {name}, which "
                    f"{target.__name__} {clash}."
                )

    def bound_fields(
        self, cls: type
    ) -> tuple[tuple[str, Contribution, Projection], ...]:
        """The batch-loaded fields of ``cls``: its own ``batch_fields`` (and
        its bases') in declaration order, followed by registered cross-app
        contributions ordered by contribution key."""
        try:
            return self._resolved[cls]
        except KeyError:
            pass
        own_batches = _class_batches(cls)
        registered = sorted(
            (
                contribution
                for klass in cls.__mro__
                for contribution, subclasses in self._own.get(klass, ())
                if subclasses or klass is cls
            ),
            key=attrgetter("key"),
        )
        seen_keys: dict[str, Contribution] = {}
        for batch in own_batches:
            seen_keys[batch.key] = batch
        for contribution in registered:
            if (
                contribution.key in seen_keys
                and seen_keys[contribution.key] is not contribution
            ):
                raise ImproperlyConfigured(
                    f"{cls.__name__} has both batch_fields and a registered "
                    f"contribution with key {contribution.key!r}."
                )
            seen_keys[contribution.key] = contribution

        seen: dict[str, str] = {}
        bound = []
        for contribution in (*own_batches, *registered):
            for name, projection in contribution.fields.items():
                if name in seen:
                    raise ImproperlyConfigured(
                        f"{cls.__name__}.{name} is contributed by both "
                        f"{seen[name]} and {contribution.key}."
                    )
                if clash := _clash(cls, name):
                    raise ImproperlyConfigured(
                        f"{contribution.key} contributes {name}, which "
                        f"{cls.__name__} {clash}."
                    )
                seen[name] = contribution.key
                bound.append((name, contribution, projection))
        self._resolved[cls] = resolved = tuple(bound)
        return resolved

    def extend_fields(self, serializer: serializers.Serializer, fields: dict) -> None:
        """Add the contributed fields to ``fields`` of ``serializer``; called
        from ``AugmentedSerializerMixin.get_fields()``. A slot keeps its place."""
        for name, contribution, projection in self.bound_fields(type(serializer)):
            if name in fields and (clash := _clash(type(serializer), name)):
                raise ImproperlyConfigured(
                    f"{contribution.key} contributes {name}, which "
                    f"{type(serializer).__name__} {clash}."
                )
            contributed = copy.deepcopy(projection.field)
            # An instance attribute, not a subclass: the field keeps its own
            # class, which is what drf-spectacular documents it by.
            cast(Any, contributed).get_attribute = functools.partial(
                _get_attribute, contributed, contribution, projection
            )
            fields[name] = contributed

    @contextmanager
    def override(self) -> Generator[Registry]:
        """Register contributions for one test and drop them afterwards."""
        saved = {target: list(own) for target, own in self._own.items()}
        try:
            yield self
        finally:
            self._own = saved
            self._resolved.clear()


registry = Registry()
register = registry.register


def preload(serializer_class: type, objects: Iterable, context: dict) -> None:
    """Load the contributions of ``serializer_class`` for ``objects`` that a
    parent renders one at a time, each with a serializer of its own built in
    a getter (``OrderDetailsSerializer(order, context=self.context).data``).

    Such a serializer is a root of one object, so it cannot see the others.
    It shares the parent's context, though, and reads what is loaded here.
    """
    objects = list(objects)
    if not objects:
        return
    ctx = RenderContext(context)
    store = context.setdefault(_PRELOADED_KEY, {})
    for contribution in dict.fromkeys(
        contribution for _, contribution, _ in registry.bound_fields(serializer_class)
    ):
        if contribution.visible is not None and not contribution.visible(ctx):
            values = {}
        else:
            values = contribution.load(objects, ctx)
        loaded = store.setdefault(contribution, {})
        for obj in objects:
            key = contribution.obj_key(obj)
            loaded[key] = values.get(key, _MISSING)


def _get_attribute(field, contribution: Contribution, projection: Projection, obj):
    row = _row(field.parent, contribution, obj)
    if row is _MISSING:
        return projection.default
    if row is OMIT:
        # Serializer.to_representation() leaves a skipped field out.
        raise SkipField
    return projection.get(row)


def _row(row_serializer, contribution: Contribution, obj):
    preloaded = row_serializer.context.get(_PRELOADED_KEY, {}).get(contribution)
    if preloaded is not None:
        key = contribution.obj_key(obj)
        if key in preloaded:
            return preloaded[key]
    # Kept on the serializer that renders the rows: a list renders every row
    # with one child serializer, so the batch is loaded once per response.
    cache = vars(row_serializer).setdefault(_LOADED_ATTR, {})
    loaded = cache.get(contribution)
    ctx = RenderContext(row_serializer.context)
    if loaded is None:
        if contribution.visible is not None and not contribution.visible(ctx):
            loaded = _Loaded(keys=None)
        else:
            objects = _rendered_objects(row_serializer)
            loaded = _Loaded(keys={contribution.obj_key(o) for o in objects})
            if objects:
                loaded.values.update(contribution.load(objects, ctx))
        cache[contribution] = loaded
    key = contribution.obj_key(obj)
    if loaded.keys is not None and key not in loaded.keys:
        # Rendered outside the response it belongs to, by a direct
        # to_representation() call: load it alone.
        loaded.keys.add(key)
        loaded.values.update(contribution.load([obj], ctx))
    return loaded.values.get(key, _MISSING)


def rendered_objects(row_serializer) -> list:
    """Every object ``row_serializer`` renders in this response: walk down
    from the root's instance along the fields that lead to it."""
    path = []
    node = row_serializer
    while node.parent is not None:
        path.append(node)
        node = node.parent
    root = node
    if isinstance(root, serializers.ListSerializer):
        objects = list(_items(root.instance))
    else:
        objects = [] if root.instance is None else [root.instance]

    for node in reversed(path):
        parent = node.parent
        if isinstance(parent, serializers.ListSerializer) and node is parent.child:
            continue
        nested = []
        for obj in objects:
            try:
                value = node.get_attribute(obj)
            except (AttributeError, KeyError, ObjectDoesNotExist, SkipField):
                continue
            if value is None:
                continue
            if isinstance(node, serializers.ListSerializer):
                nested.extend(_items(value))
            else:
                nested.append(value)
        objects = nested
    return objects


_rendered_objects = rendered_objects


def _items(value) -> Iterable:
    if value is None:
        return ()
    if isinstance(value, Manager):
        return value.all()
    return value
