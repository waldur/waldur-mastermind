# Field contributions and batch fields

How read-only serializer fields are batch-loaded without N+1 queries or ad-hoc
cache attributes (`waldur_core.core.contributions`), both within the same
domain (`batch_fields`) and across apps (`contributions.register`).

## Design

Two layers share one batch-loading engine:

1. **Same-domain `batch_fields`:** a serializer inheriting `BatchFieldsMixin`
   (or `AugmentedSerializerMixin`, which inherits it) declares
   `batch_fields = (FieldBatch(...), ...)` directly on the class. Declarations
   stay local to the serializer (Go to Definition works, no `AppConfig.ready()`
   registration) and are unaffected by `contributions.registry.override()`.
2. **Cross-app `contributions.register`:** a downstream app declares a
   `Contribution` (same primitive as `FieldBatch`) and registers it on an
   upstream serializer from `AppConfig.ready()` (importing cross-domain targets
   from the upstream `api_extensions` module when crossing app boundaries) so
   the upstream app never imports it.

```python
# Same-domain batch fields declared directly on the serializer
class ProjectAnswerSerializer(
    contributions.BatchFieldsMixin, serializers.ModelSerializer
):
    batch_fields = (
        contributions.FieldBatch(
            key="completion",
            load=load_project_answer_completions,  # (projects, ctx) -> {pk: row}
            fields={
                "completion_uuid": contributions.Projection(
                    serializers.CharField(read_only=True, allow_null=True),
                    get=attrgetter("completion_uuid"),
                ),
                "answers_count": contributions.Projection(
                    serializers.IntegerField(read_only=True),
                    get=attrgetter("answers_count"),
                    default=0,
                ),
            },
        ),
    )

# Cross-app contribution registered in InvoicesConfig.ready()
CUSTOMER_CREDIT = contributions.Contribution(
    key="invoices.credit",
    load=load_customer_credits,  # (objects, ctx) -> {obj.pk: row}
    fields={
        "customer_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("credit")
        ),
        "customer_unallocated_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("unallocated")
        ),
    },
)

contributions.register(structure_serializers.CustomerSerializer, CUSTOMER_CREDIT)
```

## Choosing the right tool

| Situation | Mechanism |
|---|---|
| Simple SQL `Count` / `Exists` / `F` expression on the same model (especially when also filtered/ordered) | `queryset.annotate(...)` / `select_related` in `eager_load` or `get_queryset` |
| Read-only fields owned by the **same domain** with batch queries, grouping, permission concealment (`OMIT`), `?field=` laziness, or nested serialization | `batch_fields = (FieldBatch(...), ...)` on the serializer class |
| Read-only fields owned by **another app/context** (dependency inversion) | `contributions.register(TargetSerializer, Contribution(...))` in `AppConfig.ready()` |
| Response-scoped memoization in non-field helpers (`to_representation`, `validate`, config/permission lookups) | `RenderContext(self.context).memo(key, fn)` — never mutate model instances, `request`, `view`, or serializer classes |

## Rules

1. **One load per response.** `load` receives every object the serializer
   renders in the response: the page of a list, the single object of a detail
   view, and for a nested serializer every nested object across the whole page.
   It runs on the first field access and its result is cached on the serializer
   rendering the rows, so query count does not grow with page size.
2. **A missing key is the default.** An object omitted from the mapping
   returned by `load` renders the projection's `default` (typically `None`).
   There is no per-object fallback query.
3. **Values, not models.** A loaded row should hold the values the fields
   render from. When a field requires an aggregate or count, compute it once
   for the whole batch in `load`.
4. **Pay only for what is rendered.** `load` runs only when at least one of
   its fields is included in the response, so `?field=` requests that omit them
   cost nothing. `visible(ctx)` disables a batch for a response (for example
   behind a feature flag) without calling `load`.
5. **The field is a real DRF field.** `Projection.field` is an ordinary
   read-only DRF field (`BooleanField`, `SlugRelatedField`, a nested serializer
   with `many=True`, etc.), so it renders values and documents itself in
   OpenAPI without `extend_schema_field`. `ValueField(schema=...)` passes a
   pre-formatted value through unchanged and documents it with `schema`.
6. **Inherited, ordered, checked.** Both `batch_fields` and registered
   contributions apply to subclasses (`register(..., subclasses=False)`
   restricts a cross-app contribution to the exact target class). A subclass
   may override an inherited `FieldBatch` by reusing its `key`. A serializer's
   own `batch_fields` keep their declaration order; cross-app contributions are
   ordered deterministically by `key` unless the serializer reserves a slot in
   `Meta.fields` (a reverse relation listed in `Meta.fields` keeps its
   position). Writable fields, duplicate keys on the same class, or clashes
   with declared fields or concrete model fields fail with
   `ImproperlyConfigured`.
7. **Visibility belongs to the owner.** Returning `contributions.OMIT` as the
   row for an object removes that batch's fields from that object's
   representation.

## Context, memoization, and preloading

- `RenderContext` passes the DRF `request`, `user`, and serializer context
  (`ctx.get(...)`) to `load` and `visible`.
- `ctx.memo(key, fn)` (or `contributions.RenderContext(self.context).memo(key, fn)`
  inside serializer methods) computes a shared value once per response without
  mutating `request`, `view`, model instances, or `self.context` with ad-hoc
  keys.
- When a parent serializer instantiates a child serializer per object inside a
  method field (such as `ResourceSerializer.get_creation_order()` returning
  `OrderDetailsSerializer(order, context=self.context).data`), call
  `contributions.preload(OrderDetailsSerializer, orders, self.context)` once
  for the page first. `preload()` loads both `batch_fields` and registered
  contributions.

Rendering hooks `field.get_attribute` on the copied field instance rather than
subclassing it, so the field preserves its class for `drf-spectacular`.

## Nested serializers

For a nested serializer, the batch is collected by walking from the root
serializer's instance down the fields leading to the nested serializer. A
`FieldBatch` / `Contribution` on a nested `many=True` serializer is loaded once
for all nested objects across the entire page. Objects instantiated manually
inside a custom `SerializerMethodField` are outside the serializer tree and
require explicit `contributions.preload(...)` to batch.

## Testing

Follow the pattern in
`src/waldur_core/structure/tests/test_customer_contributions.py` and
`test_project_contributions.py`:

- Render a small page (e.g. 2 items) and a larger page (e.g. 8 items) with all
  fields and with each batch-loaded field alone, and assert constant query
  count.
- For concealed fields (`contributions.OMIT`), verify the field is omitted on
  both list and detail responses.
- Use `with contributions.registry.override():` in unit tests that register
  temporary cross-app contributions; `batch_fields` declared on serializer
  classes remain intact.
