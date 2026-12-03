# Modularization and Dependency Boundaries (`tach`)

Waldur MasterMind uses [`tach`](https://docs.gauge.sh/) to enforce static module
boundaries across all Django apps and packages under `src/` with zero runtime
overhead.

Configuration lives in `tach.toml` at the repository root and is checked
automatically in pre-commit (`tach-check`) and GitLab CI
(`Check module boundaries`).

## Why `tach`

- **Freeze the dependency graph**: every package under `src/` is declared in
  `tach.toml` (`root_module = "forbid"`), so new untracked packages and
  accidental cross-app imports fail CI immediately.
- **No config rot (`exact = true`)**: removing the last import of a dependency
  also requires removing it from `depends_on` in `tach.toml`, locking in every
  decoupling win permanently.
- **No Django bypasses**: `include_string_imports = true` and
  `ignore_type_checking_imports = false` catch lazy string references and
  `if TYPE_CHECKING:` imports.
- **Disciplined exceptions**: `[rules]` sets both
  `unused_ignore_directives = "error"` and
  `require_ignore_directive_reasons = "error"`, so every `# tach-ignore` must
  carry a reason (such as a ticket ID) and cannot outlive the import it
  suppresses.
- **Enforced layer architecture (`layers` + `layers_explicit_depends_on = true`)**:
  global layer ordering prevents upward cross-layer imports across all 83
  modules while preserving explicit per-module `depends_on` review.
- **Public interfaces (`[[interfaces]]`)**: ready to be enabled per module as
  stable facades are introduced.

## Everyday Commands

```bash
# Validate all module boundaries (same check as CI and pre-commit)
uv run tach check

# Validate third-party imports against pyproject.toml
uv run tach check-external

# Inspect every file and line creating a dependency from a module
uv run tach report src/waldur_mastermind/invoices
uv run tach report src/waldur_core/structure --dependencies -d waldur_mastermind.marketplace

# Update tach.toml after intentionally adding or removing a dependency
# (review the diff carefully; never add new upward dependencies!)
uv run tach sync

# Visualize the module dependency graph as Mermaid
uv run tach show --mermaid -o -

# Run only tests impacted by changes relative to develop
uv run tach test --base origin/develop
```

## Target Layer Architecture

Modules in `tach.toml` are grouped top-to-bottom into six target layers.
Higher layers may depend on lower layers; lower layers must not depend on
higher layers:

```mermaid
flowchart TD
    composition["composition (waldur_core.server, waldur_mastermind.demo_presets)"]
    integrations["integrations (auth, cloud/compute providers, marketplace_* bridges)"]
    supporting["supporting (invoices, billing, proposal, policy, support, chat, ...)"]
    marketplace["marketplace (marketplace + 16 domain submodules, marketplace_metrics)"]
    tenancy["tenancy (structure, quotas, users, onboarding, checklist, changelog)"]
    kernel["kernel (core, permissions, logging, configuration, media, common)"]

    composition --> integrations
    integrations --> supporting
    supporting --> marketplace
    marketplace --> tenancy
    tenancy --> kernel
```

`waldur_core` (version metadata) and `waldur_core.core` (shared mixins, base
views/serializers/models) are marked `utility = true`, so all modules may
import them without repeating them in `depends_on`, while `waldur_core.core`'s
own `depends_on` list remains strictly enforced.

Migrations (`**/migrations/`) and tests (`**/tests/`) are excluded from
boundary enforcement so historical migrations and cross-app test fixtures do
not distort production boundaries.

## Incremental Rollout Plan

### Phase 1: Baseline (completed)

- All 66 packages under `src/` are declared in `tach.toml` with `exact = true`
  and `root_module = "forbid"`.
- CI job `Check module boundaries` and pre-commit hook `tach-check` block any
  new undeclared cross-module import.
- Upward layer dependencies are annotated in `tach.toml` with
  `# Upward dependencies (modularization debt; do not add new ones):` so
  reviewers spot regressions immediately.

### Phase 2: Burn Down Upward Cycles (completed)

All 45 original upward layer dependencies across the repository have been
eliminated across 7 incremental waves:
- **Wave 1 — Composition layer sealed (`waldur_core.server` `visibility = []`)**:
  all 7 upward edges into `waldur_core.server` have been eliminated, freeing
  `waldur_core.server`, `waldur_core.changelog`, `waldur_mastermind.feedback`,
  and `waldur_sram` from the main dependency cycle and permanently preventing
  any module under `src/` from importing `waldur_core.server`.
- **Wave 2 — Kernel decoupled from business apps and auth integrations**: all 6
  upward edges from `waldur_core.core`, `waldur_core.logging`, and
  `waldur_core.permissions` into `waldur_mastermind.*` and `waldur_auth_social`
  have been eliminated (zero `kernel -> waldur_mastermind.*` or
  `kernel -> integrations` dependencies remain).
- **Wave 3 — Tenancy quick wins (`waldur_core.users` and `waldur_core.structure`)**:
  all 8 upward edges from `waldur_core.users` (`waldur_auth_social`,
  `waldur_freeipa`, `waldur_mastermind.marketplace`) and `waldur_core.structure`
  (`waldur_auth_social`, `billing`, `invoices`, `marketplace_metrics`,
  `marketplace_remote`) have been eliminated (`waldur_core.users` now has zero
  upward dependencies).
- **Wave 4 — Marketplace quick wins and `demo_presets` extraction**:
  extracted cross-app demo-preset and structure import/export orchestration from
  `waldur_mastermind.marketplace` into the `composition`-layer app
  `waldur_mastermind.demo_presets` (`visibility = ["waldur_core.server"]`), and
  eliminated 9 upward edges from `waldur_mastermind.marketplace` (`analytics`,
  `billing`, `matrix_chat`, `notifications`, `promotions`, `support`,
  `marketplace_rancher`, `waldur_freeipa`, `waldur_pid`), reducing marketplace
  upward dependencies from 15 to 6.
- **Wave 5 — Seal `integrations` layer (`chat` and `marketplace` decoupled from providers, `policy`, and `proposal`)**:
  moved HPC chat tools into `waldur_firecrest` and VM chat tools into
  `waldur_mastermind.marketplace_openstack`, moved site-agent configuration and
  consistency schemas into `waldur_mastermind.marketplace`, and inverted the
  remaining provider, `policy`, and `proposal` hooks (eliminating 7 upward edges:
  `chat` now has zero upward dependencies, `marketplace` is down to 1 upward
  edge, and zero modules in `kernel`, `tenancy`, `marketplace`, or `supporting`
  depend on `integrations`).
- **Wave 6a — Seal `tenancy` layer (`waldur_core.structure` decoupled from `marketplace` and `proposal`)**:
  extended `waldur_core.structure.hooks` with customer-role scope sources,
  visible-customer and permission-query builders, and a cohesive
  `MarketplaceProvider`, moved `OrganizationGroupsSerializer` into
  `waldur_core.structure.serializers`, and registered all `marketplace` and
  `proposal` hooks from their `AppConfig.ready()` (`waldur_core.structure` and
  the entire `tenancy` layer now have zero upward dependencies).
- **Wave 6b — Seal `marketplace` layer (`waldur_mastermind.marketplace` decoupled from `invoices`)**:
  moved invoice-generation modules (`billing.py`, `billing_discount.py`,
  `billing_limit.py`, `billing_simulation.py`, `billing_usage.py`), billing
  management commands (`estimate_change`, `rebill_historical_usage`),
  `ProviderInvoiceItemsViewSet`, and `MarketplaceInvoiceItemsFilter*` into
  `waldur_mastermind.invoices`, injected `payment_profiles` onto
  `MarketplaceProviderCustomerSerializer` via `pre_serializer_fields`, and
  registered `InvoicesProvider` in `waldur_mastermind.marketplace.hooks`
  (`waldur_mastermind.marketplace` and the entire `marketplace` layer now have
  zero upward dependencies).
- **Wave 7 — Seal `kernel` layer (`core`, `logging`, and `permissions` decoupled from `tenancy`)**:
  introduced `waldur_core.core.hooks` (`TenancyProvider`, notification registry,
  SCIM match-attribute validator, and changelog version populator), moved
  `scim_pull_user` to `waldur_core.users`, moved `send_version_update_notification`
  and changelog version helpers to `waldur_core.changelog`, moved
  `IsStaffOrSupportUser`, backend exception classes, `get_active_tokens`,
  `GlobalUserDataAccessLogSerializer`, and permission-path traversal into kernel
  modules (with re-exports in `waldur_core.structure`), and registered
  `Customer`/`Project` signals and PAT filters from `StructureConfig.ready()`.

Current snapshot (excluding `migrations/` and `tests/`, with `waldur_core.core`
as a utility module): **67 modules, 317 declared edges, 0 upward layer
violations** across all 6 layers.

### Phase 3: Public Module Interfaces (optional, incremental)

- When exposing a module facade via `[[interfaces]]`, if a handful of legacy
  imports remain, suppress them inline with a mandatory reason/ticket reference:
  ```python
  # tach-ignore(WAL-1234: migrate caller to marketplace facade)
  from waldur_mastermind.marketplace.models import Resource
  ```
- Restrict external imports to the facade once ready:
  ```toml
  [[interfaces]]
  from = ["waldur_mastermind.marketplace"]
  expose = [
      "services.*",
      "events.*",
      "contracts.*",
  ]
  ```

### Phase 4: Enforce Layers and External Dependencies (completed)

1. **Global layer enforcement (completed)**: `layers = ["composition", "integrations", "supporting", "marketplace", "tenancy", "kernel"]`
   and `layers_explicit_depends_on = true` are enabled in `tach.toml`, and every
   `[[modules]]` entry declares its `layer`. Upward cross-layer
   dependencies are structurally impossible and fail `tach check` in CI and
   pre-commit even if listed in `depends_on`.
2. **External dependencies (completed)**: `[external]` in `tach.toml` maps
   non-matching import/package names (`rename`) and documents runtime-only
   packages (`exclude`), and `tach check-external` runs in both CI
   (`Check module boundaries`) and pre-commit (`tach-check-external`) to keep
   `pyproject.toml` aligned with actual `src/` imports.

### Phase 5: Marketplace Vertical Domain Modularization (completed)

`waldur_mastermind.marketplace` has been split vertically into 16 cohesive
domain submodules inside the single existing `marketplace` Django app (zero
Django migrations, preserving `app_label = "marketplace"`, Celery task names,
signal `dispatch_uid`s, and OpenAPI schema):

- **Shared primitives**: `waldur_mastermind.marketplace.shared`
- **Ring 1 (leaf domains)**:
  - `waldur_mastermind.marketplace.software_catalog`
  - `waldur_mastermind.marketplace.offering_merge`
  - `waldur_mastermind.marketplace.api_keys`
  - `waldur_mastermind.marketplace.maintenance`
  - `waldur_mastermind.marketplace.offering_templates`
  - `waldur_mastermind.marketplace.s3_browser`
  - `waldur_mastermind.marketplace.slurm_qos`
  - `waldur_mastermind.marketplace.resource_projects`
- **Ring 2 (mid-tier domains)**:
  - `waldur_mastermind.marketplace.accounts`
  - `waldur_mastermind.marketplace.posix`
  - `waldur_mastermind.marketplace.usage`
  - `waldur_mastermind.marketplace.site_agent`
- **Ring 3 (core domains)**:
  - `waldur_mastermind.marketplace.catalog`
  - `waldur_mastermind.marketplace.resources`
  - `waldur_mastermind.marketplace.orders`
- **Reporting (read-only aggregates over the domains above; nothing depends on it)**:
  - `waldur_mastermind.marketplace.stats`

Root `waldur_mastermind.marketplace` serves as a thin Django app shell
(`apps.py`, `urls.py`, `hooks.py`, shared metadata/enums). Four root modules
still re-export names from the domains:

- `models.py` imports every domain `models` module, which is how Django
  registers their models. It is not the way to reach a model: import it from
  the domain that owns it (`from waldur_mastermind.marketplace.catalog import
  models as catalog_models`), so `tach.toml` records which domain a module
  depends on. Ruff's `TID251` (`banned-api` in `pyproject.toml`) refuses
  `waldur_mastermind.marketplace.models` outside tests, migrations and
  `demo_presets`, whose `DemoPresetLoad` is the one model the root module
  defines. It sees absolute imports only: a relative `from .. import models`
  in a domain would slip past it, so do not write one.
- `processors.py` is the API that provider plugins subclass.
- `tasks.py` imports every domain `tasks` module. Celery autodiscovery imports
  only this module, so a domain task that nothing imports here is never
  registered.
- `handlers.py` re-exports the domain handlers that `apps.py` connects through
  it, until `utils.py`, `tasks.py` and `handlers.py` themselves are split.

#### Marketplace kernel

Some root files are not part of the app shell but the marketplace's shared
kernel: the domains build on them, and they build on no domain. Each is its own
module in `tach.toml`, at its own path, so a domain that uses one of them
depends on that file and not on the app shell:

- `enums`, `exceptions`, `attribute_types`, `import_fields`, `secret_options`,
  `order_callback`: vocabulary, with no marketplace dependency at all;
- `signals`, `hooks`, `dependents`: the registries and signals through which
  other apps and domains plug in;
- `managers`, `filter_mixins`: querysets and filter helpers;
- `utils`: helpers no domain owns (`parse_date`, `UsernameGenerationPolicy`,
  `get_model_serializer`);
- `permissions`: the checks every side of the marketplace shares,
  `has_project_permission`, `user_holds_role_in_project_scope` and
  `ORDER_PROVIDER_SOURCES`;
- `plugins` (`PluginSpec`), `billing_mode`, `billing_utils`, `model_lists`;
- `task_names`: `task_name("rotate_due_api_keys")` builds the Celery name a
  domain's task is registered under (see below);
- `processors`: the base order processors that provider plugins subclass,
  re-exported from `orders.processors` for plugins written against the old
  path. A domain imports them from `orders.processors`.

A kernel module must not import a domain. `managers` and `billing_mode` read
the models they query from the app registry (`apps.get_model("marketplace",
...)`): the domains' models modules import them while they load, and an import
back would leave the first models module half-defined. The annotations of
`plugins`, `billing_mode`, `billing_utils` and `model_lists` name domain models; those imports
sit under `TYPE_CHECKING` with a `# tach-ignore(type-only: ...)` directive,
which is the only use of `tach-ignore` in the codebase: a runtime import of a
domain from the kernel is a dependency, and declares one.

Root modules that belonged to one domain have moved to it: the resource events
of `log` to `resources.log` and `get_order_scopes` to `orders.log`,
`PublicPlanField` to `catalog.fields`, `importers` to `resources.importers` and
`resource_changes` to `orders.resource_changes`.

A task that moved to its domain keeps the Celery name it had in the root
(`waldur_mastermind.marketplace.rotate_due_api_keys`), since beat schedules and
queued messages refer to it by name. A domain writes it as
`@shared_task(name=task_name("rotate_due_api_keys"))`, or
`task_name("tasks.process_order")` for a task registered under the root `tasks`
module, not as the literal string: with `include_string_imports`, tach reads that string as an import of
the root and took every such task for a dependency on the app shell.

A permission check lives with the domain it guards, in that domain's
`permissions.py`: `catalog` (who may act on an offering or a service provider,
restricted offerings, the provider-side admin scopes behind
`has_offering_admin_permission` and `can_see_secret_options`), `orders`
(approving, rejecting and creating orders), `resources` (terminating a
resource, its end date, its team), `maintenance` and `site_agent`. Only checks
that several domains share stay in the root `permissions`, a kernel module.

Component limits are split the same way. The rules an offering sets on its
components (precision, bounds, derived limits, increase-only components) are
`catalog.limits`; checking a resource's limits against what is allocated to it,
its quotas and its project's and organization's totals, is `resources.limits`,
which builds on them. `validate_end_date` is in `resources.utils` and
`validate_endpoint_domain` in `catalog.utils`.

No domain depends on the app shell any more. Only the composition layer
(`waldur_core.server`, `demo_presets`) and a few apps above the marketplace
layer still import the root package itself, for its `models` registration or
its `tasks`.

There are no root `views.py`, `serializers.py`, `filters.py` or `callbacks.py`.
Import a view, serializer, filter or callback from the domain module that
defines it (`from waldur_mastermind.marketplace.catalog import serializers as
catalog_serializers`), so `tach.toml` records which domain each app depends on.
Code that registers something when its module loads (`pre_serializer_fields`
hooks, `structure_filters` backends) lives at the bottom of the defining module,
and `MarketplaceConfig.ready()` imports that module so every process has it.

`/api/marketplace-provider-offerings/` is served by one viewset whose actions
belong to several domains, so it is composed in the app shell:
`waldur_mastermind.marketplace.provider_offerings.ProviderOfferingViewSet`
mixes each domain's `ProviderOffering<Domain>Mixin` (in that domain's
`views.py`: `accounts`, `maintenance`, `offering_templates`, `orders`, `posix`,
`resources`, `site_agent`, `slurm_qos`, `software_catalog`) into
`catalog.views.BaseProviderOfferingViewSet`, which keeps the offering itself:
lookup, visibility, lifecycle, components, plans, import and export. A mixin
carries its actions together with their `<action>_permissions`,
`<action>_serializer_class` and `access_declarations`
(`core.access` merges those along the MRO). Every domain depends on `catalog`
and `catalog` on none of the mixins, so an action that acts on another domain
goes into that domain's mixin, not into `catalog`. Refer to the composed class
(`provider_offerings.ProviderOfferingViewSet`), which is the one routed;
the base class lacks the domain actions.

`/api/marketplace-service-providers/` is composed the same way in
`waldur_mastermind.marketplace.service_providers.ServiceProviderViewSet`:
`catalog.views.BaseServiceProviderViewSet` keeps the provider's profile, team
and API secret code, and `ServiceProvider<Domain>Mixin`s add the account
options, offering usernames and robot accounts (`accounts`), the shared GLAuth
directory (`posix`), the site agent configuration (`site_agent`) and the
statistics, read from the provider's resources and orders
(`stats.service_provider_stats`).

An offering's detail serializers show data that other domains own
(`software_catalogs`, `partitions`, `qos_profiles`). `catalog` keeps the names
in `ProviderOfferingDetailsSerializer.Meta.fields`, so they keep their place in
the API, and the owning domain fills them in through `pre_serializer_fields`
(`software_catalog.serializers.add_software_catalogs`,
`slurm_qos.serializers.add_partitions_and_qos_profiles`).
`MarketplaceConfig.ready()` connects them with one receiver that checks
`issubclass` on every call: a signal's sender is the exact class, and
subclasses such as booking's `OfferingSerializer` are declared in other apps,
some after `ready()` runs.

`catalog` imports nothing of `site_agent`. The offering stores its agent
configuration (`Offering.agent_configuration`), but what the configuration may
hold, who may change which part of it and what a change sets off belong to the
site agent. `catalog.agent_configuration` declares the port catalog calls
wherever it reads or writes the value (the serializer field, the type and scope
checks, the trust check, recording a change, export and import), and
`site_agent.policy.SiteAgentConfigurationPolicy` implements it.
`MarketplaceConfig.ready()` registers it. What follows a component rename or
removal goes through `dependents`: `register_component_renamer` and
`register_component_remover` are called inside the transaction that changes the
component, and `api_keys` and `site_agent` register there instead of being
called from `catalog`.

`catalog` calls no other domain's code: only the app shell's kernel modules
(`enums`, `managers`, `plugins`, ...) and `shared`. It no longer depends on
`orders` at all: the rule that an option value one resource or pending order
holds is taken is `orders.unique_options`, an option-change order's checks are
`orders.option_changes`, and the service provider statistics are
`stats.service_provider_stats`. Its offering access checks
(`validate_public_offering`, `validate_private_offering`) name the order only in
annotations.

It does not depend on `accounts` or `resource_projects` either. What it needs
to know about accounts it asks `catalog.provider_accounts`: whether a user
holds an account on an offering, who holds one (to tell them about new terms of
service), and which users hold one on a provider's offerings without terms of
service. Where an offering's roles are granted, its resources and their
resource projects, is `catalog.role_scopes`, a port `resources` and
`resource_projects` register their scopes in: catalog revokes a role that
leaves an offering on every registered scope. Whether an offering can give
resource project roles is catalog's own rule, read from its
`enable_resource_projects` option; it names the model by its content type. The serializers of offering accounts and their
checklist completions are `accounts`', `ProjectUserSerializer` is
`resources`', and an offering's resource and account counts by state are
`stats.provider_offering_stats`.

Nor does it depend on `resources`: **catalog depends on no other domain**, and
every other domain may depend on it. What catalog's own rules need to know
about the resources created from its offerings, it asks
`catalog.offering_resources`, a port `resources.offering_resources` answers:
which offerings a customer, a project or a user uses, who an offering's or a
provider's consumers are, whether an offering or a plan is in use, how many
resources hold an option value changed since ordering, the offering's scope
resource, and a project's VPC for a Kubernetes cluster. It answers with values,
or with subqueries and expressions where catalog builds a queryset, never with
the resource model. What was resources' code moved there: an offering's and a
service provider's consumer API (`ProviderOfferingResourcesMixin`,
`resources.provider_consumers` with its serializers and queries), backend id
uniqueness, `RelatedCustomersViewSet`, the handlers keeping an offering's
service settings active while it has live resources, `BaseItemSerializer`
(`resources.item_serializers`), the project's resource counts, and the rename
of a component type in resources' limits, a `dependents` renamer.

What catalog used to call is reached the other way round:

- **Ports** catalog declares and another domain implements, registered in
  `MarketplaceConfig.ready()`: `catalog.agent_configuration` (`site_agent`),
  `catalog.provider_accounts` (`accounts`: username conflicts and adoption when
  an offering or provider switches to shared accounts, and who holds an account
  on an offering), `catalog.role_scopes` (`resources`, `resource_projects`:
  where an offering's roles are granted) and `catalog.offering_resources`
  (`resources`: what catalog's rules need to know about an offering's
  resources).
- **Signals and registries** catalog fires: `signals.offering_moved`
  (`posix` re-creates the project groups), `dependents` component renamers and
  removers (`api_keys`, `site_agent`), and the offering `post_save` that
  `resources` follows to update the scope's availability.
- **Composition** in the app shell: `provider_offerings`,
  `service_providers` and `provider_plans` (`usage` adds `usage_stats`), and
  the filter backends registered in `ready()` in their old order.
- Endpoints that were another domain's move there whole:
  `GlobalCategoriesViewSet` to `resources`, `MarketplaceAPIViewSet` to `usage`.

Between the other domains the same rule holds: a dependency points
downstream, and the upstream domain asks through a port or fires a signal.

- `resources` is upstream of `posix` and `api_keys`. The GLAuth directory of
  a resource's project is `posix.views.ProviderResourcePosixMixin`, composed
  into `/api/marketplace-provider-resources/` in the app shell
  (`provider_resources.ProviderResourceViewSet` is the one routed). Moving a
  resource fires `signals.resource_moved`, on which `posix` gives the target
  project its group. Whether a resource has API keys, and how many in each
  state, it asks `resources.resource_api_keys`, a port
  `api_keys.resource_api_keys` answers.
- `accounts` is upstream of `resource_projects`. The users with a role on a
  resource or on its resource projects come from `catalog.role_scopes`: each
  scope says which of its objects belong to the resource
  (`resource_object_ids`).

Seven pairs of domains still depend on each other: `accounts`↔`posix`,
`accounts`↔`resources`, `api_keys`↔`site_agent`, `orders`↔`resources`,
`orders`↔`site_agent`, `resources`↔`site_agent` and `resources`↔`usage`.

Every domain submodule is registered in `tach.toml` under `layer = "marketplace"`
with explicit `depends_on` boundaries enforced by `tach check` and
`tach check-external` (**83 total modules, 0 upward layer violations**).

#### Wave 9: domain logic out of root `utils.py`, `tasks.py`, `handlers.py`

The three remaining horizontal root files (~16k LOC) now live next to the
models they act on:

| Domain | Helpers | Celery tasks | Signal handlers |
|--------|---------|--------------|-----------------|
| `accounts` | `utils.py` (offering users, usernames, consent, robot-account visibility), `service_accounts.py` (service/course account API client) | `tasks.py` | `handlers.py` |
| `catalog` | `utils.py` (offerings, plans, components, unique options, backend-id rules, terms of service, access subnets) | `tasks.py` | `handlers.py` |
| `orders` | `utils.py` (processing, next state, provider review, approvers) | `tasks.py` | `handlers.py` |
| `resources` | `utils.py` (termination, moves, plan periods, grace pauses, end dates, reallocation, team visibility) | `tasks.py` | `handlers.py` |
| `usage` | `utils.py` (current and period usage, usage-limit evaluation, usage reports) | `tasks.py` | `handlers.py` |
| `posix` | `glauth.py` (GLAuth records and tree, POSIX groups and allocations) | | |
| `site_agent` | `utils.py` (site-agent messages and publishing) | | `handlers.py` |

Root `utils.py` keeps only what three or more domains share: limit validation,
`UsernameGenerationPolicy`, `parse_date`/`validate_end_date`,
`validate_endpoint_domain`, and serializer lookup. Root `tasks.py` keeps
`send_metrics` and the generic list-pull tasks. Root `handlers.py` holds only
the Wave 1–8 re-exports.

Wave 9 added no name re-exports: every caller, `apps.py` signal connection and
`mock.patch` target points at the defining module. Rules for moving code
between these modules:

- **Celery registration**: autodiscovery imports only
  `waldur_mastermind.marketplace.tasks`, so that module imports every domain
  `tasks` module (as module imports at its bottom). A task moved out of it
  keeps its registered name through
  `@shared_task(name="waldur_mastermind.marketplace.tasks.<func>")`; beat
  schedules in `extension.py` refer to tasks by these names.
- **Signals**: `apps.py` connects each handler from its domain module;
  `dispatch_uid`s are unchanged.
- **Cross-domain helpers** are imported as modules
  (`from waldur_mastermind.marketplace.resources import utils as resources_utils`),
  not as names. That keeps imports cycle-safe (`accounts.utils` and
  `posix.glauth` use each other). It also keeps
  `mock.patch("…resources.utils.is_held_by_project_grace")` effective for
  every caller.
- **Patch targets** name the module that looks the name up: a moved logger
  is `waldur_mastermind.marketplace.<domain>.<module>`, and `assertLogs`
  follows it.

## Adding a New Django App or Package

Because `root_module = "forbid"` and `layers` are enabled, any new package under
`src/` must be added as a `[[modules]]` entry in `tach.toml` under its layer
section with both `layer = "..."` and its explicit `depends_on` list (downward
or same-layer dependencies only).
