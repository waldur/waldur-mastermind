# Filter contributions

How an app adds query filters and ordering keys to another app's `FilterSet`
without the upstream app importing it (`waldur_core.core.filter_contributions`).

## Design

Downstream apps declare a `FilterContribution` and register it on an upstream
`ContributedFilterSet` from `AppConfig.ready()`. Target filtersets from another
domain are imported through that domain's `api_extensions` module so external
apps stay on the public surface.

```python
# waldur_mastermind/proposal/apps.py
filter_contributions.register(
    orders_api_extensions.OrderFilter,
    FilterContribution(
        key="proposal.order_award",
        filters={
            "from_award": django_filters.BooleanFilter(
                method=_filter_orders_from_award,
                label="Placed by a proposal's award",
            ),
        },
    ),
)

# waldur_mastermind/billing/apps.py
filter_contributions.register(
    structure_filters.ProjectFilter,
    FilterContribution(
        key="billing.estimated_cost",
        orderings={
            "estimated_cost": OrderContribution(
                annotate=annotate_project_estimated_cost,
                null_order="smallest",
                label="Estimated cost",
            ),
        },
    ),
)
```

## Rules

1. **Native `FilterSet` integration.** Target `FilterSet` classes inherit
   `ContributedFilterSet`, whose `base_filters` dynamically merges the class's
   own filters with every registered contribution. Because `django-filter`,
   `drf-spectacular`, and `FacetsMixin` all read `FilterSet.base_filters`,
   contributed filters and orderings get validation, OpenAPI schema generation,
   and facet support automatically.
2. **Real `django_filters.Filter` instances.** Contributed filters use standard
   DRF/django-filter types (`BooleanFilter`, `RelatedUUIDFilter`, etc.) with a
   callable `method` (never a string method name). Filters that need the
   request, user, or view wrap their callable with `with_context(fn)` to receive
   a `FilterContext(request, user, view, filterset)`.
3. **Unified `o` ordering.** `FilterContribution.orderings` extends the
   target's `o` `OrderingFilter` in place, merging contributed keys into a
   single OpenAPI `o` enum and running `annotate(queryset, ctx)` only when that
   ordering key is requested. Returning `None` from `annotate` skips that
   ordering key (for example, hiding provider-only orderings from anonymous
   callers). `null_order="smallest"` matches `core_utils.order_with_nulls`
   (NULLs first ascending, NULLs last descending). Dynamic prefix keys (such as
   `o=offering:<uuid>`) use `PrefixOrderContribution` together with
   `ContributedOrderingFilter`.
4. **Inherited, ordered, checked.** Contributions apply to subclasses declared
   before or after registration (`subclasses=False` restricts to the exact
   class), are sorted deterministically by `key`, and raise
   `ImproperlyConfigured` at startup on any filter-name, ordering-key, or
   prefix clash.
5. **Isolated in tests.** `with filter_contributions.registry.override():`
   replaces the registry for the duration of a test without mutating any
   `FilterSet` class.
6. **Visibility stays separate.** Unconditional access-control backends
   (`ExternalResourceVisibilityBackend`, `UserFilterBackend.register_extra_query`,
   `PATScopeListFilter`, `GenericRoleFilter`) are authorization rules, not
   user query parameters; they do not belong in `filter_contributions`.
