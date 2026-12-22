# Site agent

Site agent is the marketplace-side adapter for `waldur-site-agent` instances running at provider sites. It tracks integration liveness (`IntegrationStatus`), stages discovered backend resources and sync requests (`BackendResource`, `BackendResourceRequest`), validates and exports offering agent configuration against the vendored plugin catalogue, and publishes pub/sub messages for orders, resources, accounts, and API keys.

## Owns

- Package: `site_agent`
- Models in `site_agent.models`: `IntegrationStatus`, `BackendResource`, `BackendResourceRequest`
- Vendored plugin schema data in `plugin_catalogue` (loaded via `site_agent.agent_configuration.load_catalogue`)

## Ubiquitous language

- **Integration status** (`site_agent.models.IntegrationStatus`): heartbeat and last-request tracker (`Active` / `Disconnected`, `agent_type` for order processing, usage reporting, user sync, or GLAuth sync, `service_name`) per `Offering`.
- **Agent configuration** (`site_agent.agent_configuration`): structured plugin/event/component settings stored on `Offering` (`plugin_options` / `secret_options`), validated against `site_agent.agent_configuration.AgentConfigurationSerializer` and checked for cross-field drift by `site_agent.consistency.check_offering`.
- **Backend resource & request** (`site_agent.models.BackendResource`, `site_agent.models.BackendResourceRequest`): an external cluster/site resource reported by an agent before or during import into `resources.models.Resource` (`resources.importers.import_backend_resource`), and a queued discovery sync request (`Started` -> `Processing` -> `Done` / `Erred`).

## Public interface

- **Read models**: `site_agent.models.IntegrationStatus`, `site_agent.models.BackendResource`, `site_agent.models.BackendResourceRequest`.
- **Configuration, consistency & messaging modules**:
  - `site_agent.agent_configuration`: `load_catalogue`, `get_plugins`, `get_plugin`, `core_component_schema`, `configuration_secret_paths`, `validate_component_types`, `AgentConfigurationSerializer`
  - `site_agent.consistency`: `check_document`, `check_offering`, `has_errors`
  - `site_agent.utils`: `is_site_agent_request`, `refresh_integration_agent_status`, `prepare_messages`, `publish_offering_resources_sync_request`, `publish_api_key_event`, `publish_backend_resource_request`
  - `site_agent.permissions.can_update_agent_configuration`
  - `site_agent.queries`: `qos_settings`, `resource_findings`, `resources_problems` (whether an agent applied a resource's pause or downscale, by the QoS it reports, and confirms the syncs asked of it; read-only)
- **Upstream ports & component hooks implemented** (wired in `apps.MarketplaceConfig.ready`):
  - `site_agent.policy.SiteAgentConfigurationPolicy` (answers `catalog.agent_configuration`)
  - `site_agent.api_key_commands.SiteAgentApiKeyCommands` (answers `api_keys.agent_commands`)
  - `site_agent.policy.follow_component_renamed` (`dependents.register_component_renamer`) and `site_agent.policy.follow_components_removed` (`dependents.register_component_remover`)
  - `site_agent.serializers.OFFERING_INTEGRATION_STATUS` (a contribution to `catalog.serializers.ProviderOfferingDetailsSerializer` only, not its subclasses)
  - `site_agent.serializers.RESOURCE_DELIVERY_PROBLEMS` (a contribution to `resources.serializers.ResourceSerializer` and its subclasses; staff and support only)
- **Viewsets & composed mixins**:
  - `site_agent.views`: `IntegrationStatusViewSet`, `BackendResourceViewSet`, `BackendResourceRequestViewSet`, `IntegrationPollMixin`
  - `site_agent.views.ProviderOfferingSiteAgentMixin` (composed in `provider_offerings`), `site_agent.views.ServiceProviderSiteAgentMixin` (composed in `service_providers`), `site_agent.views.OrderSiteAgentMixin` (composed in `marketplace_orders`), `site_agent.views.ConsumerResourceSiteAgentMixin` (composed in `consumer_resources`), `site_agent.views.ProviderResourceSiteAgentMixin` (composed in `provider_resources`)

## Subscribed events

- `orders.events.OrderInfoSet`, on commit -> `site_agent.handlers.publish_order_info`: pushes provider/consumer order info updates to the message queue.
- `Order`, `Resource`, and `ResourceEndDateChangeRequest` `post_save` -> `site_agent.handlers.send_order_state_change_to_message_queue`, `site_agent.handlers.send_resource_state_change_to_message_queue`, `site_agent.handlers.send_end_date_change_request_to_message_queue`.
- `OfferingUser`, `ServiceProviderAccount`, and `waldur_core.core.models.User` `post_save` / `post_delete` -> `site_agent.handlers.send_offering_user_created_message`, `site_agent.handlers.send_offering_user_updated_message`, `site_agent.handlers.send_offering_user_deleted_message`, `site_agent.handlers.send_provider_account_created_message`, `site_agent.handlers.send_provider_account_updated_message`, `site_agent.handlers.send_provider_account_deleted_message`, `site_agent.handlers.send_user_attribute_update_message`, `site_agent.handlers.send_user_account_status_message`.

## Core invariants

- **Upstream views stay ignorant of agent clients**: `orders`, `resources`, and `posix` know nothing of site agents; `site_agent.views.IntegrationPollMixin` (composed in the app shell) inspects request headers after successful responses to update `IntegrationStatus`.
- **Agent configuration applies only to site-agent offerings and trusted scopes**: enforced by `site_agent.serializers.refuse_agent_configuration_of_other_types`, `site_agent.serializers.validate_agent_configuration_scope`, and `site_agent.serializers.validate_agent_configuration_trust`.
- **Secrets in agent configuration are split from plain options**: `site_agent.agent_configuration.find_secret_settings` and `site_agent.agent_configuration.configuration_secret_paths` route credential keys into `Offering.secret_options` so they never leak through public `plugin_options`.
- **Component references in agent configuration stay synchronized**: `site_agent.policy.follow_component_renamed` and `site_agent.policy.follow_components_removed` rewrite or strip component keys inside the same transaction as `catalog` component edits.
