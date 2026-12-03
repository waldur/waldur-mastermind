# Modularization and Dependency Boundaries (`tach`)

Waldur MasterMind uses [`tach`](https://docs.gauge.sh/) to enforce static module
boundaries across all Django apps and packages under `src/` with zero runtime
overhead.

Configuration lives in `tach.toml` at the repository root and is checked
automatically in pre-commit (`tach-check`, `tach-check-external`) and GitLab CI
(`Check module boundaries`).

## Rules `tach.toml` enforces

- **Every package is declared** (`root_module = "forbid"`): a new package under
  `src/` that is not a `[[modules]]` entry fails the check.
- **Declared dependencies are exact** (`exact = true`): an import needs an
  entry in the module's `depends_on`, and an entry no import uses is an error
  too, so removing the last import of a dependency means removing the entry.
- **No hidden imports**: `include_string_imports = true` reads a string that
  names a module (a Celery task name, a `mock.patch` target, a dotted path in
  settings) as an import of it, and `ignore_type_checking_imports = false`
  counts imports under `if TYPE_CHECKING:`.
- **Layers** (`layers` with `layers_explicit_depends_on = true`): every module
  declares its `layer`, and a dependency on a higher layer fails even when it
  is listed in `depends_on`.
- **Ignore directives need a reason and a use**: `[rules]` sets
  `require_ignore_directive_reasons` and `unused_ignore_directives` to
  `"error"`, so a `# tach-ignore` carries its reason and is removed with the
  import it covers.
- **Third-party imports match `pyproject.toml`**: `tach check-external` compares
  them; `[external]` maps packages whose import name differs (`rename`) and lists
  runtime-only ones (`exclude`).

Migrations, tests, `docs/`, `scripts/` and `docker/` are excluded, so
historical migrations and cross-app test fixtures do not shape the production
boundaries.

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
# (review the diff carefully; never add an upward dependency)
uv run tach sync

# Visualize the module dependency graph as Mermaid
uv run tach show --mermaid -o -

# Run only tests impacted by changes relative to develop
uv run tach test --base origin/develop

# List the dependencies the ORM creates and tach.toml does not declare
DJANGO_SETTINGS_MODULE=waldur_core.server.base_settings \
    uv run python scripts/orm_coupling_report.py --scope waldur_mastermind.marketplace --details
```

## What `tach` does not see

`tach` reads imports. The ORM reaches other modules' models without one:

- a lookup through a relation, `filter(resource__offering__customer=...)`;
- a reverse accessor, `plan.resource_set`;
- a serializer `source="resource.offering.name"`;
- a foreign key declared by name, `ForeignKey("OfferingTemplate")`;
- `apps.get_model("marketplace", "Order")`.

So a module can satisfy `tach check` and still depend on a module it does not
declare, even one in a higher layer. `scripts/orm_coupling_report.py` lists
these reaches and marks the ones that go upward. It is conservative: a lookup
whose model it cannot pin down counts only when every model it could start
from reaches an undeclared module, and a lookup that ends on a relation
compares the key and joins nothing, so it does not count.

Treat a reach it reports like an import: declare the dependency when it points
the right way, or move the code or put a port in front of it when it does not.
The kernel's `apps.get_model` lookups (`managers`, `billing_mode`) are the
known exception; see the kernel below.

## Layers

Modules are grouped top-to-bottom into six layers. A module may depend on its
own layer and the layers below it, never on a layer above:

```mermaid
flowchart TD
    composition["composition (waldur_core.server, waldur_mastermind.demo_presets)"]
    integrations["integrations (auth, cloud/compute providers, marketplace_* bridges)"]
    supporting["supporting (invoices, billing, proposal, policy, support, chat, ...)"]
    marketplace["marketplace (marketplace, its domains and kernel, marketplace_metrics)"]
    tenancy["tenancy (structure, quotas, users, onboarding, checklist, changelog)"]
    kernel["kernel (core, permissions, logging, configuration, media, common)"]

    composition --> integrations
    integrations --> supporting
    supporting --> marketplace
    marketplace --> tenancy
    tenancy --> kernel
```

- `waldur_core` (version metadata) and `waldur_core.core` (shared mixins, base
  views, serializers and models) are `utility = true`: every module may import
  them without listing them, while `waldur_core.core`'s own `depends_on` is
  still enforced.
- `waldur_core.server` has `visibility = []`: no module may import it.
  `waldur_mastermind.demo_presets` is visible to `waldur_core.server` only.
- A lower layer that needs behaviour from a higher one declares a hook or a
  signal, and the higher layer registers with it from its `AppConfig.ready()`:
  `waldur_core.core.hooks`, `waldur_core.structure.hooks`,
  `waldur_mastermind.marketplace.hooks`.

## Public interfaces

`[[interfaces]]` is not used yet. When a module gets a facade, list what it
exposes, and suppress the few imports that still bypass it with a reason that
names the issue tracking their migration:

```toml
[[interfaces]]
from = ["waldur_mastermind.marketplace"]
expose = ["services.*", "events.*", "contracts.*"]
```

```python
# tach-ignore(waldur/waldur-mastermind#46: migrate caller to the marketplace facade)
from waldur_mastermind.marketplace.resources.models import Resource
```

## The marketplace

`waldur_mastermind.marketplace` is one Django app (`app_label = "marketplace"`)
split into domain packages, each its own module in `tach.toml` under
`layer = "marketplace"`.

### Domains

| Domain | Owns |
|--------|------|
| `catalog` | offerings, plans, components, categories, service providers |
| `resources` | resources and their lifecycle, limits, end dates, moves, teams |
| `orders` | orders, their processing and approval |
| `usage` | component usage, usage limits and reports |
| `accounts` | offering users, robot and service accounts, usernames, consent |
| `posix` | POSIX ids, provider project groups, the GLAuth directory |
| `site_agent` | site agent messages and configuration |
| `api_keys` | resource API keys and their spending |
| `resource_projects` | sub-projects within a resource |
| `maintenance` | maintenance announcements |
| `offering_templates`, `offering_merge`, `software_catalog`, `slurm_qos`, `s3_browser` | the feature each is named after |
| `stats` | read-only aggregates over the domains; no domain depends on it |
| `shared` | fields, validators, log and permission helpers every domain uses |

Dependencies point from a downstream domain to an upstream one, never back:

- **`catalog` imports no other domain**, and every domain may depend on it. A
  few ORM reaches remain (its offering users, its plans' resources, its
  partitions and QoS profiles, its template); `orm_coupling_report.py` lists
  them.
- `resources` is upstream of `posix` and `api_keys`; `accounts` is upstream of
  `resource_projects`.
- Seven pairs still depend on each other: `accounts`↔`posix`,
  `accounts`↔`resources`, `api_keys`↔`site_agent`, `orders`↔`resources`,
  `orders`↔`site_agent`, `resources`↔`site_agent` and `resources`↔`usage`.
  Do not add a new pair; an import that would create one is a sign that the
  code belongs in the other domain or behind a port.

### When an upstream domain needs a downstream one

An upstream domain never imports a downstream one. It uses one of these
instead.

**Ports.** The upstream domain declares a `Protocol` and a `register()`/`get()`
pair; the downstream domain implements it, and `MarketplaceConfig.ready()`
registers the implementation. A port answers with values, or with subqueries
and expressions where the caller builds a queryset, never with the downstream
model.

| Port | Answered by | What it answers |
|------|-------------|-----------------|
| `catalog.agent_configuration` | `site_agent.policy` | what an offering's agent configuration may hold, who may change it, what a change sets off |
| `catalog.provider_accounts` | `accounts.policy` | username conflicts and adoption on shared accounts, who holds an account on an offering |
| `catalog.offering_resources` | `resources.offering_resources` | who uses an offering, whether an offering or plan is in use, its scope resource, a project's VPC |
| `catalog.role_scopes` | `resources.role_scope`, `resource_projects.role_scope` | where an offering's roles are granted: the objects of an offering and of a resource |
| `resources.resource_api_keys` | `api_keys.resource_api_keys` | whether a resource has API keys, and how many per state |

**Signals and registries** in the kernel. The upstream domain fires them and
the downstream one connects in `ready()`:

- `signals.offering_moved` and `signals.resource_moved`, sent inside the
  transaction that moves the offering or resource (`posix` ensures project
  groups);
- `signals.offering_resource_options_changed`, sent after an offering's
  options are saved (`resources` gives its resources the option values they
  lack, as `catalog.options.k8s_egress` says);
- `dependents.register_component_renamer` and `register_component_remover`,
  called inside the transaction that renames or removes a component
  (`resources`, `api_keys`, `site_agent`);
- model signals, such as the offering state change `resources` follows to
  update the availability of the offering's scope.

**Composition** in the app shell. A route whose actions belong to several
domains is one viewset composed from each domain's mixin; the mixin carries its
actions with their `<action>_permissions`, `<action>_serializer_class` and
`access_declarations`, which `core.access` merges along the MRO. Refer to the
composed class: it is the one routed, and the base lacks the domain actions.

| Route | Composed in | Base | Mixins from |
|-------|-------------|------|-------------|
| `/api/marketplace-provider-offerings/` | `provider_offerings` | `catalog.views.BaseProviderOfferingViewSet` | `accounts`, `maintenance`, `offering_templates`, `orders`, `posix`, `resources`, `site_agent`, `slurm_qos`, `software_catalog`, `stats` |
| `/api/marketplace-service-providers/` | `service_providers` | `catalog.views.BaseServiceProviderViewSet` | `accounts`, `posix`, `site_agent`, `stats` |
| `/api/marketplace-plans/` | `provider_plans` | `catalog.views.BaseProviderPlanViewSet` | `usage` |
| `/api/marketplace-provider-resources/` | `provider_resources` | `resources.views.ProviderResourceViewSet` | `posix` |

A new action goes into the mixin of the domain it acts on, or into the base
when it acts on the base domain's object alone.

**Serializer fields from another domain.** An offering's detail serializers
show data other domains own (`software_catalogs`, `partitions`,
`qos_profiles`). `catalog` keeps the names in
`ProviderOfferingDetailsSerializer.Meta.fields`, so they keep their place in
the API, and the owning domain fills them in through `pre_serializer_fields`
(`software_catalog.serializers.add_software_catalogs`,
`slurm_qos.serializers.add_partitions_and_qos_profiles`).
`MarketplaceConfig.ready()` connects them with one receiver that checks
`issubclass` on every call: a signal's sender is the exact class, and
subclasses such as booking's `OfferingSerializer` are declared in other apps,
some after `ready()` runs.

A rule that reads only the upstream domain's own data stays there, even when
it names a downstream model: whether an offering can give resource project
roles is `catalog`'s, read from its `enable_resource_projects` option, and it
names the model by its content type rather than importing it.

### App shell and kernel

The root package is the app shell, and no domain depends on it. It holds:

- `apps.py` (signal connections, port registrations, the `ready()` imports
  that register hooks), `urls.py`, `extension.py`, `admin.py`;
- the composed viewsets above;
- `models.py`, which imports every domain `models` module so Django registers
  their models. Import a model from the domain that owns it
  (`from waldur_mastermind.marketplace.catalog import models as catalog_models`)
  so `tach.toml` records the dependency. Ruff's `TID251` (`banned-api` in
  `pyproject.toml`) refuses `waldur_mastermind.marketplace.models` outside
  tests, migrations and `demo_presets`, whose `DemoPresetLoad` is the one model
  the root defines. It sees absolute imports only, so never write a relative
  `from .. import models` in a domain;
- `tasks.py`, which defines `send_metrics` and imports every domain `tasks`
  module: Celery autodiscovery imports only this module, so a domain task that
  nothing imports here is never registered.

Only the composition layer and a few apps above the marketplace import the
root package, for its model registration or its tasks.

The kernel is the set of root modules the domains build on. Each is its own
module in `tach.toml`, so a domain that uses one depends on that file and not
on the app shell. A kernel module never imports a domain.

- `enums`, `exceptions`, `attribute_types`, `import_fields`, `secret_options`,
  `order_callback`: vocabulary;
- `signals`, `hooks`, `dependents`: the signals and registries other apps and
  domains plug into;
- `managers`, `filter_mixins`: querysets and filter helpers. `managers` reads
  the models it queries from the app registry (`apps.get_model("marketplace",
  ...)`), as does `billing_mode`: the domains' models modules import them while
  they load, and an import back would leave the first models module
  half-defined;
- `permissions`: the checks several domains share
  (`has_project_permission`, `user_holds_role_in_project_scope`,
  `ORDER_PROVIDER_SOURCES`);
- `utils`: helpers no domain owns (`parse_date`, `UsernameGenerationPolicy`,
  `get_model_serializer`, `get_viewset_from_basename`);
- `plugins` (`PluginSpec`), `billing_mode`, `billing_utils`, `model_lists`;
- `processors`: the order processors provider plugins subclass. A domain
  imports them from `orders.processors`, where they are defined;
- `task_names`: see Celery tasks below.

The annotations of `plugins`, `billing_mode`, `billing_utils` and
`model_lists` name domain models. Those imports sit under `TYPE_CHECKING` with
a `# tach-ignore(type-only: ...)` directive. `tach-ignore` is used only for
such type-only imports: a runtime import is a dependency, and is declared as
one.

### Where code goes

- **Views, serializers, filters, callbacks** live in the domain that owns the
  object; there are no root `views.py`, `serializers.py`, `filters.py` or
  `callbacks.py`. Import them from the defining module.
- **Permission checks** live with the domain they guard, in its
  `permissions.py`: `catalog` (offerings, service providers, restricted
  offerings, the provider-side admin scopes behind
  `has_offering_admin_permission` and `can_see_secret_options`), `orders`
  (approving, rejecting and creating orders), `resources` (terminating a
  resource, its end date, its team), `maintenance` and `site_agent`. Only
  checks several domains share go into the kernel `permissions`.
- **Component limits**: the rules an offering sets on its components
  (precision, bounds, derived limits, increase-only components) are
  `catalog.limits`; checking a resource's limits against its allocation,
  quotas and its project's and organization's totals is `resources.limits`.
- **Helpers, tasks and handlers** go into the owning domain's `utils.py`,
  `tasks.py` and `handlers.py`.
- **Code that registers on import** (`pre_serializer_fields` receivers,
  `structure_filters` backends) sits at the bottom of the defining module, and
  `MarketplaceConfig.ready()` imports that module so every process has it.

### Moving code between modules

- **Cross-domain helpers are imported as modules**
  (`from waldur_mastermind.marketplace.resources import utils as resources_utils`),
  not as names. That keeps imports cycle-safe where two modules use each other
  (`accounts.utils` and `posix.glauth`), and keeps
  `mock.patch("…resources.utils.is_held_by_project_grace")` effective for every
  caller.
- **Do not add re-exports**: callers, `apps.py` signal connections and
  `mock.patch` targets point at the defining module. A patch target names the module that
  looks the name up; a logger is the defining module's, and `assertLogs`
  follows it.
- **Celery tasks** are registered as `waldur_mastermind.marketplace.<name>`,
  whichever domain defines them, because beat schedules in `extension.py` and
  queued messages refer to a task by that name. Build it with
  `@shared_task(name=task_name("<name>"))`, or `task_name("tasks.<name>")` for a
  task registered under the root `tasks` module, never as a literal string:
  `include_string_imports` would read the string as an import of the app shell.
- **Signal handlers** keep their `dispatch_uid` when they move; it identifies
  the connection, not the module.

## Adding a New Django App or Package

Because `root_module = "forbid"` and `layers` are enabled, any new package under
`src/` must be added as a `[[modules]]` entry in `tach.toml` with its
`layer = "..."` and its explicit `depends_on` list (dependencies on the same or
a lower layer only).
