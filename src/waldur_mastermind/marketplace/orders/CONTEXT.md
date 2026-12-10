# Provisioning

Provisioning owns the lifecycle of orders and the resources they create, update, restore, move, or terminate. It splits across two tightly collaborating packages — `orders` (order placement, review/control commands, processor dispatch, unified settlement) and `resources` (provisioned instances, plan periods, limits, end dates, option secrets, consumer/provider views).

## Owns

- Packages: `orders`, `resources`
- Order models in `orders.models`: `Order`, `ProjectOrderAutoApproval`, `CustomerOrderAutoApproval`
- Resource models in `resources.models`: `Resource`, `ResourcePlanPeriod`, `ResourceAccessEndpoint`, `ResourceLimitChangeRequest`, `ResourceEndDateChangeRequest`, `ResourceOptionSecret`

## Ubiquitous language

- **Order** (`orders.models.Order`): a state-machine request (`pending-consumer` -> `pending-provider` -> `pending-project` / `pending-start-date` -> `executing` -> `done` / `erred` / `canceled` / `rejected`) of `OrderTypes` (`Create`, `Update`, `Terminate`, `Restore`) targeting a `Resource`.
- **Resource** (`resources.models.Resource`): the marketplace representation of a provisioned offering instance in a `Project` (`Creating`, `OK`, `Updating`, `Terminating`, `Terminated`, `Erred`), optionally linked via `Resource.scope` (`GenericForeignKey`) to a provider plugin's backend model (for example an OpenStack `Tenant` or `Instance`).
- **Limit** (`Resource.limits`, `Order.limits`): a component-type -> numeric allocation map requested on an order and active on a resource, validated against `catalog.limits` and aggregate quotas in `resources.limits.validate_limits`.
- **Plan period** (`resources.models.ResourcePlanPeriod`): a `[start, end)` interval recording which `Plan` a `Resource` was billed under; opened on creation or plan switch and closed on switch or termination (`resources.handlers`).
- **Term / End date** (`Resource.end_date`, `Order.prepaid_duration`): the termination or prepaid commitment horizon of a resource; changes can be requested through `ResourceEndDateChangeRequest` or renewal/update orders (`orders.resource_changes`).
- **Option secret** (`resources.models.ResourceOptionSecret`): an encrypted secret resource option value stored separately from `Resource.options` and audited on set/reveal (`resources.option_secrets`).

## Public interface

- **Read models**: `orders.models.Order`, `resources.models.Resource`, `resources.models.ResourcePlanPeriod`, `resources.models.ResourceLimitChangeRequest`, `resources.models.ResourceEndDateChangeRequest`.
- **Order commands, processing & settlement**:
  - `orders.services`: sole owner of `Order` construction and state transitions, a package of one module per section (`placement`, `review`, `execution`) whose names it re-exports (`place_order`, `draft_order`, `preview_new_order`, `update_pending_order`, `record_executed_order`, `order_preview`, `advance_new_order`, `approve_by_consumer`, `confirm_pending_terminate_order`, `try_apply_auto_approval`, `approve_by_project`, `approve_by_provider`, `reject_by_consumer`, `reject_by_provider`, `cancel_order`, `retry_order`, `set_order_provider_info`, `set_order_consumer_info`, `start_order_execution`, `complete_order`, `fail_order`, `cancel_executing_order`, `sync_order_state`, `sync_resource_state`). `place_order`, `draft_order` and `preview_new_order` run one sequence of stages (`OrderStage`); a preview reports the stage that refuses the order in an `OrderDraft`, refused by one of `ORDER_REFUSALS`, where the others raise it. A preview is explicit: `orders.previews.Preview` is passed to the checks, which leave out what would call the backend (`BaseOrderProcessor.skip_in_preview`, naming it in `Preview.skipped_checks`) and record nothing, such as the user's consent to the terms of service.
  - `orders.processors`: base processor hierarchy (`BaseOrderProcessor`, `CreateResourceProcessor`, `UpdateScopedResourceProcessor`, `DeleteScopedResourceProcessor`, `BasicCreateResourceProcessor`, `BasicUpdateResourceProcessor`, `BasicDeleteResourceProcessor`) subclassed by provider plugins.
  - `orders.order_approval` & `orders.order_rules`: `effective_rule`, `eligible_rule`, `evaluate_auto_approval`, `decide`, `simulate`.
  - `orders.resource_changes`: `create_limit_update_order`, `validate_granted_order`.
  - `orders.utils` & `orders.tasks`: `process_order`, `process_order_on_commit`, `validate_order`.
  - `orders.queries`: whether an order prepared ahead of time could still be placed, for callers that place it later (proposal allocation): `order_problem` for a new resource, `change_problem` for an update order, `validate_orderable_limits`, `ORDERABLE_OFFERING_STATES`.
- **Resource lifecycle, limits & queries**:
  - `resources.services`: resource commands. Orders a resource's termination, limit update, plan switch, renewal or restore (`request_termination`, `request_limit_update`, `request_plan_switch`, `request_renewal`, `request_restore`, sharing `place_resource_order` and `draft_resource_order`), re-checking its state under a `Resource` lock; changes its options (`update_resource_options`, or `write_resource_options` for the provider's direct write) and moves limits between resources (`reallocate_limits`, locking them all by primary key). Writes a resource directly under its lock: `move_resource`, `set_end_date`, `adjust_prepaid_dates`, `set_slug`, `set_paused`, `set_downscaled`, `set_restrict_member_access`, plus policy-attributed flags (`apply_policy_flags`, `hand_over_pause_to_grace_period`). Mirrors what a backend reports, as reported, in one locked save (`sync_resource_from_backend`, with optional partial dict `merge`), and creates or deletes resources outside orders (`create_resource`, `delete_resource`). Records what the provider reports: `mark_resource_ok`, `mark_resource_erred`, `submit_report`, `set_endpoints`, `unlink_resource`. Decides change requests (`approve_limit_change_request`, `reject_limit_change_request`, `cancel_limit_change_request`, `approve_end_date_change_request`, `reject_end_date_change_request`, `cancel_end_date_change_request`), each locking `Resource` before the request.
  - `resources.limits`: `validate_limits`, `get_allocated_limit_total`, `validate_maximum_available_limit`.
  - `resources.resource_checks`: the rules a resource keeps, which `resources.services` calls inside its lock and a serializer or a view's validators may call early: state `check_operations_allowed`, `check_terminate_state`, `check_pending_termination`; end dates `clean_end_date` (also used by `orders.services` and `proposal`), `clean_end_date_for_resource`, `check_resource_is_prepaid`, `check_end_date_change_for_prepaid`; backend ids `check_backend_id` (`check_backend_id_format`, `check_backend_id_unique`); limits and options `check_requested_limit_increase_only`, `check_unique_option_changes`, `check_reallocation`.
  - `resources.importers.import_backend_resource`, `resources.option_secrets`, `resources.option_references`, `resources.provider_consumer_queries`.
  - `resources.utils`: `move_resource`, `import_resource_metadata`, `is_held_by_project_grace`.
  - `resources.releases`: `change_release` (checks a move to another release under the resource's lock and orders it as an option change), `change_refusal`, `current_release`, `unfinished_change`, `unfinished_option_changes`.
- **Downstream ports declared**: `resources.resource_api_keys.ResourceApiKeys` (answered by `api_keys.resource_api_keys`).
- **Upstream ports & guards implemented**:
  - `resources.offering_resources.ResourcesOfferingResources` (answers `catalog.offering_resources`) and `resources.offering_resources.rename_component_type` (`dependents.register_component_renamer`).
  - `resources.role_scope.ResourceRoleScope` (answers `catalog.role_scopes`).
  - `resources.offering_dependents.provider` (`dependents.register_provider`).
- **Lifecycle events**: `resources.events.ResourceActivated`, `resources.events.ResourceTerminated`, `resources.events.ResourcePlanChanged` and `resources.events.ResourceLimitsChanged` (together `resources.events.ResourceLifecycleEvent`), published by `Resource.save` inside its transaction (`resources.lifecycle.publish_after_save`, none under `skip_side_effects()`); `invoices` bills from them and `resources.handlers.maintain_resource_plan_periods` keeps plan periods by them, both subscribed in the transaction.
- **Order events**: `orders.events.ResourceProvisioned` (a create or restore order succeeded), `orders.events.ResourceLimitsApplied` (a limit update or renewal order applied its limits) and `orders.events.OrderInfoSet` (one side left the other information), published by `orders.services` inside the command's transaction; their subscribers (`accounts`, `policy`, `site_agent`) run on commit.
- **Resource events**: `resources.events.ResourceMoved` (published by `resources.utils.move_resource`) and `resources.events.ResourceGracePeriodChanged` (a grace period window opened, ended or was cancelled); their subscribers (`posix`, `marketplace_site_agent`) run on commit.
- **Emitted signals**: `signals.resource_creation_validation`, `signals.integration_polled`.
- **Composed viewsets & mixins**: `orders.views.ProviderOfferingOrdersMixin`, `resources.views.ProviderOfferingResourcesMixin`, `resources.views.ProviderResourceViewSet` (composed in `provider_resources`).

## Subscribed events

- `catalog.events.OfferingResourceOptionsChanged`, in the transaction, -> `resources.handlers.fill_missing_resource_options`: populates newly added default/paired resource options on existing resources.
- `Offering` `post_save` -> `resources.handlers.follow_grace_windows_when_offering_grace_changes`, `resources.handlers.update_resource_scope_availability_on_offering_state_change`, and service-setting archival handlers in `resources.handlers`.
- `waldur_core.structure.models.Project` `post_save` -> `orders.handlers.process_invitations_and_orders_when_project_start_date_is_unset` and `resources.handlers.release_grace_pauses_when_project_end_date_changes`.
- `waldur_core.permissions.utils.register_role_change_guard` -> `resources.handlers.guard_terminated_resource_role_change`: blocks granting or modifying roles on terminated resources.

## Core invariants

- **Single active order per resource**: a resource in an updating/terminating transition refuses conflicting state-changing orders; `orders.handlers.update_resource_state_on_order_creation` and `orders.services` keep `Order.state` and `Resource.state` synchronized under fixed `Resource`-then-`Order` row locks.
- **Unique resource options lock the offering**: `orders.unique_options.lock_offering_for_unique_options` and `resources.utils.lock_and_validate_unique_options_of_resource` serialize concurrent writes with `select_for_update` so duplicate option values cannot race.
- **Plan periods are contiguous and non-overlapping per active plan**: `resources.handlers.maintain_resource_plan_periods` opens, switches and closes `ResourcePlanPeriod` history from the same lifecycle events `invoices` bills from, so billing and plan periods cannot drift apart.
- **A save decides once what happened to a resource**: `resources.lifecycle.classify` is the only definition of activation and termination; nothing re-derives them from `Resource.tracker`.
- **Catalog dependents cannot be broken under live resources**: `resources.offering_dependents.provider` blocks deleting offerings with retained live resources, removing used components, switching billing modes after creation, or changing a plan's unit while resources use it.
- **An order moves a resource only onto a plan its organization may use**: a create order's plan and a plan switch's new plan are refused when archived (`orders.queries.archived_plan_problem`) or closed to the organization's groups (`orders.permissions.validate_plan_access`, by the catalogue's `PlanQuerySet.filter_for_customer`; staff may override), and `orders.queries.orderable_plans` lists the plans that pass; a resource keeps the plan it already has. Who may order in a project is `orders.permissions.may_order_in_project`.
- **Limit updates respect catalog bounds, increase-only policies, and project/customer quotas**: enforced by `resources.limits.validate_limits`, `orders.permissions.may_lower_increase_only_limits`, and `signals.resource_creation_validation` (which lets `policy` reject over-budget creations).
- **Prepaid resources require end dates and renewal orders**: `resources.resource_checks.check_resource_is_prepaid` and `resources.resource_checks.check_end_date_change_for_prepaid` forbid direct end-date edits that bypass prepaid billing.
