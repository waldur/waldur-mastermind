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

# The marketplace's architecture metrics, with every counted site
DJANGO_SETTINGS_MODULE=waldur_core.server.base_settings \
    uv run python scripts/marketplace_metrics.py --details
```

## Architecture metrics

`scripts/marketplace_metrics.py` counts the numbers epic #1486 sets targets
for: orders built outside `orders.services`, transactions and model writes in
views and serializers, model-signal handlers on `Resource`, `Order` and
`Offering`, extension mechanisms, imports of marketplace internals from other
apps, writes to the core models from other apps, cycles between contexts,
upward ORM reaches, file size, complexity, pyright coverage, `CONTEXT.md`
files, and views, serializers and filters their own context never uses. Each
counter's docstring says exactly what it counts.

A ratchet holds a breakdown as well as a total where the total alone could
hide a regression: the signal handlers of each of the three models, and the
functions at complexity 15 or more beside those at 25 (#1730).

M13 walks every top-level symbol of a context's `views*`, `*serializers*` and
`filters*` modules through the symbols that reference it, across `src/`. A
symbol reached by the context's own urls, tasks, handlers or other non-HTTP
modules, by a module-level registration, by the app shell, or by a URLconf or
`waldur_core.server` (which route it) is in place. One that only other contexts
reach is misplaced: move it to the one context that uses it, or to `shared`
when several do. An app outside the marketplace using it as well does not
change that, since the app can import it from where it belongs; one that only
such apps use counts as published API and stays. One that nothing in
production reaches is dead: delete it, with its tests.

The baseline is `docs/architecture/marketplace-metrics.json`. The
`Check marketplace architecture metrics` CI job fails when a number gets
worse, and also when one gets better without the baseline recording it: run
`--write` and commit the file in the same merge request, so that the
improvement cannot be lost again. The script reads the context table below,
so a new domain package belongs in that table; one that is missing is listed
under M7.

## What `tach` does not see

`tach` reads imports. The ORM reaches other modules' models without one:

- a lookup through a relation, `filter(resource__offering__customer=...)`;
- a reverse accessor, `component.componentusage_set`;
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
Inside the marketplace, the report lists only these accepted reaches:

- the kernel's `apps.get_model` lookups (`managers`, `billing_mode`); see the
  kernel below;
- `Offering.template`, a foreign key to `offering_templates`: moving the
  column to the template's side would take a schema migration;
- the offering's `order_count` quota, which counts `orders.Order` rows: a
  quota field is declared on the model it counts for.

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
  `waldur_mastermind.marketplace.hooks`. The hook lives in the app that
  *calls* it: when `invoices` calls back into `promotions` or `policy` (which
  import `invoices`), the hook is `waldur_mastermind.invoices.hooks`, not a
  lower layer's registry used as a go-between.
- A new hook is a `waldur_core.core.slots.Slot` naming the app that fills it
  (`Slot[InvoicesBillingProvider]("invoices_billing",
  providing_app="waldur_mastermind.invoices")`). The higher app calls
  `slot.register(provider)` from `ready()`; registering a different provider
  twice raises. Callers read `slot.get()` when a fallback applies without the
  app, or `slot.require()` when the port is mandatory. Tests swap a provider
  with `with slot.override(...)`, never by patching module globals.
- A system check (`waldur.marketplace.E001`, `waldur.invoices.E001`) fails
  when a slot's app is installed but never filled it: a missing provider
  otherwise falls back silently, which in billing means wrong invoices.
- Hook or signal: a hook is a query, or a command whose effect the caller
  depends on (a renewal billed, a discount priced). A fact the lower layer
  only announces, with no return value and nothing it waits for, is a domain
  event (`marketplace.orders.events.ResourceLimitsApplied`,
  `invoices.events.ComponentUsageBilled`). The
  receiver decides whether the fact
  concerns it (policy, not marketplace, knows that only a downscaled or paused
  resource needs re-evaluation).
- No startup check notices a missing subscriber of a domain event: a test
  asserts each subscription the domain cannot do without, in its tier
  (`events.subscriptions(EventType)`).
- Type a provider's callbacks with the lower layer's own models (imported
  under `TYPE_CHECKING`), and give callbacks whose arguments are easy to swap
  (two dates, a year and a month) a `Protocol` with named parameters, called by
  keyword. pyright checks each registration against it: keep the hook modules
  and the modules that fill them in the `Run type checkings` CI job.

## Public interfaces

A module with `[[interfaces]]` in `tach.toml` may be imported only through
what they expose. `expose` holds regular expressions over the import path
after the module, matched whole: `models` allows
`from <module> import models`, `models\..*` a name in it, so a module is
exposed as `models(\..*)?`. `visibility` limits an interface to the modules
it lists, by exact path.

tach reads import paths, and the codebase imports modules
(`from …catalog import serializers as catalog_serializers`), so an interface
decides which of a module's submodules a caller may import, not which names
it then uses. Which views and serializers belong to which context is metric
M13 (see Architecture metrics).

`catalog` has three tiers:

| Interface | Exposes | Visible to |
|-----------|---------|------------|
| Domain | `models`, `limits`, `spending_periods`, `options`, `permissions`, `fields`, `role_scopes`, `offering_resources`, `provider_accounts`, `agent_configuration` | everyone |
| HTTP layer | `views`, `serializers`, `filters`, `utils` | the app shell and the marketplace contexts that compose or subclass them; `views` and `serializers` also to `waldur_core.server`, which registers the nested service-provider routes and names a serializers enum for drf-spectacular |
| Wiring | `urls`, `handlers`, `tasks` | the app shell |

Apps outside the marketplace that import catalog's HTTP layer or tasks today
are listed, module by module, in legacy interfaces at the end of `tach.toml`.
They are not `tach-ignore`d: an ignored import drops out of tach's dependency
graph, and a runtime import is declared as a dependency (see Where code goes).
#1495 moves each caller to a published API and removes its entry; a new
caller does not get one.

## The marketplace

`waldur_mastermind.marketplace` is one Django app (`app_label = "marketplace"`)
split into domain packages, each its own module in `tach.toml` under
`layer = "marketplace"`.

### Domains

The domain packages group into contexts. A context is the unit a change should
stay inside: packages of one context may depend on each other, and a dependency
between contexts runs one way only, from a later row of the table to an
earlier one.

| # | Context | Packages | Owns | Context doc |
|---|---------|----------|------|-------------|
| 1 | Catalog | `catalog` | offerings, plans, components, categories, service providers, and the rules an offering sets for what is ordered from it: options, component limits, spending periods | `src/waldur_mastermind/marketplace/catalog/CONTEXT.md` |
| 2 | Offering features | `slurm_qos`, `software_catalog`, `maintenance` | the feature each is named after, hung off an offering | `src/waldur_mastermind/marketplace/slurm_qos/CONTEXT.md` |
| 3 | Provisioning | `orders`, `resources` | orders and the resources they create, change and terminate: lifecycle, limits, plan periods, end dates, moves, teams | `src/waldur_mastermind/marketplace/orders/CONTEXT.md` |
| 4 | Provider accounts | `accounts`, `posix`, `resource_projects` | who a user is at a provider: offering users, robot and service accounts, usernames, consent, POSIX ids and groups, the GLAuth directory, sub-projects within a resource | `src/waldur_mastermind/marketplace/accounts/CONTEXT.md` |
| 5 | Metering | `usage` | component usage and quotas, usage and spending limits, usage reports | `src/waldur_mastermind/marketplace/usage/CONTEXT.md` |
| 6 | API keys | `api_keys`, `s3_browser` | resource API keys, their spending, and the S3 browser that signs with them | `src/waldur_mastermind/marketplace/api_keys/CONTEXT.md` |
| 7 | Site agent | `site_agent` | the agent's messages, status and configuration: an adapter over the contexts above | `src/waldur_mastermind/marketplace/site_agent/CONTEXT.md` |
| 8 | Operations | `offering_templates`, `offering_merge` | building offerings from templates, merging offerings: tools that act across the contexts above | `src/waldur_mastermind/marketplace/offering_templates/CONTEXT.md` |

`pricing` (`src/waldur_mastermind/marketplace/pricing/CONTEXT.md`), `shared`
(fields, validators, log and permission helpers) and the kernel sit under every
context. `pricing` is the ninth context — pure functions over values with no
models or tables of its own, so it has no row in the data-ownership table above.

What the contexts rest on:

- **The models form a tree rooted at `catalog`.** Every foreign key between
  packages points to an earlier context, with one exception, listed below.
- **The imports do not.** `accounts`, `orders`, `posix`, `resource_projects`,
  `resources` and `usage` import each other in one cycle, so none of them can
  be read, changed or tested apart from the rest. Most of that cycle is inside
  a context: `orders` and `resources` import each other from about fifty
  places, their models included, and `accounts` and `posix` from seventeen.
  Those are one context in two packages, kept apart for size; a port between
  them would only add indirection.
- **What crosses contexts the wrong way is small:** the table below, about
  twenty-five import sites. Removing it breaks the cycle.
- **`catalog` imports no other package**, and every context may depend on it.
  Through the ORM it reaches two, both accepted: `offering_templates` (the
  foreign key below) and `orders`, whose rows its `order_count` quota counts.
  It is also the largest package (24 models; `serializers.py` and `views.py`
  are most of it) and the one most changes touch, because a feature usually
  adds an offering rule in `catalog` and applies it in provisioning. Keep the
  rule in `catalog` (as `catalog.limits` and `catalog.spending_periods` do) and
  the provisioning side to one call. Split its large files within the package;
  more packages would not make those changes any smaller.
- **Offering features and operations change rarely.** Their worth as
  packages is that nothing else depends on them, so an optional feature can
  stay unloaded where it is not used; it is not change locality.

Dependencies against the order of the contexts. Do not add to them; remove one
when you touch its code.

| From → to | What it is | Way out |
|-----------|------------|---------|
| `resources` → `usage`, `orders` → `usage` | `Resource.spending_limits` is validated and shown through `usage.spending_limits`; `resources.limits` reads `ComponentQuota`; resource handlers call usage handlers | `usage` contributes the spending limit fields through `waldur_core.core.contributions`, answers quotas through a port, and connects its own handlers |
| `resources` → `resource_projects`, `resources` → `accounts` | resource views and serializers list resource projects, team users with consent, and a provider user's roles | mixins from `resource_projects` and `accounts` on the composed resource viewset, serializer fields through `waldur_core.core.contributions` |
| `catalog` → `offering_templates` (the foreign key `Offering.template`) | an offering records the template it was built from | the link moves to `offering_templates` |

`orm_coupling_report.py --scope waldur_mastermind.marketplace` lists the ORM
reaches between packages that `tach` does not see; the ones between contexts
count as dependencies against the order too.

Pricing rules that turn plan prices, usage amounts, limits and date windows
into billable quantities live in `pricing` (`pricing.conversion`,
`pricing.periods`; see `src/waldur_mastermind/marketplace/pricing/CONTEXT.md`),
shared by pre-order quotes and invoices without ORM access. Plan price rows stay
in `catalog`, effective billing mode resolution is the kernel's `billing_mode`
and `billing_utils`, cost estimates sit on `resources` (`CostEstimateMixin`) and
`orders` (`cost`, `old_cost`), API key spending is `api_keys.cost`, and cached
scope estimates are the `billing` app's. Put any shared quantity or price
formula in `pricing` rather than computing it separately on quotes and invoices.

### Neighbouring apps

Apps in `supporting` and `integrations` sit above `layer = "marketplace"` and
follow three boundary rules when interacting with marketplace contexts:

- **Upstream `models` are Published Language for reads**: downstream apps may
  import marketplace domain `models` and `enums` to filter, join and annotate
  `QuerySet`s downward (`PUBLIC_SURFACE` in `scripts/marketplace_metrics.py`).
- **Upstream rules are called, not copied**: a downstream serializer that
  refuses what a marketplace command would refuse calls the aggregate's
  `*_checks` module (`orders.order_checks`, `resources.resource_checks`,
  `catalog.offering_checks`), which is public as `services` is.
- **State changes go exclusively through upstream `services`**: downstream apps
  do not construct `Order` rows or mutate `Order`, `Resource` and `Offering`
  fields directly; they invoke `orders.services` (placement, review, execution
  and settlement commands) and resource/catalog command entry points.
- **Upstream-to-downstream communication never imports upward**: when a
  marketplace context needs behaviour, validation or data from `supporting` or
  `integrations`, it declares a port/guard (`dependents`, `hooks`,
  `plugins.PluginSpec`), emits a domain event/signal (`signals`), or composes
  serializer/view fields at the boundary — never an upward import or undeclared
  ORM reach.

| App | Layer | Relationship to marketplace |
|-----|-------|-----------------------------|
| `invoices` | `supporting` | Monthly customer ledger (`Invoice`, `InvoiceItem`, `CustomerCredit`, `ProjectCredit`, `MonthlyCompensation`). Reads `catalog`, `resources`, `orders` and `usage` models, shares pure formulas from `pricing`, and fills `hooks.invoices_billing` and `hooks.invoices_reporting` (`hooks.InvoicesBillingProvider`, `hooks.InvoicesReportingProvider`) so marketplace can check invoice mutability and offering costs without importing `invoices`. Its revenue figures for the reports are `invoices.reports`. |
| `billing` | `supporting` | Cached `PriceEstimate` rollups per `Project` and `Customer`. Subscribes to marketplace and invoice lifecycle signals and reads `catalog`, `resources` and `invoices`. |
| `proposal` | `supporting` | Calls for proposals, reviews and resource allocations. Reads `catalog` offerings/plans, registers `dependents.register_provider` and fills `hooks.proposal` (`hooks.ProposalProvider`) to guard offerings/plans used in active calls, and places orders through provisioning entry points. |
| `policy` | `supporting` | Cost, SLURM periodic and component usage policies (`ProjectEstimatedCostPolicy`, `CustomerEstimatedCostPolicy`, `SlurmPeriodicUsagePolicy`). Subscribes to `signals.resource_creation_validation`, `orders.events.ResourceLimitsApplied` (on commit) and `invoices.events.ComponentUsageBilled` (on commit), fills `hooks.policy` (`hooks.PolicyProvider`), and requests pause/downscale/notify actions on resources. |
| `promotions` | `supporting` | Promotional `Campaign` discounts on offerings and resources. Fills `invoices.hooks.promotions`, and subscribes to resource activation signals to apply campaign discounts. |
| `support` | `supporting` | Helpdesk/ticketing (`Issue`, `Comment`) and request-based order fulfilment (`marketplace_support`). Links issues to orders and resources. |
| `reporting` | `supporting` | The read-only statistics: `/api/marketplace-stats/` and the `state_counters`, `stats` and `stat` actions on offerings and service providers. Reads marketplace models and `resources.queries`, and imports `invoices.reports`, `support` and `promotions` directly, as one app of their layer; it mounts its viewsets on the marketplace's prefixes. A report that reads a `supporting` app lives here, not in a marketplace context. |
| `chat` | `supporting` | AI assistant tools and streaming responses. Treats marketplace models and filters as read-only query surfaces and delegates actions to validated API/service entry points. |
| `marketplace_*` (`marketplace_openstack`, `marketplace_rancher`, `marketplace_remote`, `marketplace_script`, `marketplace_site_agent`, `marketplace_support`, `marketplace_vmware`, `marketplace_openportal`) | `integrations` | Anti-corruption bridges between marketplace provisioning/metering and concrete cloud, HPC or remote backends. Each registers a `plugins.PluginSpec` with `orders.processors` subclasses, syncs backend state into `resources` / `usage` / `accounts`, and settles `Order` lifecycle via `orders.services`. |

### Cross-context glossary

Several domain nouns mean different things depending on which context uses them.
Each context's `CONTEXT.md` defines its own terms in detail; this table
disambiguates the overloaded ones across boundaries:

| Term | Meaning by context |
|------|--------------------|
| `limit` | **`catalog`**: min/max/precision/derived/increase-only rules on an `OfferingComponent` (`catalog.limits`). **`orders` / `resources`**: requested (`Order.limits`) and active (`Resource.limits`) component allocation map (`resources.limits`). **`usage` / `api_keys`**: periodic consumer `spending_limits` on `Resource` (`usage.spending_limits`) or `ResourceApiKey` (`api_keys.key_spending_limits`), and per-user `ComponentUserUsageLimit`. **`policy`**: `limit_cost` budget threshold on `ProjectEstimatedCostPolicy` / `CustomerEstimatedCostPolicy`. |
| `quota` | **`tenancy` (`quotas`)**: generic counter field (`QuotaField`) on `Customer`, `Project` or `Category`. **`usage`**: `ComponentQuota` — latest provider-reported `(usage, limit)` snapshot for a `(Resource, OfferingComponent)`. **`s3_browser`**: bucket/user object and byte quotas read live from the S3 gateway. |
| `component` | **`catalog`**: `CategoryComponent` (category rollup definition), `OfferingComponent` (billable/metered dimension of an offering), and `PlanComponent` (per-plan price and fixed amount). **`pricing` / `billing_mode`**: `EffectiveComponent` resolved for built-in vs custom plan modes. **`invoices`**: billed line-item metadata in `InvoiceItem.details` (`billing_utils.get_component_details`). |
| `period` | **`catalog`**: `LimitPeriods` (`month`, `quarterly`, `annual`, `total`) on `OfferingComponent` and spending-cap reset windows in `catalog.spending_periods`. **`pricing`**: billable interval count (`pricing.periods.get_quantity`) for a `Plan.unit`. **`resources`**: `ResourcePlanPeriod` (`[start, end)` span a resource used a plan). **`usage`**: `ComponentUsage.billing_period` (first day of the usage month). **`invoices`**: `(year, month)` accounting period of an `Invoice`. |
| `term` | **`catalog`**: `OfferingTermsOfService` legal document version requiring `UserOfferingConsent`. **`pricing` / `orders` / `resources`**: prepaid commitment duration in months (`Order.prepaid_duration`, `pricing.periods.prepaid_term_months`) up to `Resource.end_date`. |
| `usage` | **`usage`**: provider-reported consumption in `ComponentUsage` (monthly), `ComponentDailyUsage` (daily), `ComponentUserUsage` (per-user), and `Resource.current_usages` (latest snapshot). **`pricing`**: converted billable units (`pricing.conversion.convert_quantity`). **`api_keys`**: per-key `ResourceApiKeyDailyUsage`. **`invoices`**: post-paid `InvoiceItem` quantities synced from `ComponentUsage`. |
| `credit` | **`invoices`**: `CustomerCredit` (organization pool), `ProjectCredit` (project sub-allocation), and `MonthlyCompensation` (monthly credit draw offsetting invoice items). **`policy`**: live remaining credit deducted from estimated cost in `EstimatedCostPolicyMixin` gates. (Marketplace contexts own no credit models.) |
| `scope` | **`catalog`**: `Offering.scope` (backend `ServiceSettings`), `AccessSubnetOfferingScope`, and `RoleScope` (`catalog.role_scopes`). **`resources`**: `Resource.scope` (`GenericForeignKey` to the provisioned backend object, e.g. OpenStack `Tenant`). **`accounts` / `posix`**: provider-wide vs offering-level account and `PosixIdPool` sharing scope. **`usage`**: `CategoryComponentUsage.scope` (`Customer` or `Project`). **`permissions` / `policy`**: object on which a `Role` or `Policy` applies. |
| `offering user` | **`accounts`**: `OfferingUser` row representing a `User`'s account and username on a specific `Offering` (optionally linked to a shared `ServiceProviderAccount`). **`posix`**: POSIX `uidNumber`/`gidNumber` subject rendered into GLAuth LDAP (`posix.glauth`). **`usage`**: subject of `ComponentUserUsage` and `ComponentUserUsageLimit`. **`catalog`**: holder of `UserOfferingConsent` and subject of `OfferingUserAttributeConfig` exposure rules. |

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
| `catalog.provider_accounts` | `accounts.policy` | username conflicts and adoption on shared accounts, who holds an account on an offering, account counts per offering |
| `catalog.offering_resources` | `resources.offering_resources` | who uses an offering, how many resources use an offering or plan, its scope resource, a project's VPC |
| `catalog.role_scopes` | `resources.role_scope`, `resource_projects.role_scope` | where an offering's roles are granted: the objects of an offering and of a resource |
| `resources.resource_api_keys` | `api_keys.resource_api_keys` | whether a resource has API keys, and how many per state |
| `api_keys.agent_commands` | `site_agent.api_key_commands` | carrying a command on an API key to the agents, and whether one received it |

Before adding a `hooks` slot for a question about a provider app, look for an
existing contract that already carries it, named for the concept rather than
the vendor:

- what an offering type declares about itself is in its `plugins.PluginSpec`:
  `usage.utils` reads the components stored in MB (`Component.factor` 1024)
  from the OpenStack tenant type's spec;
- what an external user directory knows is `waldur_core.users`'
  `ExternalProfileProvider`: its `get_username` answers an offering whose
  username policy follows the directory. The `waldur.users.E001` check fails
  when the directory app is installed but did not register it.

A question that only one domain asks of an app above the marketplace is a
`Slot` in that domain, typed with a `Protocol` and frozen dataclasses, not a
kernel hook: the domain lists it in its own `SLOTS`, and `marketplace.checks.SLOTS`
adds those to the kernel's for `waldur.marketplace.E001`.

**Option types.** An offering option's type (`string`, `cidr`,
`k8s_cluster_config`, ...) is a subclass of `marketplace.option_registry.OptionType`,
declared in an app's `option_types` module, which `option_registry.autodiscover()`
imports from `MarketplaceConfig.ready()`. Its class attributes say what the
type accepts and stores, its `Policy` what a provider configures for it, and
its hooks the rules catalog and orders run through the runners in
`marketplace.option_registry` (`check_offering`, `check_in_project`, resource-option
pairing, ...) instead of naming the app. The built-in types are declared in
`marketplace.option_registry.builtins`, which pins the order of the API's type enum;
`marketplace.option_registry.OptionSchema` wraps an offering's `options` /
`resource_options` JSON structure; `marketplace_k8s.option_types` declares the
Kubernetes cluster types, whose rules (`marketplace_k8s.sites`, `marketplace_k8s.egress`)
read OpenStack directly.
How to declare a type, its attributes and its hooks:
`docs/guides/marketplace-custom-options.md`.

**Domain events.** The upstream domain publishes a frozen dataclass with
`waldur_core.core.events.publish(event)`, and the downstream one subscribes in
`ready()` in one of two tiers:

- `subscribe_in_transaction`: runs inside the publisher's transaction, so a
  subscriber that raises undoes the change. For what must hold or fall with
  it: billing, plan periods, project groups.
- `subscribe_on_commit`: runs once the transaction commits and never after a
  rollback; a failure is logged and the other subscribers still run. For
  external effects: Celery tasks, messages to agents, audit logs, emails. Such
  a subscriber must be idempotent.

Nothing is dispatched under `skip_side_effects()`. The dispatcher has no
startup check: a test asserts that each subscription the domain cannot do
without is in place, in its tier (`waldur_core.core.events.subscriptions()`).

- `resources.events.ResourceLifecycleEvent` (`ResourceActivated`,
  `ResourceTerminated`, `ResourcePlanChanged`, `ResourceLimitsChanged`),
  published inside the transaction of the save, with what
  `resources.lifecycle` decided the save was, by the command that saves the
  resource (`resources.lifecycle.save_and_publish`); a save no command makes
  yet is published from `post_save`. `invoices` bills from it and
  `resources` keeps plan periods by it, both in the transaction. Subscribe to
  these instead of reading `Resource.tracker` for those moments.
- `resources.events.ResourceMoved`, published by `resources.utils.move_resource`
  once the resource, its scope, its orders and its invoice items are in the new
  project, and `resources.events.ResourceGracePeriodChanged`, published when a
  grace period window opens, ends or is cancelled. `posix` ensures the target
  project's group and `marketplace_site_agent` pushes the resource to the
  offering's agent, both on commit.
- `catalog.events.OfferingMoved` and `catalog.events.OfferingResourceOptionsChanged`,
  published by `catalog.services` when an offering moves to another
  organization and when its order or resource options are saved. `posix`
  ensures the projects' groups at the new provider on commit; `resources`
  gives the offering's resources the option values they lack in the
  transaction, so the options and those values are written together.
- `catalog.events.OfferingStateChanged`, published from `post_save` by
  `catalog.lifecycle` whenever a save changes an offering's state, whoever
  writes it. `resources` disables or enables the backing service settings in
  the transaction, and marks the resources' scopes unmanageable while the
  offering is unavailable on commit. Subscribe to it instead of reading
  `Offering.tracker` for the state.
- `catalog.events.OfferingPluginOptionsChanged`, published the same way when a
  save changes an offering's plugin options, with the options it had before.
  `accounts` regenerates offering users' usernames in the transaction and
  creates the accounts a newly allowed offering could not create on commit;
  `resources` applies a changed grace length on commit; `marketplace_openstack`
  re-imports a tenant's limits when its storage mode switches, in the
  transaction; `usage` re-evaluates the resources' usage-limit restrictions
  when the action on a usage limit changes, in the transaction. Each compares
  the setting it follows.
- `catalog.events.OfferingOrderFormChanged` and
  `catalog.events.OfferingReportFormChanged`, published the same way when a
  save changes an offering's order form or resource report form, with the
  form before. `catalog` logs them, with the creation and the state changes,
  in the transaction. They differ from `OfferingResourceOptionsChanged`, which
  a catalog command publishes whenever it saves the forms.
- `catalog.events.OfferingCreated` and `catalog.events.OfferingSecretOptionsChanged`,
  published the same way when an offering is first saved and when a save
  changes its secret options. `marketplace_openstack` brings a new tenant's
  instance and volume offerings and their metrics into step, and points the
  floating IPs of a tenant offering at its external IP mapping, in the
  transaction.
- `catalog.events.OfferingComplianceChecklistChanged`, published the same way
  when a save changes the compliance checklist an offering's users fill in.
  `accounts` queues the creation, removal or replacement of their checklist
  completions, in the transaction.
- `orders.events.ResourceProvisioned`, `ResourceLimitsApplied` and
  `OrderInfoSet`, published by `orders.services` when a create or restore
  order succeeds, a limit update or renewal order applies its limits, and one
  side of an order leaves information for the other. `accounts` creates the
  project's offering users, `policy` re-evaluates a downscaled or paused
  resource against its SLURM periodic policies, and `site_agent` tells the
  agents, all on commit.

**Signals and registries** in the kernel. The upstream domain fires them and
the downstream one connects in `ready()`. The custom signals become domain
events as the command that owns each one lands (#1493):

- `signals.integration_polled`, sent by the order and resource list and
  retrieve views and the GLAuth directory views. `site_agent` records an
  agent's request against the offering's integration status; the sender names
  what it served and never whether the client is an agent;
- `dependents.register_provider`, asked before a change of an offering, plan,
  component or resource option, to refuse it or name what it affects:
  `resources` refuses deleting an offering that promised its live resources
  to stay, removing a used component, switching a billing mode or a plan's
  unit under resources, and unpairing an option resources changed; `proposal`
  speaks for its calls. `dependents.PREVIEWED` are the changes shown before
  they are made;
- `dependents.register_component_renamer` and `register_component_remover`,
  called inside the transaction that renames or removes a component
  (`resources`, `api_keys`, `site_agent`; `invoices` renames the component
  type in the offering's invoice items);
- model signals, such as the offering state change `resources` follows to
  update the availability of the offering's scope.

**Composition** in the app shell. A route whose actions belong to several
domains is one viewset composed from each domain's mixin; the mixin carries its
actions with their `<action>_permissions`, `<action>_serializer_class` and
`access_declarations`, which `core.access` merges along the MRO. Refer to the
composed class: it is the one routed, and the base lacks the domain actions.

| Route | Composed in | Base | Mixins from |
|-------|-------------|------|-------------|
| `/api/marketplace-provider-offerings/` | `provider_offerings` | `catalog.views.BaseProviderOfferingViewSet` | `accounts`, `maintenance`, `offering_templates`, `orders`, `posix`, `resources`, `site_agent`, `slurm_qos`, `software_catalog` |
| `/api/marketplace-service-providers/` | `service_providers` | `catalog.views.BaseServiceProviderViewSet` | `accounts`, `posix`, `site_agent` |
| `/api/marketplace-plans/` | `provider_plans` | `catalog.views.BaseProviderPlanViewSet` | `usage` |
| `/api/marketplace-provider-resources/` | `provider_resources` | `resources.views.ProviderResourceViewSet` | `posix` |

A new action goes into the mixin of the domain it acts on, or into the base
when it acts on the base domain's object alone.

An app above the marketplace (a provider integration, `waldur_pid`) can't be
composed in the app shell, because the shell doesn't import it. It mounts its
views and admin actions itself, and the marketplace names none of them:

- **Admin actions**: the app's `admin.py` defines them and a function that
  gets the registered admin with `admin.site.get_model_admin(model)` and
  extends its `actions`, or `extra_actions` on `ResourceAdmin`, the list-page
  buttons. The app's `ready()` calls that function: `django.contrib.admin`
  precedes every app, so autodiscovery has registered all admins by then,
  whatever the order of the apps after it. Importing the marketplace admin at
  module level instead loads it, and the serializers it imports, out of turn.
  `waldur_pid.admin` adds the DataCite actions to the offering admin.
  `marketplace_openstack.admin` adds "Restore OpenStack limits" and the
  lost-instances button to the resource admin. An `ExecutorAdminAction` added
  as an object is named by `name=`, for example `RestoreLimits(name="restore_limits")`.
- **Routes**: the app registers its own viewset on the marketplace prefix with
  a basename of its own. `waldur_openstack.instance_reports.OpenStackInstanceReportViewSet`
  serves `/api/marketplace-stats/openstack_instances/` and
  `openstack_instances_aggregate/` next to `reporting.views.StatsViewSet`;
  `invoices.service_provider_revenue.ServiceProviderRevenueViewSet` serves
  `/api/marketplace-service-providers/{uuid}/revenue/` next to
  `service_providers.ServiceProviderViewSet`; `reporting` adds the offering
  and service provider statistics actions the same way, and its
  `ProviderOfferingStatsViewSet` looks the offering up among those
  `Offering.objects.filter_for_user` shows, as the owner's list does. A viewset that only adds detail
  actions to another app's route is a `GenericViewSet` with
  `core.permissions.ActionsPermission`, so the router generates no list or
  detail route that would shadow the owner's. Paths, operation ids and schema
  components don't change.

**Serializer fields from another domain.** An offering's detail serializers
show data other domains own (`software_catalogs`, `partitions`,
`qos_profiles`). `catalog` keeps the names in
`ProviderOfferingDetailsSerializer.Meta.fields`, so they keep their place in
the API, and the owning domain fills those slots as contributions
(`software_catalog.serializers.OFFERING_SOFTWARE_CATALOGS`,
`slurm_qos.serializers.OFFERING_PARTITIONS`,
`slurm_qos.serializers.OFFERING_QOS_PROFILES`), registered in
`MarketplaceConfig.ready()`. A contribution reaches subclasses such as booking's
`OfferingSerializer` too, whenever they are declared, and loads its data for a
whole page at once; see [Field contributions](field-contributions.md).

**Filters and orderings from another domain.** Query filters and `o=` ordering
keys owned by a downstream app are registered on the upstream `ContributedFilterSet`
through `waldur_core.core.filter_contributions` from `AppConfig.ready()` (for
example `proposal`'s `accessible_via_calls`, `open_for_proposals`, and `from_award`
on `OfferingFilter` and `OrderFilter`, imported via `api_extensions`; `billing`'s
`o=estimated_cost` on `ProjectFilter`; `marketplace`'s `has_resources`,
`is_service_provider`, `service_provider_uuid`, and `AccessSubnetFilter`
`offering_uuid` / `o=offering:<uuid>`). See
[Filter contributions](filter-contributions.md).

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

The annotations of `hooks`, `plugins`, `billing_mode`, `billing_utils` and
`model_lists` name domain models. Those imports sit under `TYPE_CHECKING` with
a `# tach-ignore(type-only: ...)` directive. `tach-ignore` is used only for
such type-only imports: a runtime import is a dependency, and is declared as
one.

### Standard package anatomy

Each marketplace context package converges on a uniform internal file layout so
engineers and AI agents can locate models, commands, selectors and HTTP
adapters in one step without scanning multi-thousand-line modules:

- `CONTEXT.md` (in the context's lead package, `<= 150` lines): what the
  context owns, its ubiquitous language, public interface, subscribed events
  and core invariants; verified in CI by `scripts/marketplace_metrics.py` (M12)
  and `src/waldur_mastermind/marketplace/tests/test_context_docs.py`.
- `models.py` (or `models/`): ORM models, custom `QuerySet` / manager methods,
  and local FSM state transitions.
- `services.py` (or `services/`): transactional, `Request`-free state-changing
  command functions (consolidating legacy `service.py`, `engine.py`,
  `callbacks.py` and mutating functions in `utils.py` as packages are touched).
- `queries.py`: non-trivial read-only selectors and downstream `Protocol` port
  implementations.
- `events.py` and `handlers.py`: context domain events and subscribers to
  upstream events and signals.
- `permissions.py`: declarative permission predicates (`@access.describes` and
  `permission_factory` checks).
- `<aggregate>_checks.py` (`orders/order_checks.py`,
  `resources/resource_checks.py`, `catalog/offering_checks.py`): the rules one aggregate keeps. Commands call
  them inside their lock and transaction; a serializer or a view's
  `*_validators` may call them for an early refusal, never as the only guard.
  They check and clean, and may read rows and lock them; they never save a
  row, call a state transition, publish an event or register `on_commit`. Not
  a bare `checks.py`: that name is Django's system checks.
- `views/` (or `views.py`), `serializers/` (or `serializers.py`), `filters.py`:
  thin DRF and OpenAPI HTTP adapters that validate input, delegate mutations to
  `services.py`, and serialize output.

### Where code goes

- **Views, serializers, filters, callbacks** live in the domain that owns the
  object; there are no root `views.py`, `serializers.py`, `filters.py` or
  `callbacks.py`. Import them from the defining module. A serializer that
  only another domain's view uses belongs to that domain, even when it
  describes an offering or a service provider: the view's domain owns the
  endpoint, and M13 counts it otherwise.
- **Permission checks** live with the domain they guard, in its
  `permissions.py`: `catalog` (offerings, service providers, restricted
  offerings, the provider-side admin scopes behind
  `has_offering_admin_permission` and `can_see_secret_options`), `orders`
  (approving, rejecting and creating orders), `resources` (terminating a
  resource, its end date, its team), `maintenance` and `site_agent`. Only
  checks several domains share go into the kernel `permissions`.
- **Domain checks** go in the `<aggregate>_checks.py` of the aggregate whose
  rule it is, whoever triggers it; a term of the glossary keeps its own module
  (`catalog.limits`, `catalog.spending_periods`, `catalog.releases`), which
  the checks call. A function's verb says what it does:

  | Prefix | Does | Lives in |
  |---|---|---|
  | `check_*` | raises `ValidationError` | `*_checks`, glossary modules |
  | `clean_*` | returns the value normalised, may raise | `*_checks` |
  | `*_problem` | returns the refusal or `None`, never raises | `queries`, `*_checks` |
  | `may_*`, `check_*_permission` | decides who may act | `permissions.py` |
  | `validate_*`, `validate()` | DRF field and object hooks, `Model.clean` | `serializers`, `models` |

  `marketplace/tests/test_check_placement.py` refuses a module-level rule in
  `views.py`, `utils.py` or `services`, and a module-level `validate_*` in
  `serializers.py` or `permissions.py`.
- **Component limits**: the rules an offering sets on its components
  (precision, bounds, derived limits, increase-only components) are
  `catalog.limits`; checking a resource's limits against its allocation,
  quotas and its project's and organization's totals is `resources.limits`.
- **Orders** are made only through `orders.services`, whatever the caller:
  `place_order` for a live order (with `draft_order` for a preview of one on
  an existing resource), `update_pending_order` for an edit while it waits for
  approval, `record_executed_order` for an order that records a change made
  elsewhere (an import, a mirror, a migration, a dry run), and `order_preview`
  for the unsaved order a permission check reads. A caller that settled a
  check elsewhere names it in `skip` (`OrderCheckSkip`); the unique-option
  lock and pricing always run. Building an `Order` anywhere else fails the
  metrics check (M1).
- **Helpers, tasks and handlers** go into the owning domain's `utils.py`,
  `tasks.py` and `handlers.py`.
- **Code that registers on import** (`structure_filters` backends) sits at the
  bottom of the defining module, and `MarketplaceConfig.ready()` imports that
  module so every process has it.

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
