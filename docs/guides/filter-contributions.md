# Filter contributions

How an app adds query filters and ordering keys to another app's `FilterSet`
without the upstream app importing it (`waldur_core.core.filter_contributions`).

## The problem

Before filter contributions, cross-app filtering and ordering used three
different mechanisms:

1. **Custom hook ports per filter**: the upstream `FilterSet` declared the
   downstream filter's name, type, and label itself, then delegated execution
   through `structure/hooks.py` or `marketplace/hooks.py`
   (`AccessSubnetFilter.offering_uuid`, `OfferingFilter.accessible_via_calls`,
   `OfferingFilter.open_for_proposals`, `OrderFilter.from_award`).
2. **`ExternalFilterBackend` subclasses**: `ExternalCustomerFilterBackend`
   (4 backends) and `ExternalOfferingFilterBackend` (empty). Each backend
   hand-parsed `request.query_params` (frequently ignoring `false` or skipping
   validation), hand-wrote `get_schema_operation_parameters()`, checked nothing
   for name clashes, depended on app load order, and could not participate in
   `FacetsMixin`.
3. **Standalone ordering backends**: `ProjectEstimatedCostFilter` emitted a
   second `o` query parameter in OpenAPI alongside `ProjectFilter.o` instead of
   extending the endpoint's single `o` enum, while `AccessSubnetOrderingFilter`
   hardcoded `offering:<uuid>` prefix parsing in `structure`.

## The design

`waldur_core.core.filter_contributions` mirrors `waldur_core.core.contributions`
for filters and orderings:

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

### Rules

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
   ordering key is requested. `null_order="smallest"` matches
   `core_utils.order_with_nulls` (NULLs first ascending, NULLs last descending).
   Dynamic prefix keys (such as `o=offering:<uuid>`) use
   `PrefixOrderContribution` together with `ContributedOrderingFilter`.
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

## Migrated filters and orderings

- **`CustomerFilter`**: `has_resources` (`marketplace.resources`),
  `service_provider_uuid` and `is_service_provider` (`marketplace.catalog`),
  `is_call_managing_organization` (`proposal`). Removed
  `ExternalCustomerFilterBackend` and the unused `ExternalOfferingFilterBackend`.
  All three boolean filters now use honest `BooleanFilter` semantics (supporting
  both `true` and `false`).
- **`AccessSubnetFilter` / `AccessSubnetViewSet`**: `offering_uuid` and
  `o=offering:<uuid>` (`marketplace.catalog`). Removed
  `AccessSubnetOrderingFilter` and the corresponding hooks in
  `structure/hooks.py`.
- **`OfferingFilter`**: `accessible_via_calls` and `open_for_proposals`
  (`proposal`), plus `consumer_customer_uuid`, `resource_customer_uuid`, and
  `resource_project_uuid` (`marketplace.resources`). Removed
  `offering_ids_in_active_calls` and `offering_ids_open_for_proposals` from
  `marketplace/hooks.py` and `offering_ids_used_by` from
  `catalog.offering_resources`.
- **`CategoryFilter`**: `resource_customer_uuid` and `resource_project_uuid`
  (`marketplace.resources`).
- **`OrderFilter`**: `from_award` (`proposal`). Removed
  `filter_orders_from_award` from `marketplace/hooks.py`.
- **`ProjectFilter`**: `o=estimated_cost` (`billing`). Removed
  `ProjectEstimatedCostFilter` and `register_project_estimated_cost_subquery`.
