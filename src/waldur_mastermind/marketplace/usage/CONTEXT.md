# Metering

Metering records how much of each component a resource or offering user has consumed, tracks current provider-reported component quotas, enforces resource usage and spending limits, and aggregates monthly and category-level usage rollups.

## Owns

- Package: `usage`
- Usage & quota models in `usage.models`: `ComponentUsage`, `ComponentDailyUsage`, `ComponentUsagePollRecord`, `ComponentUserUsage`, `ComponentUserUsageLimit`, `ComponentQuota`, `ComponentUsageMonthly`, `CategoryComponentUsage`

## Ubiquitous language

- **Component usage** (`usage.models.ComponentUsage`): a resource's reported consumption (`usage` amount) of an `OfferingComponent` for a `billing_period` (first day of the month), optionally tied to a `ResourcePlanPeriod` (`plan_period`) or marked `recurring`.
- **Daily usage** (`usage.models.ComponentDailyUsage`, `usage.daily_usage`): per-day consumption figures (`date`, `usage`) recorded via `usage.daily_usage.record` and rolled up into the month's `ComponentUsage` via `usage.daily_usage.derive_month`.
- **Component quota** (`usage.models.ComponentQuota`): the latest live usage and limit snapshot (`usage`, `limit`) reported for `(resource, component)` regardless of billing month, mirrored onto `Resource.current_usages` (`usage.handlers.sync_current_usages_from_component_usage`).
- **User usage & limit** (`usage.models.ComponentUserUsage`, `usage.models.ComponentUserUsageLimit`): per-user (`OfferingUser` / `username`) breakdown of a `ComponentUsage` record, and per-user component ceiling on a `(resource, component)`.
- **Spending limit** (`usage.spending_limits`): a consumer-configured cap stored on `Resource.spending_limits` for a `catalog.spending_periods` window (`monthly`, `quarterly`, `annual`, `total`); breaching it triggers automated resource restriction (`usage.tasks.evaluate_usage_limit_restriction_task`).
- **Monthly & category rollups** (`usage.models.ComponentUsageMonthly`, `usage.models.CategoryComponentUsage`): pre-aggregated monthly totals across resources of an `OfferingComponent` (consumed vs allocated) and fixed/reported `CategoryComponent` totals on a scope (`Project` or `Customer`).

## Public interface

- **Read models**: `usage.models.ComponentUsage`, `usage.models.ComponentDailyUsage`, `usage.models.ComponentQuota`, `usage.models.ComponentUserUsage`, `usage.models.ComponentUserUsageLimit`, `usage.models.ComponentUsageMonthly`, `usage.models.CategoryComponentUsage`.
- **Metering & spending-limit services/helpers**:
  - `usage.services`: transactional metering commands (`get_reportable_components_map`, `check_usage_report_invariants`, `record_usage`, `record_user_usage`, `record_user_usages`, `sync_component_usage_total`, `set_resource_spending_limits`)
  - `usage.locks`: multi-table row-lock protocol enforcing `ComponentUsage` (PK order) -> `Resource` (`lock_usage_and_resource`)
  - `usage.daily_usage`: `has_daily_usage`, `record`, `derive_month`
  - `usage.spending_limits`: `capped_components`, `validate_resource_limits`, `period_usage`, `get_status`, `reached_limits`, `resumes_at`, `describe`
  - `usage.utils`: `import_current_usages`, `load_current_period_usages`, `get_current_period_usage`, `get_effective_component_limit`, `is_usage_over_limit_component_limit`
  - `usage.tasks`: `evaluate_usage_limit_restriction_task`, `re_evaluate_usage_limit_restrictions`, `lift_reset_spending_limit_restrictions`, `sync_component_usage_summaries`, `refresh_component_usage_summary`
- **Viewsets & composed mixins**:
  - `usage.views`: `ComponentUsageViewSet`, `ComponentUserUsageViewSet`, `ComponentUserUsageLimitViewSet`, `ComponentUsageMonthlyViewSet`, `CategoryComponentUsageViewSet`, `MarketplaceCustomerUsageViewSet`, `MarketplaceProjectUsageViewSet`, `MarketplaceAPIViewSet`
  - `usage.views.ProviderPlanUsageMixin` (composed onto `/api/marketplace-plans/` in `provider_plans`)

## Subscribed events

- `ComponentUsage` `post_save` -> `usage.handlers.sync_current_usages_from_component_usage` (writes the saved component's latest usage into `Resource.current_usages` under a row lock, leaving the other components' entries alone) and `usage.handlers.evaluate_usage_limit_on_usage_report` (schedules usage/spending limit restriction checks).
- `ComponentDailyUsage` `post_save` -> `usage.handlers.evaluate_usage_limit_on_daily_usage_report`.
- `catalog.events.OfferingPluginOptionsChanged`, in the transaction, -> `usage.handlers.evaluate_usage_limit_on_action_change`; `OfferingComponent` and `Resource` `post_save` -> `usage.handlers.evaluate_usage_limit_on_component_change`, `usage.handlers.evaluate_usage_limit_on_resource_limit_change`: re-evaluates resource restrictions whenever limit policies or caps change.
- `Offering` `post_save` / `post_delete` -> `usage.handlers.update_category_quota_when_offering_is_created`, `usage.handlers.update_category_quota_when_offering_is_deleted`: maintains category offering quotas.

## Core invariants

- **Closed invoices lock historical usage reports**: providers may not submit or overwrite usage for a past billing period whose customer invoice is already finalized/immutable (`usage.serializers.has_mutable_invoice_for_period`, `usage.serializers.provider_may_report_past_period` via `hooks.InvoicesBillingProvider`).
- **Daily usage is the source of truth when present**: once `ComponentDailyUsage` rows exist for a `(resource, component, month)`, `usage.daily_usage.derive_month` computes the monthly `ComponentUsage.usage` sum from the daily rows so daily and monthly totals cannot diverge.
- **Unique usage row per billing period and plan period**: `ComponentUsage` enforces uniqueness across `(resource, component, plan_period, billing_period)` (and `(resource, component, billing_period)` when `plan_period` is null) (`usage.models.ComponentUsage`).
- **Spending limits apply only to usage-capped components**: `usage.spending_limits.validate_resource_limits` rejects caps on components not declared with `catalog.spending_periods` or out of the offering's configured bounds.
- **Reset windows automatically lift spending-limit restrictions**: `usage.tasks.lift_reset_spending_limit_restrictions` lifts restrictions imposed solely by periodic spending limits once `catalog.spending_periods.resets_at` has passed and new period usage is below the cap.
