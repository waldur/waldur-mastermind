"""Filters and orderings one app contributes to another app's FilterSet.

An app that owns data used to filter or order another app's resource (proposal's
``from_award`` on an order, billing's ``o=estimated_cost`` on a project, say)
registers a ``FilterContribution`` for that resource's ``FilterSet`` from its
``AppConfig.ready()``. The target's own app names none of them::

    filter_contributions.register(
        OrderFilter,
        FilterContribution(
            key="proposal.award",
            filters={
                "from_award": django_filters.BooleanFilter(
                    method=filter_orders_from_award,
                    label="Orders from awarded proposals",
                ),
            },
        ),
    )

A target ``FilterSet`` inherits :class:`ContributedFilterSet`, whose
``base_filters`` dynamically merges its own filters with every contribution
registered for it (and its bases, unless ``subclasses=False``). Because
``django-filter``, ``drf-spectacular``, and :class:`FacetsMixin` all read
``FilterSet.base_filters``, contributed filters and orderings work natively
with standard ``DjangoFilterBackend``, OpenAPI schema generation, and facets:

- contributed filters are real ``django_filters.Filter`` instances (proper
  validation, ``BooleanFilter``, ``RelatedUUIDFilter``, etc.);
- contributed static orderings extend the target's ``o`` ``OrderingFilter``
  in place, producing a single unified ``o`` enum in OpenAPI;
- contributed prefix orderings (e.g. ``o=offering:<uuid>``) work with
  :class:`ContributedOrderingFilter` (and on ``FilterSet`` ``o`` filters);
- filters and orderings are ordered deterministically by contribution ``key``,
  not by ``INSTALLED_APPS`` loading order;
- name or ordering-key clashes fail at registration time
  (``ImproperlyConfigured``), not silently at request time;
- tests isolate registrations with ``with filter_contributions.registry.override():``.
"""

from __future__ import annotations

import copy
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import django_filters
from django.core.exceptions import ImproperlyConfigured
from django.db.models import F, QuerySet
from django.forms.utils import pretty_name
from django_filters.constants import EMPTY_VALUES
from django_filters.filterset import FilterSetMetaclass
from rest_framework import filters as rf_filters

NullOrder = Literal["smallest", "last", "first"] | None


class FilterContext:
    """What a contributed filter or ordering may know about the request."""

    def __init__(
        self,
        filterset: django_filters.FilterSet | None = None,
        *,
        request: Any = None,
        view: Any = None,
    ):
        self.filterset = filterset
        self._request = request
        self._view = view

    @property
    def request(self) -> Any:
        if self._request is not None:
            return self._request
        return getattr(self.filterset, "request", None)

    @property
    def user(self) -> Any:
        return getattr(self.request, "user", None)

    @property
    def view(self) -> Any:
        if self._view is not None:
            return self._view
        parser_context = getattr(self.request, "parser_context", None)
        if isinstance(parser_context, dict):
            return parser_context.get("view")
        return None


class _ContextMethod:
    """Marker wrapping a filter callable ``(queryset, name, value, ctx) -> queryset``."""

    def __init__(self, fn: Callable[[QuerySet, str, Any, FilterContext], QuerySet]):
        self.fn = fn
        self.__wrapped__ = fn

    def __call__(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return self.fn(queryset, name, value, FilterContext())


def with_context(
    fn: Callable[[QuerySet, str, Any, FilterContext], QuerySet],
) -> _ContextMethod:
    """Wrap a filter callable so it receives a :class:`FilterContext` as its 4th arg."""
    return _ContextMethod(fn)


class _BoundContextFilterMethod:
    """Replaces ``Filter.filter`` on a contributed filter whose method used ``with_context``."""

    def __init__(
        self,
        filter_instance: django_filters.Filter,
        fn: Callable[[QuerySet, str, Any, FilterContext], QuerySet],
    ):
        self.f = filter_instance
        self.fn = fn

    def __call__(self, qs: QuerySet, value: Any) -> QuerySet:
        if value in EMPTY_VALUES:
            return qs
        return self.fn(
            qs,
            self.f.field_name or "",
            value,
            FilterContext(getattr(self.f, "parent", None)),
        )


@dataclass(frozen=True)
class OrderContribution:
    """One static ordering key contributed to a FilterSet's ``o`` parameter.

    ``annotate(queryset, ctx)`` returns the queryset annotated with
    ``field_name`` (defaulting to the ordering key), or ``None`` to leave the
    queryset unchanged for this term.

    ``null_order`` controls NULL placement:
    - ``"smallest"`` (matches ``core_utils.order_with_nulls``): NULLs first
      ascending, NULLs last descending;
    - ``"last"``: NULLs always last;
    - ``"first"``: NULLs always first;
    - ``None``: database default.
    """

    annotate: Callable[[QuerySet, FilterContext], QuerySet | None]
    field_name: str | None = None
    label: str | None = None
    null_order: NullOrder = None


@dataclass(frozen=True)
class PrefixOrderContribution:
    """A dynamic ordering key family matched by prefix, e.g. ``offering:<uuid>``.

    ``resolve(queryset, suffix, ctx)`` returns ``(annotated_queryset, field_name)``
    or ``None`` if ``suffix`` is invalid / ignored.
    """

    resolve: Callable[[QuerySet, str, FilterContext], tuple[QuerySet, str] | None]
    null_order: NullOrder = None


def _order_expression(field_name: str, descending: bool, null_order: NullOrder) -> Any:
    if null_order == "smallest":
        return (
            F(field_name).desc(nulls_last=True)
            if descending
            else F(field_name).asc(nulls_first=True)
        )
    if null_order == "last":
        return (
            F(field_name).desc(nulls_last=True)
            if descending
            else F(field_name).asc(nulls_last=True)
        )
    if null_order == "first":
        return (
            F(field_name).desc(nulls_first=True)
            if descending
            else F(field_name).asc(nulls_first=True)
        )
    return f"-{field_name}" if descending else field_name


@dataclass(frozen=True, eq=False)
class FilterContribution:
    """Filters and/or orderings contributed by one app to another's FilterSet."""

    key: str
    filters: Mapping[str, django_filters.Filter] = field(default_factory=dict)
    orderings: Mapping[str, OrderContribution] = field(default_factory=dict)
    prefix_orderings: Mapping[str, PrefixOrderContribution] = field(
        default_factory=dict
    )

    def __post_init__(self):
        if not self.key:
            raise ImproperlyConfigured("FilterContribution.key must be non-empty.")
        if not (self.filters or self.orderings or self.prefix_orderings):
            raise ImproperlyConfigured(
                f"FilterContribution {self.key!r} must declare at least one "
                f"filter, ordering, or prefix_ordering."
            )
        for name, flt in self.filters.items():
            if not isinstance(flt, django_filters.Filter):
                raise ImproperlyConfigured(
                    f"{self.key}.{name} must be a django_filters.Filter instance."
                )
            if isinstance(flt, django_filters.OrderingFilter):
                raise ImproperlyConfigured(
                    f"{self.key}.{name}: contribute ordering keys via "
                    f"FilterContribution.orderings instead of an OrderingFilter."
                )
            if isinstance(flt.method, str):
                raise ImproperlyConfigured(
                    f"{self.key}.{name}: contributed filter method must be a "
                    f"callable, not a method name string ({flt.method!r})."
                )
        for key in self.orderings:
            if not key or key.startswith("-"):
                raise ImproperlyConfigured(
                    f"{self.key}: ordering key {key!r} must be a non-empty "
                    f"ascending parameter name."
                )
        for prefix in self.prefix_orderings:
            if not prefix or prefix.startswith("-"):
                raise ImproperlyConfigured(
                    f"{self.key}: prefix ordering {prefix!r} must be a non-empty "
                    f"ascending prefix."
                )


if TYPE_CHECKING:
    _OrderingFilterHost = django_filters.OrderingFilter
else:
    _OrderingFilterHost = object


class _ContributedOrderingFilterMixin(_OrderingFilterHost):
    """Runtime ``OrderingFilter`` extension that runs contributed orderings."""

    _contributed_orderings: dict[str, OrderContribution]
    _contributed_prefix_orderings: dict[str, PrefixOrderContribution]

    def filter(self, qs: QuerySet, value: Any) -> QuerySet:
        if value in EMPTY_VALUES:
            return qs

        ctx = FilterContext(getattr(self, "parent", None))
        ordering: list[Any] = []
        for param in value:
            if param in EMPTY_VALUES:
                continue
            descending = param.startswith("-")
            key = param[1:] if descending else param

            if key in self._contributed_orderings:
                spec = self._contributed_orderings[key]
                annotated = spec.annotate(qs, ctx)
                if annotated is None:
                    continue
                qs = annotated
                col = spec.field_name or key
                ordering.append(_order_expression(col, descending, spec.null_order))
                continue

            matched_prefix = _match_prefix(key, self._contributed_prefix_orderings)
            if matched_prefix is not None:
                prefix, prefix_spec = matched_prefix
                resolved = prefix_spec.resolve(qs, key[len(prefix) :], ctx)
                if resolved is None:
                    continue
                qs, col = resolved
                ordering.append(
                    _order_expression(col, descending, prefix_spec.null_order)
                )
                continue

            val = self.get_ordering_value(param)
            if isinstance(val, list | tuple):
                ordering.extend(val)
            else:
                ordering.append(val)

        if not ordering:
            return qs
        return qs.order_by(*ordering)


class AnnotatedOrderingFilter(
    _ContributedOrderingFilterMixin, django_filters.OrderingFilter
):
    """``OrderingFilter`` supporting lazy annotated :class:`OrderContribution`
    keys declared directly on a ``FilterSet``.

    Uses the same runtime engine as contributed orderings (lazy annotation,
    ``null_order``, skipping when ``annotate`` returns ``None``) without
    requiring global registry registration for a ``FilterSet``'s own keys, and
    composes seamlessly with additional orderings contributed via
    :func:`register`.
    """

    def __init__(
        self,
        *args,
        orderings: Mapping[str, OrderContribution] | None = None,
        **kwargs,
    ):
        self._own_orderings: dict[str, OrderContribution] = dict(orderings or {})
        self._contributed_orderings = dict(self._own_orderings)
        self._contributed_prefix_orderings = {}
        super().__init__(*args, **kwargs)
        if self._own_orderings:
            param_map: dict[str, str] = dict(self.param_map or {})
            extra_choices: list[tuple[str, Any]] = []
            for key, spec in self._own_orderings.items():
                if not key or key.startswith("-"):
                    raise ImproperlyConfigured(
                        f"Ordering key {key!r} must be a non-empty ascending parameter name."
                    )
                if key in param_map:
                    raise ImproperlyConfigured(
                        f"Ordering key {key!r} is already declared on {type(self).__name__}."
                    )
                param_map[key] = spec.field_name or key
                label = spec.label if spec.label is not None else pretty_name(key)
                extra_choices.append((key, label))
                extra_choices.append((f"-{key}", self.descending_fmt % label))
            self.param_map = param_map
            self.extra["choices"] = list(self.extra.get("choices", [])) + extra_choices


_ORDERING_SUBCLASSES: dict[type, type] = {}


def _ordering_filter_class(base_cls: type) -> type:
    if issubclass(base_cls, _ContributedOrderingFilterMixin):
        return base_cls
    try:
        return _ORDERING_SUBCLASSES[base_cls]
    except KeyError:
        cls = type(
            f"Contributed{base_cls.__name__}",
            (_ContributedOrderingFilterMixin, base_cls),
            {},
        )
        _ORDERING_SUBCLASSES[base_cls] = cls
        return cls


def _match_prefix(
    key: str, prefix_orderings: Mapping[str, PrefixOrderContribution]
) -> tuple[str, PrefixOrderContribution] | None:
    for prefix, spec in prefix_orderings.items():
        if key.startswith(prefix):
            return prefix, spec
    return None


def _prefix_aware_field_class(base_field_cls: type, prefixes: tuple[str, ...]) -> type:
    # The base is the class of the filter being extended.
    class _PrefixChoiceField(base_field_cls):  # ty: ignore[unsupported-base]
        def valid_value(self, value: Any) -> bool:
            if super().valid_value(value):
                return True
            if isinstance(value, str):
                key = value[1:] if value.startswith("-") else value
                return any(key.startswith(prefix) for prefix in prefixes)
            return False

    return _PrefixChoiceField


def _extend_ordering_filter(
    base_filter: django_filters.OrderingFilter,
    orderings: Mapping[str, OrderContribution],
    prefix_orderings: Mapping[str, PrefixOrderContribution],
) -> django_filters.OrderingFilter:
    extended: Any = copy.deepcopy(base_filter)
    extended.__class__ = _ordering_filter_class(type(base_filter))
    param_map: dict[str, str] = dict(extended.param_map or {})

    extra_choices: list[tuple[str, Any]] = []
    for key, spec in orderings.items():
        param_map[key] = spec.field_name or key
        label = spec.label if spec.label is not None else pretty_name(key)
        extra_choices.append((key, label))
        extra_choices.append((f"-{key}", extended.descending_fmt % label))

    extended.param_map = param_map
    extended.extra["choices"] = list(extended.extra.get("choices", [])) + extra_choices
    if prefix_orderings:
        extended.field_class = _prefix_aware_field_class(
            extended.field_class, tuple(prefix_orderings.keys())
        )
    extended.__dict__.pop("_field", None)
    own_orderings = dict(getattr(base_filter, "_own_orderings", {}))
    extended._contributed_orderings = {**own_orderings, **orderings}
    extended._contributed_prefix_orderings = dict(prefix_orderings)
    return extended


def _clone_contributed_filter(
    name: str, flt: django_filters.Filter
) -> django_filters.Filter:
    copied = copy.deepcopy(flt)
    if getattr(copied, "field_name", None) is None:
        copied.field_name = name
    if isinstance(copied.method, _ContextMethod):
        copied.filter = _BoundContextFilterMethod(copied, copied.method.fn)
    return copied


class Registry:
    def __init__(self):
        # Per target class: each contribution, and whether its subclasses
        # get it too.
        self._own: dict[type, list[tuple[FilterContribution, bool]]] = {}
        self._resolved_filters: dict[type, OrderedDict[str, django_filters.Filter]] = {}
        self._resolved_orderings: dict[type, dict[str, OrderContribution]] = {}
        self._resolved_prefix_orderings: dict[
            type, dict[str, PrefixOrderContribution]
        ] = {}

    def _clear_cache(self) -> None:
        self._resolved_filters.clear()
        self._resolved_orderings.clear()
        self._resolved_prefix_orderings.clear()

    def register(
        self,
        target: type[django_filters.FilterSet],
        *contributions: FilterContribution,
        subclasses: bool = True,
    ) -> None:
        """Contribute to ``target`` and, unless ``subclasses`` is False, to
        every subclass of it, declared now or later."""
        if not (isinstance(target, type) and issubclass(target, ContributedFilterSet)):
            raise ImproperlyConfigured(
                f"{target!r} must inherit from ContributedFilterSet to accept "
                f"filter contributions."
            )
        own = self._own.setdefault(target, [])
        snapshot = list(own)
        try:
            for contribution in contributions:
                if any(c is contribution for c, _ in own):
                    continue
                if any(c.key == contribution.key for c, _ in own):
                    raise ImproperlyConfigured(
                        f"FilterContribution {contribution.key} is already registered "
                        f"for {target.__name__}."
                    )
                own.append((contribution, subclasses))
            self._clear_cache()
            # Fail at startup, not on the first request, on any clash.
            self._validate(target)
        except Exception:
            own[:] = snapshot
            self._clear_cache()
            raise

    def _matching_contributions(self, cls: type) -> list[FilterContribution]:
        return sorted(
            (
                contribution
                for klass in cls.__mro__
                for contribution, subclasses in self._own.get(klass, ())
                if subclasses or klass is cls
            ),
            key=lambda c: c.key,
        )

    def _validate(self, target: type) -> None:
        own_filters: Mapping[str, django_filters.Filter] = getattr(
            target, "_own_base_filters", {}
        )
        own_o = own_filters.get("o")
        own_ordering_keys = (
            set((own_o.param_map or {}).keys())
            if isinstance(own_o, django_filters.OrderingFilter)
            else set()
        )

        seen_filters: dict[str, str] = {}
        seen_orderings: dict[str, str] = {}
        seen_prefixes: dict[str, str] = {}

        for contribution in self._matching_contributions(target):
            for name in contribution.filters:
                if name in own_filters:
                    raise ImproperlyConfigured(
                        f"{contribution.key} contributes filter {name!r}, which "
                        f"{target.__name__} already declares."
                    )
                if name in seen_filters:
                    raise ImproperlyConfigured(
                        f"Both {seen_filters[name]} and {contribution.key} "
                        f"contribute filter {name!r} to {target.__name__}."
                    )
                seen_filters[name] = contribution.key

            for key in contribution.orderings:
                if key in own_ordering_keys:
                    raise ImproperlyConfigured(
                        f"{contribution.key} contributes ordering {key!r}, which "
                        f"{target.__name__}.o already declares."
                    )
                if key in seen_orderings:
                    raise ImproperlyConfigured(
                        f"Both {seen_orderings[key]} and {contribution.key} "
                        f"contribute ordering {key!r} to {target.__name__}."
                    )
                seen_orderings[key] = contribution.key

            for prefix in contribution.prefix_orderings:
                if prefix in seen_prefixes:
                    raise ImproperlyConfigured(
                        f"Both {seen_prefixes[prefix]} and {contribution.key} "
                        f"contribute prefix ordering {prefix!r} to {target.__name__}."
                    )
                seen_prefixes[prefix] = contribution.key

    def bound_orderings(self, cls: type) -> dict[str, OrderContribution]:
        try:
            return self._resolved_orderings[cls]
        except KeyError:
            pass
        result: dict[str, OrderContribution] = {}
        for contribution in self._matching_contributions(cls):
            result.update(contribution.orderings)
        self._resolved_orderings[cls] = result
        return result

    def bound_prefix_orderings(self, cls: type) -> dict[str, PrefixOrderContribution]:
        try:
            return self._resolved_prefix_orderings[cls]
        except KeyError:
            pass
        result: dict[str, PrefixOrderContribution] = {}
        for contribution in self._matching_contributions(cls):
            result.update(contribution.prefix_orderings)
        self._resolved_prefix_orderings[cls] = result
        return result

    def resolved_filters(self, cls: type) -> OrderedDict[str, django_filters.Filter]:
        try:
            cached = self._resolved_filters[cls]
        except KeyError:
            own: Mapping[str, django_filters.Filter] = getattr(
                cls, "_own_base_filters", OrderedDict()
            )
            merged: OrderedDict[str, django_filters.Filter] = OrderedDict(own)
            for contribution in self._matching_contributions(cls):
                for name, flt in contribution.filters.items():
                    merged[name] = _clone_contributed_filter(name, flt)

            orderings = self.bound_orderings(cls)
            prefix_orderings = self.bound_prefix_orderings(cls)
            if (orderings or prefix_orderings) and isinstance(
                merged.get("o"), django_filters.OrderingFilter
            ):
                base_o = merged["o"]
                assert isinstance(base_o, django_filters.OrderingFilter)
                merged["o"] = _extend_ordering_filter(
                    base_o, orderings, prefix_orderings
                )

            self._resolved_filters[cls] = merged
            cached = merged
        return OrderedDict(cached)

    @contextmanager
    def override(self):
        """Empty registry for the duration of a test, restored on exit."""
        saved_own = self._own
        self._own = {}
        self._clear_cache()
        try:
            yield self
        finally:
            self._own = saved_own
            self._clear_cache()


registry = Registry()


def register(
    target: type[django_filters.FilterSet],
    *contributions: FilterContribution,
    subclasses: bool = True,
) -> None:
    """Register filter/ordering contributions on ``target`` (default registry)."""
    registry.register(target, *contributions, subclasses=subclasses)


class _BaseFiltersDescriptor:
    def __get__(
        self, instance: Any, owner: type
    ) -> OrderedDict[str, django_filters.Filter]:
        return registry.resolved_filters(owner)


_BASE_FILTERS_DESCRIPTOR = _BaseFiltersDescriptor()


class ContributedFilterSetMetaclass(FilterSetMetaclass):
    def __new__(mcs, name, bases, attrs):
        new_class: Any = super().__new__(mcs, name, bases, attrs)
        new_class._own_base_filters = new_class.__dict__["base_filters"]
        new_class.base_filters = _BASE_FILTERS_DESCRIPTOR
        return new_class


class ContributedFilterSet(
    django_filters.FilterSet, metaclass=ContributedFilterSetMetaclass
):
    """A ``FilterSet`` that accepts contributed filters and orderings."""

    if TYPE_CHECKING:
        # Set by the metaclass.
        base_filters: ClassVar[dict[str, django_filters.Filter]]


class ContributedOrderingFilter(rf_filters.OrderingFilter):
    """DRF ``OrderingFilter`` that also resolves contributed static and prefix
    orderings registered on the view's ``filterset_class``.

    Unknown terms and invalid prefix suffixes are dropped, matching stock
    ``rest_framework.filters.OrderingFilter`` validation.
    """

    def filter_queryset(self, request, queryset, view):
        filterset_class = getattr(view, "filterset_class", None)
        if filterset_class is None:
            return super().filter_queryset(request, queryset, view)

        orderings = registry.bound_orderings(filterset_class)
        prefix_orderings = registry.bound_prefix_orderings(filterset_class)
        if not orderings and not prefix_orderings:
            return super().filter_queryset(request, queryset, view)

        terms = [
            term.strip()
            for value in request.query_params.getlist(self.ordering_param)
            for term in value.split(",")
            if term.strip()
        ]
        if not terms:
            return super().filter_queryset(request, queryset, view)

        has_contributed = any(
            term.lstrip("-") in orderings
            or _match_prefix(term.lstrip("-"), prefix_orderings) is not None
            for term in terms
        )
        if not has_contributed:
            return super().filter_queryset(request, queryset, view)

        allowed = set(getattr(view, "ordering_fields", ()) or ())
        ctx = FilterContext(request=request, view=view)
        resolved_terms: list[Any] = []
        for term in terms:
            descending = term.startswith("-")
            key = term[1:] if descending else term

            if key in orderings:
                spec = orderings[key]
                annotated = spec.annotate(queryset, ctx)
                if annotated is None:
                    continue
                queryset = annotated
                col = spec.field_name or key
                resolved_terms.append(
                    _order_expression(col, descending, spec.null_order)
                )
                continue

            matched = _match_prefix(key, prefix_orderings)
            if matched is not None:
                prefix, prefix_spec = matched
                resolved = prefix_spec.resolve(queryset, key[len(prefix) :], ctx)
                if resolved is None:
                    continue
                queryset, col = resolved
                resolved_terms.append(
                    _order_expression(col, descending, prefix_spec.null_order)
                )
                continue

            if key in allowed:
                resolved_terms.append(term)

        if not resolved_terms:
            return queryset
        return queryset.order_by(*resolved_terms)
