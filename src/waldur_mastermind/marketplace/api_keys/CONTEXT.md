# API keys

API keys owns resource-scoped credentials (`api_keys`) — their creation, rotation, revocation, allowed AI/backend models, daily usage, cost estimates, and per-key spending limits — together with the S3 object browser (`s3_browser`) that signs against an S3 gateway using those keys.

## Owns

- Packages: `api_keys`, `s3_browser`
- Models in `api_keys.models`: `ResourceApiKey`, `ResourceApiKeyDailyUsage`
- `s3_browser` owns **no database tables**; it is a stateless SigV4 gateway client (`s3_browser.client.client.S3Client`, `s3_browser.client.signer`) and HTTP adapter (`s3_browser.views.S3BrowserViewSet`) operating over `Resource` and `ResourceApiKey` credentials.

## Ubiquitous language

- **Resource API key** (`api_keys.models.ResourceApiKey`): a credential (`Creating` -> `Active` -> `Paused` / `Rotating` -> `Revoking` -> `Revoked` / `Erred`) bound to a `Resource` and assigned `User`, either agent-managed via `api_keys.agent` or portal-only (`api_keys.service.is_portal_only`).
- **Key models** (`api_keys.key_models`): the subset of AI/inference model identifiers an API key is permitted to call (`effective_models`), narrowed from `Resource` and `Offering` allowed model lists.
- **Key daily usage & spending limit** (`api_keys.models.ResourceApiKeyDailyUsage`, `api_keys.key_spending_limits`): per-day, per-component usage reported against a key (`record_days`) and checked against per-key periodic spending caps (`validate_key_limits`).
- **Key cost estimate** (`api_keys.cost`): estimated spend computed by multiplying `ResourceApiKeyDailyUsage` quantities by the resource plan's `UnitPrice` (`api_keys.cost.unit_prices`, `api_keys.cost.estimate`, `api_keys.cost.current_estimated_cost`) — advisory visibility only, separate from customer invoicing.
- **S3 gateway & flavor** (`s3_browser.Gateway`, `s3_browser.Flavor`): the S3-compatible endpoint and capability profile (Ceph RGW, MinIO, AWS S3, generic) resolved for an offering/resource so `s3_browser.views.S3BrowserViewSet` can list buckets, inspect quotas/ACLs/lifecycle rules, and generate presigned URLs (`s3_browser.client.signer.presign_v4`).

## Public interface

- **Read models**: `api_keys.models.ResourceApiKey`, `api_keys.models.ResourceApiKeyDailyUsage`.
- **Command & domain modules**:
  - `api_keys.service`: `request_key`, `issue_command`, `retry`, `require_resource_live`, `require_free_assignee`, `is_portal_only`
  - `api_keys.credentials`: `is_usable`, `secret_of` (used by `s3_browser` to obtain signing material)
  - `api_keys.key_models`: `effective_models`, `resource_models`, `narrow`, `disallowed_models`
  - `api_keys.key_spending_limits`: `validate_key_limits`, `record_days`, `month_from_days`, `rename_component_type`
  - `api_keys.cost` & `api_keys.insights`: `unit_prices`, `estimate`, `current_estimated_cost`, `build`
  - `s3_browser`: `is_enabled`, `gateway_for`, `client_for`, `capabilities_of`, `quotas_of`
- **Downstream port declared**: `api_keys.agent_commands.AgentCommands` (answered by `site_agent.api_key_commands.SiteAgentApiKeyCommands`).
- **Upstream ports & hooks implemented**:
  - `api_keys.serializers.RESOURCE_API_KEYS` (contributes `has_api_keys` and `api_key_counts` to `resources.serializers.ResourceSerializer` via `waldur_core.core.contributions`)
  - `api_keys.key_spending_limits.rename_component_type` (`dependents.register_component_renamer`)
  - `api_keys.managers.pat_filter_resource_api_keys` (registered with `waldur_core.permissions.pat_filtering.register_pat_filter`)
- **Viewsets**: `api_keys.views.ResourceApiKeyViewSet`, `s3_browser.views.S3BrowserViewSet`.

## Subscribed events

- `Offering` `post_save` -> `api_keys.handlers.update_api_keys_when_offering_models_change`: schedules `api_keys.tasks.send_offering_api_key_models` when an offering's offered AI models change.
- `Resource` `post_save` -> `api_keys.handlers.update_api_keys_on_resource_models_change`: narrows or re-syncs keys via `api_keys.tasks.send_outdated_api_key_models` when resource-allowed models change.
- `waldur_core.core.models.User` `pre_delete` -> `api_keys.handlers.revoke_api_keys_of_deleted_user`: revokes active keys assigned to a deleted user.

## Core invariants

- **Keys require a live, unrestricted resource**: `api_keys.service.require_resource_live` refuses creating or resuming keys on resources that are not `OK` or are paused/downscaled.
- **Assignee uniqueness and access**: `api_keys.service.require_free_assignee` prevents duplicate active keys where the offering limits keys per assignee, and `api_keys.permissions.can_reveal_api_key` restricts secret disclosure (audited via `api_keys.log.log_resource_api_key_revealed`).
- **Key model lists only narrow upstream allowances**: a key's `effective_models` (`api_keys.key_models.effective_models`) is always a subset of its resource's and offering's currently offered models.
- **Key spending caps cannot exceed resource spending caps**: `api_keys.key_spending_limits.validate_key_limits` bounds per-key caps by `api_keys.key_spending_limits.resource_cap`; periodic tasks (`api_keys.tasks.resume_api_keys_under_limit`, `api_keys.tasks.resume_api_keys_after_limit_reset`) pause and resume keys automatically.
- **S3 browser never stores credentials and enforces key usability**: `s3_browser.views.can_browse_s3_with_api_key` and `api_keys.credentials.is_usable` require an active, unpaused key with non-empty secret material before signing any S3 request.
