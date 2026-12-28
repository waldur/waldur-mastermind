# Waldur Development Guide for Claude

## Quick Start

This is a Django-based cloud orchestration platform. When working on this codebase:

1. **Study existing patterns first** - Find 3 similar implementations before coding
2. **Follow TDD** - Write tests first, then implement
3. **Use established patterns** - Don't reinvent what already exists
4. **Stop after 3 attempts** - If stuck, document and try different approach

## Critical Rules

**NEVER**:

- Use `--no-verify` to bypass commit hooks
- Disable tests instead of fixing them
- Commit code that doesn't compile
- Make assumptions - verify with existing code
- Import modules inside functions - all imports must be at the top of the file
  (narrow exception: lazy imports of heavy dependencies of optional features that
  would otherwise load at startup — see "Lazy imports for heavy optional
  dependencies" below)

**ALWAYS**:

- Use `permission_factory` for ViewSet permissions
- Use `SlugRelatedField(slug_field="uuid")` for relationships
- Test actual system behavior, not assumptions
- Run tests and linters before committing

## Key Waldur Patterns

### Lazy imports for heavy optional dependencies

The default rule is imports-at-top-of-file. The **only** sanctioned exception is
a heavy dependency of an **optional** feature that most deployments never exercise
but which loads in **every** process at Django startup. Referenced at module top,
such a dependency is pulled in via one of the startup import paths — `apps.py`
`ready()` (signal/plugin registration), URLconf resolution (`urls.py` → `views.py`
→ `serializers.py`), or a `WaldurExtension`. That permanently inflates the resident
memory of API and Celery pods for a feature they don't run.

When (and only when) **all** of these hold, defer the import:

- the dependency is large (rule of thumb ≳ 3 MB resident or a big transitive graph);
- the feature is **optional** — gated by config/Constance, an optional provider
  backend, or an integration many deployments disable;
- deployments that don't use it should not pay for it.

Scope note: this is **not** limited to `client.py` / `backend.py`. It legitimately
applies to `views.py`, `serializers.py`, `handlers.py`, and app `extension.py`
whenever they sit on a startup import path — that is exactly where the wins in the
`-102 MB` startup sweep came from (see reference implementations below).

**How to defer** (keep it disciplined — this is not licence for ad-hoc local imports):

- **Function-local import** — put `from heavy_pkg import X` inside the method that
  uses it. This is the default; prefer it.
- **`except` clauses across many methods** — add one lazy helper returning the
  exception tuple: `def _sdk_exceptions(): from heavy_sdk.exceptions import
  SdkError, HttpResponseError; return SdkError, HttpResponseError`.
- **Annotation-only symbols** — add `from __future__ import annotations` and import
  them under `if TYPE_CHECKING:` (also silences ruff `F821` for the runtime names).
- **A symbol used pervasively across one module** (dozens of names) — a single
  idempotent loader that populates module globals on first use, plus a
  `TYPE_CHECKING` import block so the linter sees the names as bound. Ref:
  `matrix_chat/matrix_client.py` (`_load_nio()`).
- **A module-level data structure keyed by the dep's types** (e.g. an
  `exc-type -> message` map) — build it lazily in a cached function. Ref:
  `chat/llm_streamer.py` (`_llm_error_messages()`).
- **A base class, or a module attribute referenced by string / mocked in tests**,
  that cannot be a function-local import — use a PEP 562 module `__getattr__` that
  imports on attribute access. Refs: `waldur_auth_saml2/utils.py`
  (`DatabaseMetadataLoader` base class) and `chat/llm_streamer.py` (exposes
  `llm_streamer.openai` for `mock.patch(...)` without a startup import).
- Leave a comment at the top of the file pointing back to this section.

**Two gotchas that will bite you:**

- **Thread-safety.** A patch/singleton installed at *module import* is implicitly
  serialised by the import lock; moving it to lazy first-use loses that. Under a
  threaded/gevent Celery pool two callers can race. Guard it with a module-level
  `threading.Lock` + double-checked flag. Ref: `_patch_robot_account_states()` in
  `marketplace_remote/tasks.py` — without the lock a second thread captured the
  already-patched `__new__` and recursed infinitely.
- **Test mocks.** `mock.patch("some.module.Symbol")` breaks once `Symbol` is no
  longer imported at that module's top. Either retarget the mock to the symbol's
  **source** module (the function-local import resolves there — ref the
  `support/tests/test_jira_web_hooks.py` change), or expose the name via a PEP 562
  `__getattr__` so the patch target still resolves (ref `llm_streamer.openai`).
- Note: module `__getattr__` is **not** consulted for bare-name lookups inside the
  module's own functions — those still need a function-local import.

**Verify.** After the change, no module of the dep may load at startup. Run
`waldur check`, then assert the dep is absent from `sys.modules` (e.g. no
`waldur_api_client*` / `nio*` / `openai*` entries). Measure before/after with
`scripts/measure_startup_memory.py` — the per-component CSV/heatmap shows whether
the dep still loads. The `Check startup memory budget` CI job runs this and can
gate on `MEMORY_BUDGET_MB`.

Reference implementations (the startup sweep): `marketplace_remote` (`waldur_api_client`),
`waldur_auth_saml2` (`pysaml2`/`xmlschema`), `support` (`atlassian-python-api`),
`matrix_chat` (`matrix-nio`), `chat/llm_streamer.py` (`openai`).

### Permissions

```python
# Use permission_factory, not manual checks
list_permissions = [permission_factory(PermissionEnum.VIEW_RESOURCE)]
```

**Adding new permissions:**
1. Add to `PermissionEnum` in `src/waldur_core/permissions/enums.py`
2. Assign to roles in `docker/rootfs/etc/waldur/permissions.yaml` (NOT via data migrations)
3. The `import_roles` management command loads permissions.yaml on deployment

**Every route must declare who may call it.** `AccessCoverageTest` lists the
routes with no described check, permission class or `access_declarations` entry
(run with `-m access_coverage`; its CI job is allowed to fail until the list is
empty). Do not add a new route to that list; an app with a
`test_access_declarations.py` fails the unit suite if it does. Move a check on the object out of the action body
into `<action>_permissions` as a described check (`@access.describes`); declare
a check that needs the validated request in `access_declarations`, never by
adding to `<action>_permissions` (which replaces the view-level checks).

See `docs/guides/waldur-permissions.md` for details.

### Media access

Every `FileField`/`ImageField` is served by one endpoint, `/api/media/<uuid>/`,
which is **deny by default**. Adding a file field therefore means also declaring
who may download it, in your app's `media_access.py`:

```python
access.register(
    access.upload_prefix(Payment, "proof"),
    access.queryset_rule(Payment, ["proof"], filter_queryset_for_user),
)
```

Derive the prefix with `upload_prefix()` / `image_prefix()` -- never hardcode the
`upload_to` string. `CoverageTest` fails until every file field has a rule.
See `docs/guides/media-access.md`.

### Module boundaries (`tach`)

Cross-app imports under `src/` are enforced statically via `tach.toml`
(`exact = true`, `root_module = "forbid"`, `include_string_imports = true`,
`ignore_type_checking_imports = false`).

- Run `uv run tach check` after adding/removing cross-app imports or creating a
  new package under `src/`.
- Do **not** add new upward dependencies (e.g. `waldur_core.*` importing
  `waldur_mastermind.*`, or `marketplace` importing supporting apps or provider
  integrations). Use signals/registries instead.
- If you remove the last import of a declared dependency, remove it from
  `tach.toml` (`exact = true` enforces keeping the graph tight).
- See `docs/guides/modularization.md` for target layers, the neighbouring-app
  context map, and the cross-context glossary.

### Enums

Define a set of values once, in the `enums.py` of the app that owns it, and use
it for the choices, the defaults and the comparisons.

| Values | Type |
|--------|------|
| Strings in the database, the API or Constance | `models.TextChoices` |
| Integer states that already exist | `models.IntegerChoices`; add no new integer states |
| Strings outside Django (queue names, an external API) | `StrEnum` |
| Values that never leave the process | `Enum` |

```python
class ReviewStates(models.TextChoices):
    IN_REVIEW = "in_review", _("In review")
    SUBMITTED = "submitted", _("Submitted")
    REJECTED = "rejected", _("Rejected")


# A group of states goes after the class, not in its body.
CLOSED_REVIEW_STATES = frozenset({ReviewStates.SUBMITTED, ReviewStates.REJECTED})

state = models.CharField(
    max_length=10, choices=ReviewStates.choices, default=ReviewStates.IN_REVIEW
)
# A subset is picked from the enum, not typed out again.
decision = serializers.ChoiceField(
    choices=[c for c in ReviewStates.choices if c[0] in CLOSED_REVIEW_STATES]
)
```

Semgrep rejects a new class that lists `CHOICES` by hand, and a literal list or
a constant passed as `choices=` (`semgrep/enums.yaml`). The older ones are recorded in
`docs/architecture/enum-baseline.json`: do not copy them, and do not add to it.
After converting one, drop it from the baseline:

```bash
uv run --no-project --with semgrep==1.189.0 python scripts/check_enum_baseline.py --write
```

**Converting a class with `CHOICES`:**

- **State groups.** In the body of an enum, `SUBMITTED` is still the tuple
  `("submitted", "Submitted")`. A group defined there raises `TypeError`
  or, under `nonmember()`, holds tuples, so that `state in GROUP` is always
  false. Move groups after the class.
- **`VALUES`.** In some classes it holds the values, in others the labels.
  Look at how it is built before replacing it with `.values` or `.labels`.
- **Migrations.** None is needed while the values, the labels and their order
  stay the same; `makemigrations --check` tells.

### Static guardrails (`semgrep`)

Repository-local Semgrep rules live in `semgrep/` (`locking.yaml`,
`http_layer.yaml`, `services.yaml`, `drf_openapi.yaml`, `security.yaml`,
`enums.yaml`, `settings_groups.yaml`, `settings_reads.yaml`), each with colocated `# ruleid:` / `# ok:` unit tests
(`semgrep/*.py`). They enforce:

- ORM locking & transaction safety (`select_for_update(of=("self",))` with
  `select_related()`, no `Exists()` inside `FOR UPDATE`, `.order_by("pk")` on
  multi-row `pk__in` locks, no discarding `select_for_update().get(pk=obj.pk)`
  before `obj.save()`, no Celery `.delay()`/`.apply_async()` or synchronous
  `requests`/`httpx` inside `transaction.atomic()`). For indivisible
  multi-table lock sequences shared across modules, put the composite helper in
  a package `locks.py` (e.g. `waldur_core.checklist.locks.lock_checklists`,
  `marketplace.accounts.locks.lock_offering_user_with_parents`,
  `marketplace.usage.locks.lock_usage_and_resource`); keep ordinary single-table
  `select_for_update()` calls inline next to their business logic.
- Service/HTTP layering (`no-atomic-in-migrated-http-layer` for migrated
  marketplace contexts) and `event_logger.emit(..., scopes=[...])` in
  marketplace.
- DRF/OpenAPI invariants (`@extend_schema(request=None)` on mutating `@action`
  methods that do not use `request` — autofixable via
  `uv run python scripts/check_action_request_none.py --fix <file>`, a method
  that declares a serializer in `@extend_schema(request=...)` and reads the
  body also calls `is_valid()`, no
  `*_serializer_class = EmptySerializer`, `swagger_fake_view` guard before
  Constance `config.*` in `Serializer.get_fields()`).
- Security invariants (no `.raw()`/`.extra()`/`RawSQL()`, `mark_safe()`,
  `eval()`/`exec()`, `pickle.load(s)`, `subprocess(..., shell=True)`, unsafe
  `yaml.load()`, or hardcoded `verify=False`).
- Runtime settings read through their typed group, not `config.<KEY>`, and no
  models in `settings_groups.py` (see `docs/constance-settings.md`).
- One way to define an enum (see [Enums](#enums)). These two rules have a
  baseline, so `scripts/check_enum_baseline.py` runs them.

Commands:

```bash
uvx semgrep --test --metrics=off semgrep/
uvx semgrep scan --config semgrep/ --max-target-bytes 5000000 --timeout 0 --metrics=off \
  --exclude-rule semgrep.literal-choices --exclude-rule semgrep.named-choices \
  --exclude-rule semgrep.plain-choices-class \
  --error src/
uv run --no-project --with semgrep==1.189.0 python scripts/check_enum_baseline.py
uv run python scripts/check_nosemgrep.py src/
```

**Suppressing a finding:** bare `# nosemgrep` is rejected by `prek` and CI
(`scripts/check_nosemgrep.py`). Legitimate exceptions must name the rule ID,
state a concise justification after `--`, and cite a tracking issue:

```python
# nosemgrep: semgrep.unsafe-yaml-load -- NoAliasSafeLoader subclasses yaml.SafeLoader [#1696]
```

#### Marketplace bounded contexts and package anatomy

`waldur_mastermind.marketplace` is organized into 9 bounded contexts. **Before
modifying a marketplace package, read its context's `CONTEXT.md` (`<= 150`
lines)** to check owned models, overloaded domain terms, ports/events, and core
invariants instead of scanning multi-thousand-line modules:

1. **Catalog** (`catalog`): `src/waldur_mastermind/marketplace/catalog/CONTEXT.md`
2. **Pricing** (`pricing`): `src/waldur_mastermind/marketplace/pricing/CONTEXT.md`
3. **Offering features** (`slurm_qos`, `software_catalog`, `maintenance`): `src/waldur_mastermind/marketplace/slurm_qos/CONTEXT.md`
4. **Provisioning** (`orders`, `resources`): `src/waldur_mastermind/marketplace/orders/CONTEXT.md`
5. **Provider accounts** (`accounts`, `posix`, `resource_projects`): `src/waldur_mastermind/marketplace/accounts/CONTEXT.md`
6. **Metering** (`usage`): `src/waldur_mastermind/marketplace/usage/CONTEXT.md`
7. **API keys** (`api_keys`, `s3_browser`): `src/waldur_mastermind/marketplace/api_keys/CONTEXT.md`
8. **Site agent** (`site_agent`): `src/waldur_mastermind/marketplace/site_agent/CONTEXT.md`
9. **Operations** (`offering_templates`, `offering_merge`, `stats`): `src/waldur_mastermind/marketplace/offering_templates/CONTEXT.md`

Standard internal package anatomy across marketplace contexts:

- `models.py` (or `models/`): ORM models, custom `QuerySet` methods, local FSM transitions
- `services.py` (or `services/`): transactional, `Request`-free command functions
- `queries.py`: non-trivial selectors and downstream `Protocol` port implementations
- `events.py` & `handlers.py`: context domain events and subscribers to upstream events
- `permissions.py`: declarative permission predicates
- `<aggregate>_checks.py` (`order_checks.py`, `resource_checks.py`, `offering_checks.py`): the rules one aggregate keeps, called by its commands; `check_*` raises, `clean_*` normalises, `*_problem` returns the refusal
- `views/`, `serializers/`, `filters.py`: thin DRF/OpenAPI HTTP adapters

Keep `CONTEXT.md` symbols accurate when renaming/moving functions — both
`scripts/marketplace_metrics.py --check` (M12) and
`src/waldur_mastermind/marketplace/tests/test_context_docs.py` verify every
dotted symbol in `CONTEXT.md`.

### Migrations

Every app keeps the name of its latest migration in `migrations/max_migration.txt`
([django-linear-migrations](https://github.com/adamchainz/django-linear-migrations),
installed with the dev dependency group). Two branches that add a migration to the
same app change the same line of that file, so the second one gets a git conflict
before it can leave develop with two leaf migrations.

- `uv run waldur makemigrations` updates the file. A migration written by hand, or
  renumbered by hand, needs the file updated too: `makemigrations --check` and
  `waldur check` fail with `dlm.E004` otherwise.
- On a conflict in `max_migration.txt` during a rebase onto develop, run
  `DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings uv run waldur rebase_migration <app_label>`
  (it needs a settings module with a database configured, `base_settings` has none).
  It renumbers your migration after develop's, repoints its `dependencies` and
  rewrites the file; then `git add` and continue the rebase. Do not resolve the
  conflict by picking either side of the file: that leaves two leaves.
- `scripts/squash_migrations.py` keeps the file on the real leaf: the squash when
  the range ends at the app's last migration, the last original otherwise.

### Serializers

```python
# Use SlugRelatedField for UUIDs
project = serializers.SlugRelatedField(slug_field="uuid", queryset=Project.objects.all())

# CRITICAL: Nullable FKs MUST use allow_null=True on SlugRelatedField
# Without it, the OpenAPI spec won't mark the field as nullable,
# and auto-generated SDK clients will crash on null values (e.g. UUID(None))
created_by = serializers.SlugRelatedField(slug_field="uuid", read_only=True, allow_null=True)
```

**Adding an offering `plugin_options` / `secret_options` key:** these are validated by strict nested serializers (`MergedPluginOptionsSerializer` / `MergedSecretOptionsSerializer`), NOT free-form `JSONField`. You **must** declare the new field on the relevant `*PluginOptionsSerializer` — DRF silently drops undeclared keys, so the write returns 200 but never persists (Homeport toggles "stay disabled"). Reading the key in the model/validator/views is not enough. See the **backend-conventions** skill for the full rule and the frontend↔serializer cross-check.

### Testing

```python
# Use established fixtures
fixture = fixtures.ProjectFixture()
# Use real roles
role = CustomerRole.SUPPORT  # Not MANAGER (doesn't exist)
```

For row-lock order, TOCTOU, and concurrency tests, use `waldur_core.core.tests.concurrency`
(`capture_row_locks`, `assert_lock_order`, `inject_before_lock`, `stale_instance`,
`run_concurrently`, `wait_until_blocked_on_us`) instead of ad-hoc SQL regexes or manual
thread teardown.

Runtime lock guardrails (`waldur_core.core.tests.lock_guardrails`, wired in `conftest.py`):

- Unordered multi-row `SELECT ... FOR [NO KEY] UPDATE` (`rowcount > 1` without outer
  `ORDER BY`, excluding `SKIP LOCKED`/`NOWAIT`) fails automatically during pytest runs,
  even if production `except Exception:` swallows the error at the query site (opt out
  locally with `allow_unordered_for_update()` or `--no-lock-guardrails`). Caveats: only
  triggers when test data has ≥2 matching rows, and accepts any outer `ORDER BY`
  (including `Meta.ordering` on a non-unique column like `-created`), so a passing run
  is a regression check rather than a formal proof.
- Run `pytest --check-signal-locks` (or `--check-signal-locks=strict`) to surface
  synchronous `pre_save`/`post_save`/`pre_delete`/`post_delete` receivers acquiring row
  locks on unlocked foreign tables.

Runtime N+1 guardrail (`waldur_core.core.tests.query_guardrails`, wired in `conftest.py`):
a test fails when a list serializer repeats a `SELECT` for a second row. Preload the
relation in the view's queryset; do not add your own new query to
`n_plus_one_baseline.txt`, which is for queries that predate your change. Remove a line
from it when you fix its query.

### Demo Presets

Demo presets are JSON files in `src/waldur_mastermind/demo_presets/presets/` that define complete marketplace ecosystems for testing and demos.

**UUID Format Rules** (CRITICAL):

- UUIDs must be **exactly 32 hexadecimal characters** (0-9, a-f only)
- **NO hyphens** - use continuous string format
- **NO letters g-z** - these are not valid hex characters
- All `*_uuid` reference fields must match the referenced entity's UUID exactly

```python
# CORRECT UUID format
"uuid": "afc00000000000000000000000000001"  # 32 hex chars

# WRONG - contains non-hex letters
"uuid": "afk00000000000000000000000000001"  # 'k' is not hex
"uuid": "af3plan0000000000000000000000001"  # 'p', 'l', 'n' are not hex

# WRONG - wrong length
"uuid": "afc0000000000000000000000000001"   # 31 chars (missing one)
```

**Reference Consistency**: When referencing entities via `*_uuid` fields (e.g., `customer_uuid`, `offering_uuid`, `plan_uuid`), ensure the UUID exactly matches the target entity's `uuid` field.

**Commands**:

```bash
# List available presets
waldur demo_presets list

# Load a preset (destructive - clears existing data)
DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings_local waldur demo_presets load <name> -y

# Dry run (preview without changes)
waldur demo_presets load <name> --dry-run
```

**Generating Billing Data**:

Use the billing data generator script to add realistic invoices, credits, and usage data to presets:

```bash
# Generate 12 months of billing data (invoices, credits, usages)
python scripts/generate_preset_billing_data.py src/waldur_mastermind/demo_presets/presets/<preset>.json

# Generate with specific months and reproducible seed
python scripts/generate_preset_billing_data.py preset.json --months 6 --seed 42

# Save to a different file
python scripts/generate_preset_billing_data.py input.json --output output_with_billing.json
```

The script generates:

- Invoices (monthly for each consuming customer)
- Invoice items (per-resource cost breakdown)
- Customer credits (organization-level allocations)
- Project credits (project-level allocations)
- Component usages (resource usage with growth trends)
- Component user usages (per-user breakdown for reporting)

## REST API Development (DRF)

### ViewSet Structure

```python
class MyViewSet(ActionsViewSet):
    queryset = MyModel.objects.all()
    serializer_class = MySerializer
    filterset_class = MyFilter
    lookup_field = "uuid"

    # Permissions per action
    list_permissions = [permission_factory(PermissionEnum.VIEW_X)]
    create_permissions = [permission_factory(PermissionEnum.CREATE_X)]

    # Disable unwanted actions
    disabled_actions = ["destroy"]
```

### Custom Actions

**ALWAYS use serializers** for ViewSet actions - for both input validation and output schema generation.
This ensures proper OpenAPI documentation and consistent API contracts.

```python
# Define serializers for your action responses
class MyActionResponseSerializer(serializers.Serializer):
    """Serializer for MyAction response - used for OpenAPI schema."""
    field_name = serializers.CharField()
    count = serializers.IntegerField()

# In the ViewSet:
@extend_schema(
    summary="Perform my action",
    responses={200: MyActionResponseSerializer(many=True)},
    description="Description for OpenAPI docs.",
)
@action(detail=True, methods=["post"])
def my_action(self, request, uuid=None):
    """Docstring becomes OpenAPI description."""
    instance = self.get_object()
    serializer = MyActionSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    # ... implementation
    response_data = [{"field_name": "value", "count": 42}]
    response_serializer = MyActionResponseSerializer(response_data, many=True)
    return Response(response_serializer.data)

# Define permissions for custom action
my_action_permissions = [permission_factory(PermissionEnum.ACTION_X)]
# Link serializer class for the action
my_action_serializer_class = MyActionSerializer
```

### OpenAPI Schema Customization

**Quick decision guide:**

- Endpoint-specific parameters → `@extend_schema` decorator
- Custom field types → Extension in `openapi_extensions.py`
- Hide endpoints → `disabled_actions` list on ViewSet
- Schema-wide changes → Hook in `schema_hooks.py`
- Count (`*Count` SDK method) for a detail list action → `@count_action` decorator (collections get one automatically)

```python
from drf_spectacular.utils import extend_schema, OpenApiParameter

@extend_schema(
    parameters=[
        OpenApiParameter("o", {"type": "string", "enum": ["name", "-name"]},
                        location=OpenApiParameter.QUERY,
                        description="Ordering field"),
    ],
)
@action(detail=True)
def items(self, request, uuid=None):
    ...
```

**Validate schema:** `uv run waldur spectacular --validate`

See `docs/guides/openapi.md` for detailed patterns.

**IMPORTANT: No database access during schema generation**

When customizing serializer `get_fields()` or similar methods, **never access the database
or Constance config** without first checking for schema generation context. Schema generation
runs without a database connection.

The OpenAPI schema should show **all possible fields** that could be returned, not a minimal
set. This allows API consumers to see the maximum possible response shape.

```python
def get_fields(self):
    fields = super().get_fields()

    # ALWAYS check for schema generation FIRST, before any DB/Constance access
    if getattr(self.context.get("view"), "swagger_fake_view", False):
        return fields  # Return ALL fields for OpenAPI schema

    # Now safe to access database or Constance config
    some_config = MySettings.load().some_setting
    # ... filter fields based on config
```

## Documentation Structure

Detailed guides are in `docs/guides/`:

- **Development Philosophy**: `development-philosophy.md` - Core principles and process
- **Architecture**: `waldur-architecture.md` - Django app structure and patterns
- **Modularization & Contexts**: `modularization.md` - Module boundaries (`tach`), marketplace bounded contexts, glossary, and package anatomy
- **Testing Guide**: `waldur-testing-guide.md` - Test writing best practices
- **Type Checking**: `type-checking.md` - `uv run ty check`, its baseline of older errors, and typing Django models
- **Code Style**: `waldur-code-style.md` - Formatting and conventions
- **Permissions**: `waldur-permissions.md` - Permission system details
- **Media Access**: `media-access.md` - Who may download an uploaded file
- **Resource Projects**: `resource-projects.md` - ResourceProject model, offering roles, invitations, and RoleAvailability
- **Build Commands**: `build-commands.md` - Test/lint/build commands
- **OpenAPI Schema**: `openapi.md` - drf-spectacular customization patterns

## Quick Commands

```bash
# Run tests
DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings_local uv run pytest

# Lint/format
uvx prek run --all-files

# Lint markdown
mdl --style markdownlint-style.rb docs/

# Validate OpenAPI schema
uv run waldur spectacular --validate
```

## Development Workflows

### Extended Thinking Mode

Use the word "think" to trigger Claude's extended reasoning for complex problems:

- "Think about the best approach to implement user notifications"
- "Think through the database schema changes needed"
- "Think about potential performance implications"

### Test-Driven Development Workflow

1. **Red Phase**: Write failing tests first
2. **Green Phase**: Implement minimal code to pass
3. **Refactor Phase**: Improve code while tests pass
4. **Verify**: Use independent subagent review

### Visual Development (UI Changes)

1. **Provide Context**: Share screenshots or design mockups using drag & drop
2. **Implement Changes**: Use implementation agent for UI modifications
3. **Visual Validation**: Take screenshots of results using browser tools
4. **Iterate**: Compare before/after, iterate 2-3 times for refinement

#### Screenshot Integration Best Practices

- **Before Changes**: Capture current state with `mcp__playwright__browser_take_screenshot`
- **After Changes**: Take new screenshots to compare results
- **Specific Elements**: Screenshot individual components when relevant
- **Multiple Viewports**: Test responsive design with different browser sizes
- **Error States**: Capture error conditions and edge cases

#### Browser Tool Usage

```bash
# Navigate to page
mcp__playwright__browser_navigate --url "http://localhost:8000/admin"

# Take full page screenshot
mcp__playwright__browser_take_screenshot --fullPage true

# Take element screenshot
mcp__playwright__browser_take_screenshot --element "Submit button"

# Resize for responsive testing
mcp__playwright__browser_resize --width 375 --height 667
```

### Issue Workflow

Issues live in GitLab, in the tracker of the repo they belong to — this repo's are at
`waldur/waldur-mastermind`. Jira (`WAL-1234`) was the tracker until August 2026; its unresolved
backlog was migrated here under the `jira-migrated` label, and no new Jira issues are opened.

#### 1. Analyze the Issue

- Fetch issue details with `glab issue view <n>` (`-c` for comments, `-F json` to parse). Use
  `glab` for all GitLab access — not the `mcp__gitlab__*` tools
- Determine issue type: **bug** (fix) or **feature/improvement** (other)
- Check if the issue is already resolved or needs work
- Comment the analysis on the issue before starting, and set `workflow::in-progress`

#### 2. Prepare the Branch

```bash
# Ensure on latest develop branch
git checkout develop
git pull origin develop

# Create appropriate branch, numbered after the issue in THIS repo:
git checkout -b fix/46-short-desc        # bugs
git checkout -b feature/46-short-desc    # features/improvements
```

Do not use GitLab's "create branch from issue" default (`46-project-credit-ledger`) — it carries
no repo context, and copying such a name into homeport or docs points it at a different issue.
When the driving issue lives in **another** repo, leave the number out of the branch name
entirely (`feature/short-desc`) and qualify it in the commit subject instead.

#### 3. Implement Changes

- Follow TDD workflow (tests first)
- Study existing patterns before coding
- Make minimal, focused changes

#### 4. Commit Changes

```bash
# Only add files created/modified as part of this work
git add <specific-files>

# Commit with proper descriptive message, issue reference at end of first line
git commit -m "Add validation for resource quota limits [#46]"

# ...or, when the issue lives in another repo, qualify it — a bare #46 would
# autolink to THIS project's issue 46, which is unrelated work
git commit -m "Expose the country list in settings metadata [waldur/waldur-homeport#50]"
```

`Closes #46` belongs in the MR description, and only in the MR of the repo that owns the issue,
so that a docs or frontend MR merging first cannot close a half-finished issue.

**Important**: Do NOT add unrelated files to the commit.

#### 5. Report to User

Provide a summary including:

- What was analyzed
- What changes were made (files modified/created)
- How to test the changes
- Any follow-up actions needed

### Multi-Agent Coordination

- **Planning**: implementation agent creates feature plan
- **Development**: implementation agent builds code
- **Testing**: test-generator agent creates comprehensive tests
- **Review**: code-reviewer agent validates quality
- **Documentation**: docs-writer agent updates documentation

## Subagents

Specialized subagents are defined in `.claude/agents/` following Claude Code conventions:

- **code-reviewer**: Reviews code for Django best practices and Waldur conventions
- **test-generator**: Generates tests following project patterns
- **implementation**: Implements features using established patterns
- **performance-analyzer**: Analyzes and optimizes performance
- **docs-writer**: Creates concise, accurate documentation

### Using Subagents

Subagents are automatically available. When you need specialized help, Claude will use the appropriate subagent. You can also explicitly request them:

- "Use the code-reviewer subagent to review src/waldur_core/permissions/"
- "Use the test-generator subagent to create tests for CallViewSet"
- "Use the docs-writer subagent to document the new API endpoints"

See `CLAUDE_SUBAGENT_USAGE.md` for detailed examples and workflows.

## Demo Preset UUIDs

When creating or modifying JSON files in `src/waldur_mastermind/demo_presets/presets/`:

### UUID Format Rules

UUIDs must be **exactly 32 hexadecimal characters** (0-9, a-f only). Invalid characters cause import failures:

```text
✓ Valid:   "a3000000000000000000000000000001"
✓ Valid:   "f3000000000000000000000000000005"
✗ Invalid: "p3000000000000000000000000000001"  (p is not hex)
✗ Invalid: "o3000000000000000000000000000001"  (o is not hex)
```

### Entity Prefix Convention

Use hex-safe prefixes to organize UUIDs by entity type:

| Entity Type | Prefix | Example |
|-------------|--------|---------|
| Users | `00` | `00000000000000000000000000000001` |
| Customers | `a3` | `a3000000000000000000000000000001` |
| Projects | `c3` | `c3000000000000000000000000000001` |
| Resources | `d3` | `d3000000000000000000000000000001` |
| Offerings | `f3` | `f3000000000000000000000000000001` |
| Orders | `73` | `73000000000000000000000000000001` |
| Policies | `93` | `93000000000000000000000000000001` |
| Plans | `b3` | `b3000000000000000000000000000001` |
| Categories | `e3` | `e3000000000000000000000000000001` |

### Generating Valid UUIDs

```python
# Generate a valid preset UUID with a prefix
def make_preset_uuid(prefix: str, number: int) -> str:
    """Generate a 32-char hex UUID for presets."""
    suffix = f"{number:030x}"  # 30 hex digits, zero-padded
    return f"{prefix}{suffix}"[-32:]

# Examples:
make_preset_uuid("a3", 1)   # "a3000000000000000000000000000001"
make_preset_uuid("f3", 10)  # "f300000000000000000000000000000a"
```

## Remember

- Incremental progress over big changes
- Learning from existing code over assumptions
- Pragmatic over dogmatic
- Clear intent over clever code

When in doubt, check the existing codebase for patterns.
