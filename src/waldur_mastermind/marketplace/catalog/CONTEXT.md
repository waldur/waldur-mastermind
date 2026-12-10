# Catalog

Catalog is the root context of the marketplace. It owns what a service provider publishes for ordering — offerings, plans, components, categories, terms of service, access subnets, and the rules an offering declares for orders and resources created from it. It imports no other marketplace context.

## Owns

- Package: `catalog`
- Core catalog models in `catalog.models`: `ServiceProvider`, `CategoryGroup`, `Category`, `CategoryColumn`, `CategoryComponent`, `CategoryHelpArticle`, `OfferingGroup`, `Section`, `Attribute`, `AttributeOption`, `Tag`
- Offering and pricing data models in `catalog.models`: `Offering`, `OfferingProfile`, `OfferingComponent`, `Plan`, `PlanComponent`, `Screenshot`, `OfferingFile`, `OfferingAccessEndpoint`, `OfferingRelease`
- Governance and network scope models in `catalog.models`: `OfferingTermsOfService`, `UserOfferingConsent`, `OfferingUserAttributeConfig`, `AccessSubnetOfferingScope`, `OfferingAccessSubnet`

## Ubiquitous language

- **Offering** (`catalog.models.Offering`): a publishable service definition (`type`, `state`, `options`, `resource_options`, `plugin_options`, `secret_options`) owned by a customer organization acting as a `catalog.models.ServiceProvider`.
- **Component** (`catalog.models.OfferingComponent`): a billable or quota-bearing dimension of an offering (`billing_type` in `enums.BillingTypes`, `limit_period` in `enums.LimitPeriods`, `min_value`, `max_value`, `is_boolean`, `factor`). Distinct from `catalog.models.CategoryComponent` (category-wide rollup template) and `catalog.models.PlanComponent` (per-plan price and fixed amount for an offering component).
- **Limit** (`catalog.limits`): offering-level constraints on component values — min/max bounds, decimal precision, derived formulas (`catalog.options.derived_limits`), display caps (`catalog.options.display_limits`), and increase-only policies (`catalog.limits.increase_only_components`).
- **Spending period** (`catalog.spending_periods`): calendar window (`monthly`, `quarterly`, `annual`, `total`) configured on a usage-based component within which a resource or API key may cap usage.
- **Scope**: `Offering.scope` is the optional backend `ServiceSettings` (or provider object) backing the offering; `AccessSubnetOfferingScope` binds organization CIDR allowlists to an offering.
- **Release** (`catalog.models.OfferingRelease`): an optional SemVer-versioned release of what an offering delivers, with a markdown changelog. Off unless the offering's `plugin_options` enable releases; `catalog.releases.ReleaseSettings` reads those rules. A release travels as `release_version` (`catalog.releases.RELEASE_ATTRIBUTE`), a name only the offering's release option takes (`catalog.releases.release_option`, an order option of the `release` type, whose label and required flag name a release and make one required): in a create order's attributes, then in the resource's options, which hold the release it runs. A release change is an option change holding only that option (`catalog.releases.release_change_attributes`), placed only through `switch_release`; `update_options` cannot change it (`catalog.releases.check_options_keep_release`). Versions are strings, not rows, so a merge keeps the meaning. Releases are turned on only where the integration carries a change out (`catalog.serializers.validate_release_options`).
- **Terms of Service consent** (`catalog.models.UserOfferingConsent`): a user's recorded acceptance (or revocation) of an `OfferingTermsOfService` version.

## Public interface

- **Read models**: `catalog.models.Offering`, `catalog.models.Plan`, `catalog.models.OfferingComponent`, `catalog.models.PlanComponent`, `catalog.models.ServiceProvider`, `catalog.models.Category`, `catalog.models.UserOfferingConsent`.
- **Domain rules & helpers**:
  - `catalog.limits`: `validate_min_max_limit`, `validate_limit_precision`, `apply_derived_limits`, `validate_limit_increase_only`, `get_components_map`
  - `catalog.spending_periods`: `period_bounds`, `resets_at`, `validate_order`, `validate_component_periods`
  - `catalog.releases`: `parse`, `ReleaseSettings`, `release_option`, `check_new_order_release`, `with_new_order_release`, `with_ordered_release`, `check_options_keep_release`, `release_of`, `is_release_change`, `release_change_attributes`, `find`, `find_same_precedence`, `refusal`, `targets`, `releases_between`, `delete_release`, `integration_refusal` (asks the plugin's `PluginSpec.release_refusal`; a site-agent offering takes releases only while every order-processing agent reports the `release_changes` capability)
  - `catalog.options.derived_limits`, `catalog.options.display_limits`, `catalog.options.k8s_egress`, `catalog.options.k8s_sites`, `catalog.options.network_options`, `catalog.options.option_order`, `catalog.options.resource_references`
  - `catalog.services` (a package by section: `catalog.services.offerings`, `catalog.services.configuration`, `catalog.services.components`, `catalog.services.plans`, `catalog.services.categories`, `catalog.services.importing`; callers import the commands from the package): offering commands, each locking the `Offering` and running its `dependents` guards itself: `create_offering` (with its components, their limits and its plans; `create_plan` and `validate_plan_billing_mode` add a plan), `change_offering_state` (one of `OFFERING_STATE_ACTIONS`; `WITHDRAWING_ACTIONS` pass `OFFERING_WITHDRAWN`; also used by remote sync, offering merge, the `archive_offering` command and the admin), `delete_offering`, `move_offering`, `update_offering_overview`, `update_offering_integration` (taking an `OfferingActor`, whose request authorizes an agent configuration change), `update_offering_options`, `update_offering_resource_options` (dropping a paired option passes `OPTION_UNPAIRED`), and one command per remaining setting: `update_offering_location`, `update_offering_category`, `change_offering_type` (basic and site-agent only, `catalog.utils.validate_offering_type_swap`), `set_offering_compliance_checklist`, `update_offering_backend_id_rules`, `set_offering_backend_metadata`, `update_offering_attributes`, `set_offering_image`, `remove_offering_image`, `set_offering_organization_groups`, `set_offering_tags`, `save_offering_user_attribute_config`; component and plan commands `create_offering_component`, `update_offering_component`, `remove_offering_component`, `switch_offering_billing_mode`, `update_plan`, `archive_plan`, `delete_plan`, `update_plan_prices`, `update_plan_quotas`, `update_plan_discounts`, `set_plan_organization_groups` and `apply_article_codes`; category form commands `create_section`, `create_attribute` and `update_attribute` (`catalog.services.categories.make_unique_key` generates a missing key); the serializers they write for only validate (`catalog.serializers.ValidateOnlySerializerMixin`); the offering import `catalog.services.importing.import_offering_document` (an export or a filled-in template, in one transaction, always as a draft); its reverse, the export `catalog.exporting.export_offering_document` (a read: the document the export parameters ask for, also the base of an offering template; `catalog.exporting.exported_parts` names what it holds); and helpers for apps that write offerings themselves: `normalize_offering_options`, `without_unpublished_release`
  - `catalog.offering_lint`: `lint`, `from_offering`, `summary` (findings on the data that breaks cost estimates, for the offering `lint` action)
  - `catalog.utils`: `offering_owns_pricing`, `get_plans_available_for_user`, `validate_attributes`, `validate_backend_id_rules`
  - `catalog.permissions`: `is_offering_provider`, `has_offering_admin_permission`, `can_see_secret_options`, `can_update_offering_options`, `offering_is_restricted`
- **Upstream ports** (answered by downstream contexts in `apps.MarketplaceConfig.ready`):
  - `catalog.agent_configuration.AgentConfigurationPolicy` (answered by `site_agent.policy`)
  - `catalog.provider_accounts.ProviderAccountsPolicy` (answered by `accounts.policy`)
  - `catalog.offering_resources.OfferingResources` (answered by `resources.offering_resources`)
  - `catalog.role_scopes.RoleScope` (answered by `resources.role_scope` and `resource_projects.role_scope`)
  - `catalog.detail_loaders.register` / `catalog.detail_loaders.apply` (prefetch hooks for composed detail serializers)
- **Events**: `catalog.events.OfferingMoved` and `catalog.events.OfferingResourceOptionsChanged`, published by `catalog.services` inside the command's transaction.
- **Guards**: pre-mutation checks via `dependents.guard`, `dependents.component_renamed`, `dependents.components_removed`.
- **Base viewsets for route composition**: `catalog.views.BaseProviderOfferingViewSet`, `catalog.views.BaseServiceProviderViewSet`, `catalog.views.BaseProviderPlanViewSet`.

## Subscribed events

- `waldur_core.structure.signals.project_moved` -> `catalog.handlers.update_customer_of_offering_if_project_has_been_moved`: keeps project-scoped offerings aligned with their project's customer.
- `waldur_core.quotas.signals.recalculate_quotas` -> `catalog.handlers.update_category_offerings_count`: recomputes active public offering counts per category.
- Own model lifecycle signals in `catalog.handlers`: encrypts `Offering.secret_options` on raw save (`catalog.handlers.encrypt_secret_options_on_raw_save`), reconciles `OfferingProfile` role bindings (`catalog.handlers.reconcile_offering_profile_on_roles_changed`, `catalog.handlers.reconcile_offering_profile_on_offering_changed`), revokes scoped roles and deletes owned `ServiceSettings` on offering deletion, and logs ToS consent and subnet changes.

## Core invariants

- **Catalog never imports downstream contexts**: cross-context queries and refusals go exclusively through the four ports above and `dependents.guard`.
- **Dependent protection on destructive edits**: withdrawing or deleting an offering, archiving or deleting a plan, changing plan units, switching billing modes, or removing/changing components must pass `dependents.guard`: inside `catalog.services`, so programmatic callers are refused as the API refuses them.
- **Component renames and removals propagate atomically**: renaming `OfferingComponent.type` calls `dependents.component_renamed`; deleting components calls `dependents.components_removed` in the same transaction (`catalog.services.components.update_offering_component`, `catalog.services.components.remove_offering_component`).
- **Secret options are encrypted at rest and hidden without permission**: `catalog.handlers.encrypt_secret_options_on_raw_save` encrypts raw saves, and `catalog.permissions.can_see_secret_options` gates secret read access.
- **Staff-only plugin options cannot be altered by providers**: `catalog.serializers.validate_staff_only_plugin_options` rejects non-staff edits to privileged lifecycle, auto-approval, and grace-period keys.
- **Derived and increase-only component limits stay consistent**: `catalog.options.derived_limits.validate_derived_components` prevents cyclic or invalid formulas, and `catalog.limits.validate_limit_increase_only` blocks unauthorized limit decreases.
- **Pricing ownership**: child offerings whose parent owns pricing cannot mutate plan prices independently (`catalog.utils.offering_owns_pricing`, `catalog.views.validate_plan_pricing_is_owned`).
