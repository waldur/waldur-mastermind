# Field contributions

How an app shows its data on another app's serializer, and why it replaced
`pre_serializer_fields` for that.

## The problem

`pre_serializer_fields` let a downstream app add a field to an upstream
serializer without the upstream importing it:

```python
def add_payment_profile(sender, fields, **kwargs):
    fields["payment_profiles"] = serializers.SerializerMethodField()
    setattr(sender, "get_payment_profiles", get_payment_profiles)
```

That keeps the dependency graph clean, but every receiver then decides alone
how to load its data, one object at a time. Measured on `GET /api/customers/`
(10 receivers on `CustomerSerializer`, staff user, both feature flags on):

| | page of 2 | page of 10 | per row |
|---|---|---|---|
| all fields, before | 45 queries | 173 queries | +16 |
| all fields, after | 29 queries | 69 queries | +5 |
| each contributed field alone, before | 5 to 12 queries | 5 to 44 queries | +1 to +4 |
| each contributed field alone, after | 4 or 5 queries | 4 or 5 queries | 0 |

The five queries per row left are `CustomerSerializer`'s own fields
(`users_count` among them), not contributions.

The causes, each of which a receiver had to avoid by hand:

- a getter that queries per row (`is_service_provider`,
  `call_managing_organization_uuid`, `payment_profiles`,
  `has_active_helpdesk`, `has_affiliate_links`), with a "use the prefetch if
  there is one" branch that no view fed;
- a bulk loader whose missing key reads as "not loaded": an organization
  without project credits fell back to its own query
  (`customer_unallocated_credit`);
- a bulk loader that loads models rather than values:
  `billing_price_estimate` got every `PriceEstimate` in one query and then
  `NestedPriceEstimateSerializer` ran three invoice item aggregates per row.

Around the signal grew three more registries that only existed to feed it:
`catalog.detail_loaders`, `structure_hooks.register_{project,customer}_bulk_fetcher`
and the `FINANCIAL_FIELD_CONCEALERS` table, which names billing's fields in
`structure`. A receiver is matched to the exact sender class, so subclasses
needed loops over `get_subclasses()` or a global receiver checking
`issubclass` on every serializer of the system.

## The design

`waldur_core.core.contributions`. A **contribution** is one batch load and the
fields read from it:

```python
CUSTOMER_CREDIT = contributions.Contribution(
    key="invoices.credit",
    load=load_customer_credits,          # (objects, ctx) -> {obj.pk: row}
    fields={
        "customer_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("credit")
        ),
        "customer_unallocated_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("unallocated")
        ),
    },
)

# InvoicesConfig.ready()
contributions.register(structure_serializers.CustomerSerializer, CUSTOMER_CREDIT)
```

The rules are few, and each one removes a way the old receivers went wrong:

1. **One load per response.** `load` gets every object the serializer renders
   in the response: the page of a list, the one object of a detail view, and
   for a nested serializer every nested object across the whole page. It is
   called on the first field access and kept on the serializer that renders
   the rows.
2. **A missing key is the default.** An object `load` leaves out shows the
   projection's `default`. There is no per-object fallback query, so "has no
   data" and "was not loaded" cannot be confused again.
3. **Values, not models.** A row is whatever the fields render from. If a
   value needs an aggregate, `load` computes it for the batch.
4. **Pay only for what is rendered.** `load` runs only when one of its fields
   is in the response, so `?field=` that leaves them out costs nothing.
   `visible(ctx)` turns a contribution off for a response (a feature flag)
   without loading.
5. **The field is a real field.** `Projection.field` is an ordinary read-only
   DRF field (`BooleanField`, `SlugRelatedField`, a nested serializer with
   `many=True`). It renders the value and documents it in OpenAPI with no
   `extend_schema_field`. `ValueField(schema=...)` passes a value through as
   it is and documents it as `schema`.
6. **Inherited, ordered, checked.** A contribution applies to subclasses of
   its target, declared now or later; `register(..., subclasses=False)` keeps
   it on the target alone. Fields are ordered by contribution key, not by app
   loading order, unless the serializer reserves a place: a reverse relation
   its `Meta.fields` lists is a slot the contributed field fills in place
   (catalog lists `partitions` for slurm_qos). A writable field, a name the
   serializer declares, a concrete model field it lists, or two contributions
   of one name fail at registration, at startup.
7. **What the user may not see is left out by its owner.** A row of
   `contributions.OMIT` leaves the contribution's fields out of that object's
   representation. The app that owns the figure decides, with the rule of the
   app that owns the visibility setting: billing leaves a project's price
   estimate out with `structure.managers.get_billing_concealed_project_ids()`,
   which reads the organization's `project_billing_visibility`.

`RenderContext` gives a loader the request and user, and `memo(key, fn)`
computes something once per response for everyone who needs it:
`structure_serializers.customer_project_visibility()` is computed once and
shared by `CustomerListSerializer` and billing's loader, and
`structure_serializers.project_read_only_only_ids()` once for the five loaders
that treat a reader through a read-only grant differently.

A parent that renders objects one at a time, each with a serializer of its
own built in a getter (`ResourceSerializer.get_creation_order()` returns
`OrderDetailsSerializer(order, context=self.context).data`), calls
`contributions.preload(OrderDetailsSerializer, orders, self.context)` for the
page first. Each such serializer is a root of one object and cannot see the
others, but it shares the parent's context and reads what was preloaded.

Rendering is an instance attribute on the copied field
(`field.get_attribute`), not a subclass, so the field keeps its class and
drf-spectacular documents it as before.

### Nested serializers

The batch is found by walking from the root serializer's instance down the
fields that lead to the serializer being rendered. A contribution on
`ProjectRowSerializer`, nested with `many=True` in a customer list, is loaded
once with the projects of every organization on the page. Walking reads the
nested relation; when the view does not prefetch it, rendering it would query
it per row anyway, and the walk adds that cost once more.

## Alternatives considered

| | What | For | Against |
|---|---|---|---|
| A | Keep the signal, add a helper for `setattr` and match subclasses | Smallest change | Every loading problem above stays; four registries stay |
| **B** | **Typed registry of contributions (chosen)** | One mechanism for field, load, visibility and schema; N+1 is structurally hard; checked at startup | A second way to extend a serializer until the signal is gone; the batch walk is new code in a hot path |
| C | Compose serializer mixins in each app shell, like viewsets | Fully static, Go to Definition works | `CustomerSerializer` is imported and nested in dozens of places; every one would need the composed class |
| D | Move other apps' data under `extensions.<app>` or to their own endpoints | Cleanest boundaries | Breaks the API and Homeport |
| E | SQL annotations registered per model | One query, no Python batching | Only for values SQL can express; can be added to B as a second kind of loader |

## Trade-offs of the chosen design

For:

- Query count no longer depends on page size for any contributed field, and a
  new contribution gets that without trying.
- The owning app keeps the loading, the visibility rule and the field in one
  place. `structure` no longer names `billing_estimates` or `credits`.
- Field types come from real DRF fields, so the OpenAPI schema needs no
  annotations, and a wrong type is visible in the class.
- Mistakes fail at startup (`ImproperlyConfigured`), not as a silently
  overwritten field.

Against:

- `load` takes a little more thought than a getter: it is written for many
  objects. Most loaders here are four lines.
- The batch walk does not see objects rendered outside the serializer's own
  tree, such as `PaymentProfileSerializer(profiles, many=True).data` built by
  hand inside a getter. Those load per call, as before.
- A field is replaced by an instance attribute. It is a narrow, tested use of
  Python, but it is not a DRF extension point.

## What the prototype changes

### Organizations

Migrated: all ten receivers of `CustomerSerializer` (catalog, proposal,
support, invoices × 4, billing), `payment_profiles` on
`MarketplaceProviderCustomerSerializer` and on billing's
`FinancialReportSerializer`. Removed: `register_customer_bulk_fetcher` and
its two fetchers, the customer branches of `get_price_estimate`, and the
per-serializer `_PaymentProfileAccess.for_serializer` cache.

### Projects

Migrated: `billing_price_estimate` (billing), `project_credit` (invoices),
`has_metrics` (marketplace_metrics), `awarded_proposal` (proposal),
`marketplace_resource_count` and `resources_count` (marketplace; the latter
was declared by `structure` and filled from marketplace's bulk fetcher).
Removed from `structure`: `register_project_bulk_fetcher`,
`FINANCIAL_FIELD_CONCEALERS`, `ProjectSerializer.FINANCIAL_FIELDS` and its
`to_representation()`, which named those fields to pop or rewrite them,
`granted_resource_counts()`, and the `count_project_active_resources` and
`get_granted_resource_counts` methods of the marketplace port.
`ProjectListSerializer` now loads only the project's own metadata.

The project list had no N+1 before: its bulk fetchers worked. The query
counts stay flat (staff 12 → 13, a project manager 15 → 14, for any page
size); what changed is who knows what. Each app now loads, conceals and
documents its own figure, and `structure` names none of them.

### Resources

Migrated: the eleven `marketplace_*` fields every plugin resource serializer
shows (on `BaseResourceSerializer`, which replaces the loop over
`get_subclasses()` that missed classes declared after it), `delivery_problems`
(site_agent, staff and support only, on `ResourceSerializer`, which replaces a
receiver that checked `issubclass` on every serializer), a nested volume's
`marketplace_resource_uuid` and a router's `offering_external_ips`
(marketplace_openstack), a floating IP's `instance_*` (openstack) and an
instance's `rancher_cluster` (rancher). `get_external_ip()` now reads an
offering's subnets and mapping once for all its addresses
(`external_ip_mapper()`).

Each of the eleven marketplace fields ran its own
`Resource.objects.get(scope=...)`. A staff user, page of 2 and of 8:

| | before | after |
|---|---|---|
| `openstack-instances` with nested volumes and `rancher_cluster` | 71 → 257 queries (+31 per row) | 14 → 14 |
| `openstack-volumes` | 26 → 92 (+11) | 5 → 5 |
| `openstack-routers` | 14 → 44 (+5) | 7 → 7 |
| `openstack-floating-ips` | 10 → 28 (+3) | 5 → 5 |

The OpenAPI schema of these serializers is unchanged.

### Orders

Migrated: `award` (proposal) and `issue` (marketplace_support) on
`OrderDetailsSerializer`. Removed: `OrderDetailsSerializer.page_loaders`, a
second per-page loader registry that existed for exactly these two fields;
`ResourceSerializer.load_page()` preloads the orders it nests instead.

`award` asked whether the viewer may open the proposal once per proposal;
it is one query per page now. A staff user, page of 2 and of 8: the order
list took 10 → 16 queries, 9 → 9 now; `?field=award` no longer loads the
issues, nor `?field=issue` the awards. Resources with their nested orders
stay constant (14 → 15 for any page size). The OpenAPI schema is unchanged.

### Billing on the provider's lists and the cost policies

Migrated: `billing_price_estimate` on `MarketplaceProviderCustomerSerializer`,
`MarketplaceProviderCustomerProjectSerializer` and `ProviderOfferingSerializer`
(what the current month's invoice items of their resources add up to, now
summed for a whole page from one query,
`invoices.utils.get_billing_price_estimates_by_group()`), and on both
estimated cost policy serializers. A loader reads what the view put in the
serializer's context with `ctx.get()`: the provider's lists read
`service_provider`.

A staff user, page of 2 and of 6: each provider list took 6 → 10 queries,
6 → 6 now, with the same values. The policies lose four queries per row; the
eleven per row they still cost are their own fields.

### Offerings

Migrated: `software_catalogs`, `partitions` and `qos_profiles` (slots of
`ProviderOfferingDetailsSerializer`, which replace the receiver that checked
`issubclass` on every serializer), `integration_status` (site_agent, the
provider's details only), `config_drive_default` (marketplace_openstack) and
`promotion_campaigns` (promotions, the public details only). Removed:
`catalog.detail_loaders`, which prefetched partitions only for a detail
request; the loaders batch lists too. A software catalog's `package_count` is
counted for the page in the same query.

A staff user, page of 2 and of 6: the provider's offering list took
29 → 69 queries, 15 → 15 now; the public one 28 → 72, 14 → 14 now. The
OpenAPI schema is unchanged.

`config_drive_default`, `promotion_campaigns`, `integration_status` and
Rancher's `rancher_cluster` were connected to one exact class, which booking's
`OfferingSerializer` and `OpenStackInstanceCreateSerializer` extend; they are
registered with `subclasses=False` so those keep their fields as they were.
Look for such subclasses with the URLconf loaded: a subclass declared in an
app's serializers module does not exist before something imports it.

### Admin announcements and users/me

Migrated: the nine `maintenance_*` fields of `AdminAnnouncementSerializer`
(notifications) and `call_positions` of `UserMeSerializer` (proposal), both
on their exact class. The maintenance values go out as the model holds them,
through `ValueField`, so the response is unchanged byte for byte; a
`ValueField` may give its OpenAPI schema written out as a dict where no DRF
field describes it. A staff user, page of 2 and of 6: the announcement list
took 16 → 40 queries, 7 → 7 now. The OpenAPI schema is unchanged.

### Visible differences, to review

- The contributed fields come after the serializer's own, ordered by
  contribution key. Values and types are the same.
- `payment_profiles` is documented as nullable, which it always was.
- `billing_price_estimate` on an organization's **detail** view now follows
  the list: a user who sees only some of its projects gets the sum of those
  projects' estimates. The detail view used to show the whole organization's
  estimate, because the flag that would have restricted it
  (`request._user_has_full_visibility`) is never set.
- `billing_price_estimate` of an organization's **estimated cost policy**
  shows the organization's estimate. It was always zero: the getter looked up
  a `PriceEstimate` of the policy itself, which has none.
- `billing_price_estimate` of a project in a **list** is now computed as on
  its detail view (`NestedPriceEstimateSerializer`): `total` is the stored
  estimate, and `current`/`tax_current` count elapsed time only in the current
  month. The list used to recompute `total` from invoice items and always
  count elapsed time, so list and detail could disagree.

### Remote offering read-only fields and removal of `pre_serializer_fields`

Migrated: `marketplace_remote`'s `mark_synced_fields_as_read_only` receivers on
`OfferingOverviewUpdateSerializer` and `OfferingOptionsUpdateSerializer`. Both
serializers now use `SyncedOfferingFieldsMixin`, which reads
`PluginSpec.synced_offering_fields` (already declared by `marketplace_remote`).
Removed: `waldur_core.core.signals.pre_serializer_fields` (`waldur_core/core/signals.py`),
its emission in `AugmentedSerializerMixin.get_fields()`, and its fallback calls
in `WaldurOpenApiInspector`.

### Follow-ups

`users_count`, a field of `CustomerSerializer` itself, still costs a query per
row; it can become a contribution of `structure` to its own serializer.

## Checking a contribution

`src/waldur_core/structure/tests/test_customer_contributions.py` and
`test_project_contributions.py` are the pattern: render a page of two and a
page of eight, all contributed fields and each one alone, and assert the same
number of queries; for a concealed figure, assert it is left out of both the
list and the detail view.
