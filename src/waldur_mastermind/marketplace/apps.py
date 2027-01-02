from django.apps import AppConfig
from django.db.models import signals

from .enums import BASIC_OFFERING


class MarketplaceConfig(AppConfig):
    name = "waldur_mastermind.marketplace"
    verbose_name = "Marketplace"

    def ready(self):
        from waldur_core.core import contributions, filter_contributions
        from waldur_core.core import events as domain_events
        from waldur_core.core import models as core_models
        from waldur_core.logging import availability as event_availability
        from waldur_core.permissions import signals as permission_signals
        from waldur_core.quotas import signals as quota_signals
        from waldur_core.structure import events as structure_events
        from waldur_core.structure import filters as structure_filters
        from waldur_core.structure import models as structure_models
        from waldur_core.structure import serializers as structure_serializers
        from waldur_core.structure.serializers import BaseResourceSerializer
        from waldur_mastermind.marketplace import (
            checks,  # noqa: F401
            option_registry,
        )
        from waldur_mastermind.marketplace.accounts import handlers as accounts_handlers
        from waldur_mastermind.marketplace.accounts import (
            policy as accounts_policy,
        )
        from waldur_mastermind.marketplace.accounts import (
            serializers as accounts_serializers,
        )
        from waldur_mastermind.marketplace.api_keys import (
            agent_commands as api_keys_agent_commands,
        )
        from waldur_mastermind.marketplace.api_keys import handlers as api_keys_handlers
        from waldur_mastermind.marketplace.api_keys import (
            key_spending_limits as api_key_spending_limits,
        )
        from waldur_mastermind.marketplace.api_keys import (
            serializers as api_keys_serializers,
        )
        from waldur_mastermind.marketplace.catalog import (
            agent_configuration as catalog_agent_configuration,
        )
        from waldur_mastermind.marketplace.catalog import events as catalog_events
        from waldur_mastermind.marketplace.catalog import handlers as catalog_handlers
        from waldur_mastermind.marketplace.catalog import lifecycle as catalog_lifecycle
        from waldur_mastermind.marketplace.catalog import (
            offering_resources as catalog_offering_resources,
        )
        from waldur_mastermind.marketplace.catalog import (
            provider_accounts as catalog_provider_accounts,
        )
        from waldur_mastermind.marketplace.catalog import (
            role_scopes as catalog_role_scopes,
        )
        from waldur_mastermind.marketplace.maintenance import (
            handlers as maintenance_handlers,
        )
        from waldur_mastermind.marketplace.maintenance import (
            offering_dependents as maintenance_offering_dependents,
        )
        from waldur_mastermind.marketplace.orders import events as orders_events
        from waldur_mastermind.marketplace.orders import handlers as orders_handlers
        from waldur_mastermind.marketplace.posix import handlers as posix_handlers
        from waldur_mastermind.marketplace.posix import (
            serializers as posix_serializers,
        )
        from waldur_mastermind.marketplace.resource_projects import (
            role_scope as resource_projects_role_scope,
        )
        from waldur_mastermind.marketplace.resource_projects import (
            serializers as resource_projects_serializers,
        )
        from waldur_mastermind.marketplace.resource_projects import (
            services as resource_projects_services,
        )
        from waldur_mastermind.marketplace.resources import (
            catalog_contributions as resources_catalog_contributions,
        )
        from waldur_mastermind.marketplace.resources import (
            events as resource_events,
        )
        from waldur_mastermind.marketplace.resources import (
            filters as resources_filters,
        )
        from waldur_mastermind.marketplace.resources import (
            handlers as resources_handlers,
        )
        from waldur_mastermind.marketplace.resources import (
            lifecycle as resources_lifecycle,
        )
        from waldur_mastermind.marketplace.resources import (
            offering_dependents as resources_offering_dependents,
        )
        from waldur_mastermind.marketplace.resources import (
            offering_resources as resources_offering_resources,
        )
        from waldur_mastermind.marketplace.resources import (
            role_scope as resources_role_scope,
        )
        from waldur_mastermind.marketplace.resources import utils as resources_utils
        from waldur_mastermind.marketplace.retired_plugins import (
            check_retired_cloud_plugins,
        )
        from waldur_mastermind.marketplace.s3_browser import (
            serializers as s3_browser_serializers,
        )
        from waldur_mastermind.marketplace.site_agent import (
            api_key_commands as site_agent_api_key_commands,
        )
        from waldur_mastermind.marketplace.site_agent import (
            handlers as site_agent_handlers,
        )
        from waldur_mastermind.marketplace.site_agent import (
            policy as site_agent_policy,
        )
        from waldur_mastermind.marketplace.site_agent import (
            serializers as site_agent_serializers,
        )
        from waldur_mastermind.marketplace.slurm_qos import (
            serializers as slurm_qos_serializers,
        )
        from waldur_mastermind.marketplace.software_catalog import (
            serializers as software_catalog_serializers,
        )
        from waldur_mastermind.marketplace.usage import handlers as usage_handlers

        from . import dependents as marketplace_dependents
        from . import models, processors

        # Every option type is declared before anything reads them.
        option_registry.autodiscover()

        # Imported for the serializer-field hooks they register when first
        # loaded, so every process has them.
        from .catalog import filters as catalog_filters
        from .catalog import serializers as catalog_serializers  # noqa: F401
        from .plugins import PluginSpec, manager
        from .resources import serializers as resources_serializers  # noqa: F401

        # The advertised event-group catalogue is derived from the offering
        # types a deployment holds, so the first offering of a plugin has to
        # make that plugin's groups appear without waiting for a restart.
        for signal in (signals.post_save, signals.post_delete):
            signal.connect(
                event_availability.invalidate_cache_on_commit,
                sender=models.Offering,
                dispatch_uid="waldur_core.logging.availability.invalidate_cache_on_commit",
            )

        signals.pre_migrate.connect(
            check_retired_cloud_plugins,
            sender=self,
            dispatch_uid="waldur_mastermind.marketplace.check_retired_cloud_plugins",
        )

        # Pub/sub state-change events: one emitter per model, every transition,
        # any offering type. Consumers (site agents, UI clients) demultiplex on
        # the state carried in the payload.
        signals.post_save.connect(
            site_agent_handlers.send_order_state_change_to_message_queue,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.send_order_state_change_to_message_queue",
        )
        signals.post_save.connect(
            site_agent_handlers.send_resource_state_change_to_message_queue,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.send_resource_state_change_to_message_queue",
        )
        signals.post_save.connect(
            api_keys_handlers.update_api_keys_when_offering_models_change,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.update_api_keys_when_offering_models_change",
        )
        domain_events.subscribe_on_commit(
            catalog_events.OfferingPluginOptionsChanged,
            resources_handlers.follow_grace_windows_when_offering_grace_changes,
            dispatch_uid="waldur_mastermind.marketplace.follow_grace_windows_when_offering_grace_changes",
        )
        signals.post_save.connect(
            api_keys_handlers.update_api_keys_on_resource_models_change,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.update_api_keys_on_resource_models_change",
        )
        signals.post_save.connect(
            site_agent_handlers.send_end_date_change_request_to_message_queue,
            sender=models.ResourceEndDateChangeRequest,
            dispatch_uid="waldur_mastermind.marketplace.send_end_date_change_request_to_message_queue",
        )

        # OfferingProfile sync — schedule async reconciliation when profile
        # roles change or when an offering is bound/unbound.
        signals.m2m_changed.connect(
            catalog_handlers.reconcile_offering_profile_on_roles_changed,
            sender=models.OfferingProfile.roles.through,
            dispatch_uid="waldur_mastermind.marketplace.reconcile_offering_profile_on_roles_changed",
        )
        signals.post_save.connect(
            catalog_handlers.reconcile_offering_profile_on_offering_changed,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.reconcile_offering_profile_on_offering_changed",
        )
        signals.pre_save.connect(
            catalog_handlers.encrypt_secret_options_on_raw_save,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.encrypt_secret_options_on_raw_save",
        )

        from waldur_core.core.handlers import create_initial_revision

        for model in (models.Resource, models.Offering, models.Plan):
            signals.post_save.connect(
                create_initial_revision,
                sender=model,
                dispatch_uid=f"waldur_mastermind.marketplace.create_initial_revision_{model.__name__}",
            )

        signals.post_save.connect(
            usage_handlers.sync_current_usages_from_component_usage,
            sender=models.ComponentUsage,
            dispatch_uid="waldur_mastermind.marketplace.sync_current_usages",
        )

        signals.post_save.connect(
            usage_handlers.evaluate_usage_limit_on_usage_report,
            sender=models.ComponentUsage,
            dispatch_uid="waldur_mastermind.marketplace."
            "evaluate_usage_limit_on_usage_report",
        )

        signals.post_save.connect(
            usage_handlers.evaluate_usage_limit_on_daily_usage_report,
            sender=models.ComponentDailyUsage,
            dispatch_uid="waldur_mastermind.marketplace."
            "evaluate_usage_limit_on_daily_usage_report",
        )

        signals.post_save.connect(
            usage_handlers.evaluate_usage_limit_on_component_change,
            sender=models.OfferingComponent,
            dispatch_uid="waldur_mastermind.marketplace."
            "evaluate_usage_limit_on_component_change",
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingPluginOptionsChanged,
            usage_handlers.evaluate_usage_limit_on_action_change,
            dispatch_uid="waldur_mastermind.marketplace."
            "evaluate_usage_limit_on_action_change",
        )

        signals.post_save.connect(
            usage_handlers.evaluate_usage_limit_on_resource_limit_change,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace."
            "evaluate_usage_limit_on_resource_limit_change",
        )

        signals.post_save.connect(
            catalog_handlers.create_screenshot_thumbnail,
            sender=models.Screenshot,
            dispatch_uid="waldur_mastermind.marketplace.create_screenshot_thumbnail",
        )

        signals.post_save.connect(
            orders_handlers.log_order_events,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.log_order_events",
        )

        signals.post_save.connect(
            orders_handlers.notify_approvers_when_order_is_created,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.notify_approvers_when_order_is_created",
        )

        signals.post_save.connect(
            orders_handlers.notify_recipients_when_order_needs_no_consumer_approval,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.notify_recipients_when_order_needs_no_consumer_approval",
        )

        signals.post_save.connect(
            orders_handlers.maybe_auto_approve_order_for_project,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.maybe_auto_approve_order_for_project",
        )

        signals.post_save.connect(
            orders_handlers.update_resource_state_on_order_creation,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.update_resource_state_on_order_creation",
        )

        signals.post_save.connect(
            orders_handlers.update_resource_state_on_order_rejection_error_or_cancellation,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.update_resource_state_on_order_rejection_error_or_cancellation",
        )

        signals.post_save.connect(
            orders_handlers.sync_resource_limit_when_order,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.sync_resource_limit_when_order",
        )

        signals.post_save.connect(
            orders_handlers.notify_user_about_rejected_order,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.notify_user_about_rejected_order",
        )

        signals.post_save.connect(
            orders_handlers.trigger_user_action_recalculation_on_order_state_change,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.trigger_user_action_recalculation_on_order_state_change",
        )

        signals.post_save.connect(
            resources_handlers.log_resource_events,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.log_resource_events",
        )

        signals.post_save.connect(
            resources_handlers.init_resource_parent,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.init_resource_parent",
        )

        signals.post_save.connect(
            usage_handlers.update_category_quota_when_offering_is_created,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.update_category_quota_when_offering_is_created",
        )
        signals.pre_delete.connect(
            api_keys_handlers.revoke_api_keys_of_deleted_user,
            sender=core_models.User,
            dispatch_uid="waldur_mastermind.marketplace.revoke_api_keys_of_deleted_user",
        )
        signals.pre_delete.connect(
            accounts_handlers.close_service_accounts_on_project_deletion,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.marketplace.close_service_accounts_on_project_deletion",
        )

        signals.pre_delete.connect(
            accounts_handlers.close_customer_service_accounts_on_customer_deletion,
            sender=structure_models.Customer,
            dispatch_uid="waldur_mastermind.marketplace.close_customer_service_accounts_on_customer_deletion",
        )

        signals.pre_delete.connect(
            catalog_handlers.revoke_roles_on_offering_deletion,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.revoke_roles_on_offering_deletion",
        )

        signals.post_delete.connect(
            usage_handlers.update_category_quota_when_offering_is_deleted,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.update_category_quota_when_offering_is_deleted",
        )

        signals.post_delete.connect(
            catalog_handlers.delete_service_setting_when_offering_is_deleted,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.delete_service_setting_when_offering_is_deleted",
        )

        quota_signals.recalculate_quotas.connect(
            catalog_handlers.update_category_offerings_count,
            dispatch_uid="waldur_mastermind.marketplace.update_category_offerings_count",
        )

        signals.post_save.connect(
            resources_lifecycle.publish_after_save,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.publish_resource_lifecycle_events",
        )

        signals.post_save.connect(
            resources_handlers.soft_delete_resource_projects_when_resource_is_terminated,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace."
            "soft_delete_resource_projects_when_resource_is_terminated",
        )

        domain_events.subscribe_in_transaction(
            resource_events.ResourceLifecycleEvent,
            resources_handlers.maintain_resource_plan_periods,
            dispatch_uid="waldur_mastermind.marketplace.maintain_resource_plan_periods",
        )

        signals.post_save.connect(
            resources_handlers.sync_limits,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.sync_limits",
        )

        contributions.register(
            structure_serializers.CustomerSerializer,
            catalog_serializers.CUSTOMER_SERVICE_PROVIDER,
        )
        contributions.register(
            structure_serializers.PermissionProjectSerializer,
            resources_utils.PERMISSION_PROJECT_RESOURCE_COUNT,
        )
        contributions.register(
            structure_serializers.AccessSubnetSerializer,
            resources_utils.ACCESS_SUBNET_SCOPED_OFFERINGS,
        )

        # Every plugin resource serializer, subclasses declared later too.
        contributions.register(
            BaseResourceSerializer, resources_utils.MARKETPLACE_RESOURCE
        )

        filter_contributions.register(
            structure_filters.CustomerFilter,
            resources_filters.CUSTOMER_HAS_RESOURCES,
            catalog_filters.CUSTOMER_SERVICE_PROVIDER_FILTERS,
        )
        filter_contributions.register(
            structure_filters.AccessSubnetFilter,
            catalog_filters.ACCESS_SUBNET_OFFERING_FILTER,
        )
        filter_contributions.register(
            catalog_filters.OfferingFilter,
            resources_filters.OFFERING_RESOURCE_FILTERS,
        )
        filter_contributions.register(
            catalog_filters.OfferingFilter,
            resources_catalog_contributions.OFFERING_TOTAL_CUSTOMERS_ORDERING,
            subclasses=False,
        )
        filter_contributions.register(
            catalog_filters.CategoryFilter,
            resources_filters.CATEGORY_RESOURCE_FILTERS,
        )
        structure_filters.ExternalResourceVisibilityBackend.register(
            resources_filters.PluginResourceConcealmentFilter()
        )
        structure_filters.UserFilterBackend.register_extra_query(
            catalog_filters.user_extra_query
        )

        contributions.register(
            resources_serializers.ResourceSerializer,
            api_keys_serializers.RESOURCE_API_KEYS,
            site_agent_serializers.RESOURCE_DELIVERY_PROBLEMS,
        )

        # Fields of an offering's detail serializers that other domains own.
        # catalog lists them in Meta.fields, where they keep their place in
        # the API, and the owning domain fills those slots, so catalog imports
        # none of these domains. Subclasses (the public details, booking's
        # offering) get them too.
        contributions.register(
            catalog_serializers.ProviderOfferingDetailsSerializer,
            resources_catalog_contributions.OFFERING_SCOPE_RESOURCE,
            software_catalog_serializers.OFFERING_SOFTWARE_CATALOGS,
            slurm_qos_serializers.OFFERING_PARTITIONS,
            slurm_qos_serializers.OFFERING_QOS_PROFILES,
        )
        contributions.register(
            catalog_serializers.BasePlanSerializer,
            resources_catalog_contributions.PLAN_RESOURCES_COUNT,
        )
        contributions.register(
            catalog_serializers.ProviderOfferingSerializer,
            resources_catalog_contributions.OFFERING_RESOURCES_COUNT,
        )
        # Only on the provider's own details, not on the public ones.
        contributions.register(
            catalog_serializers.ProviderOfferingDetailsSerializer,
            resources_catalog_contributions.OFFERING_TOTAL_CUSTOMERS,
            site_agent_serializers.OFFERING_INTEGRATION_STATUS,
            subclasses=False,
        )

        # catalog stores an offering's agent configuration and leaves the rest
        # of it to the site agent; see catalog.agent_configuration.
        catalog_agent_configuration.register(
            site_agent_policy.SiteAgentConfigurationPolicy()
        )
        # catalog holds the account scope setting; accounts says whether a
        # switch is safe and adopts the accounts; see catalog.provider_accounts.
        catalog_provider_accounts.register(
            accounts_policy.AccountsProviderAccountsPolicy()
        )
        # catalog decides an offering's roles; resources and resource_projects
        # hold the objects they are granted on; see catalog.role_scopes.
        catalog_role_scopes.register(resources_role_scope.ResourceRoleScope())
        # catalog owns offerings and plans and asks resources about the
        # resources created from them; see catalog.offering_resources.
        catalog_offering_resources.register(
            resources_offering_resources.ResourcesOfferingResources()
        )
        catalog_role_scopes.register(
            resource_projects_role_scope.ResourceProjectRoleScope()
        )
        # A command on a resource API key reaches the agents through the site
        # agent; see api_keys.agent_commands.
        api_keys_agent_commands.register(
            site_agent_api_key_commands.SiteAgentApiKeyCommands()
        )
        # The resources of an offering refuse some changes of it; see
        # dependents.
        marketplace_dependents.register_provider(resources_offering_dependents.provider)
        marketplace_dependents.register_provider(
            maintenance_offering_dependents.provider
        )
        # What names a component's type follows a rename or a removal of it,
        # in the same transaction; see dependents.
        marketplace_dependents.register_component_renamer(
            api_key_spending_limits.rename_component_type
        )
        marketplace_dependents.register_component_renamer(
            site_agent_policy.follow_component_renamed
        )
        marketplace_dependents.register_component_renamer(
            resources_offering_resources.rename_component_type
        )
        marketplace_dependents.register_component_renamer(
            resource_projects_services.rename_component_type
        )
        marketplace_dependents.register_component_remover(
            site_agent_policy.follow_components_removed
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingResourceOptionsChanged,
            resources_handlers.fill_missing_resource_options,
            dispatch_uid="waldur_mastermind.marketplace.fill_missing_resource_options",
        )

        signals.post_save.connect(
            resources_handlers.disable_archived_service_settings_without_existing_resource,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.disable_archived_service_settings_without_existing_resource",
        )

        # What a save of an offering means (catalog.lifecycle): its state
        # handlers subscribe to OfferingStateChanged instead of post_save.
        signals.post_save.connect(
            catalog_lifecycle.publish_after_save,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.publish_offering_lifecycle_events",
        )
        domain_events.subscribe_in_transaction(
            catalog_events.OfferingStateChanged,
            resources_handlers.disable_service_settings_without_existing_resource_when_archived,
            dispatch_uid="waldur_mastermind.marketplace.disable_service_settings_without_existing_resource_when_archived",
        )

        signals.post_save.connect(
            resources_handlers.enable_service_settings_with_existing_resource,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.enable_service_settings_whith_existing_resource",
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingStateChanged,
            resources_handlers.enable_service_settings_when_not_archived,
            dispatch_uid="waldur_mastermind.marketplace.enable_service_settings_when_not_archived",
        )

        signals.post_save.connect(
            catalog_handlers.plan_component_has_been_updated,
            sender=models.PlanComponent,
            dispatch_uid="waldur_mastermind.plan_component_has_been_updated",
        )

        signals.post_save.connect(
            catalog_handlers.offering_component_has_been_created_or_updated,
            sender=models.OfferingComponent,
            dispatch_uid="waldur_mastermind.offering_component_has_been_created_or_updated",
        )

        signals.post_delete.connect(
            catalog_handlers.offering_component_has_been_deleted,
            sender=models.OfferingComponent,
            dispatch_uid="waldur_mastermind.offering_component_has_been_deleted",
        )

        signals.post_save.connect(
            catalog_handlers.plan_has_been_created_or_updated,
            sender=models.Plan,
            dispatch_uid="waldur_mastermind.plan_has_been_created_or_updated",
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingCreated
            | catalog_events.OfferingStateChanged
            | catalog_events.OfferingOrderFormChanged
            | catalog_events.OfferingReportFormChanged,
            catalog_handlers.offering_has_been_created_or_updated,
            dispatch_uid="waldur_mastermind.plan_has_been_created_or_updated",
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingComplianceChecklistChanged,
            accounts_handlers.create_checklist_completions_for_existing_users,
            dispatch_uid="waldur_mastermind.marketplace.create_checklist_completions_for_existing_users",
        )

        manager.register_plugin_options(
            accounts_serializers.OfferingUserPluginOptionsSerializer
        )
        manager.register_plugin_options(
            api_keys_serializers.ApiKeysPluginOptionsSerializer
        )
        manager.register_plugin_options(
            resource_projects_serializers.ResourceProjectsPluginOptionsSerializer
        )
        manager.register_plugin_options(
            s3_browser_serializers.S3BrowserPluginOptionsSerializer
        )
        manager.register_plugin_options(posix_serializers.GLAuthPluginOptionsSerializer)
        manager.register_secret_options(posix_serializers.GLAuthSecretOptionsSerializer)

        manager.register(
            PluginSpec(
                offering_type=BASIC_OFFERING,
                create_resource_processor=processors.BasicCreateResourceProcessor,
                update_resource_processor=processors.BasicUpdateResourceProcessor,
                delete_resource_processor=processors.BasicDeleteResourceProcessor,
                enable_usage_notifications=True,
                enable_remote_support=True,
                can_update_limits=True,
                can_terminate_order=True,
                supports_order_retry=True,
                # The provider carries a release change out and reports it done.
                supports_releases=True,
            )
        )

        domain_events.subscribe_in_transaction(
            structure_events.ProjectMoving,
            catalog_handlers.refuse_to_move_project_with_offering_that_must_stay,
            dispatch_uid="waldur_mastermind.marketplace.refuse_to_move_project_with_offering_that_must_stay",
        )

        domain_events.subscribe_in_transaction(
            structure_events.ProjectMoved,
            catalog_handlers.update_customer_of_offering_if_project_has_been_moved,
            dispatch_uid="waldur_mastermind.marketplace.update_customer_of_offering_if_project_has_been_moved",
        )

        signals.post_save.connect(
            resources_handlers.release_grace_pauses_when_project_end_date_changes,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.marketplace.release_grace_pauses_when_project_end_date_changes",
        )

        signals.post_save.connect(
            resources_handlers.release_end_date_pause_when_resource_end_date_changes,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.release_end_date_pause_when_resource_end_date_changes",
        )

        signals.post_save.connect(
            orders_handlers.process_invitations_and_orders_when_project_start_date_is_unset,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.marketplace.process_invitations_and_orders_when_project_start_date_is_unset",
        )

        signals.post_save.connect(
            resources_handlers.resource_state_has_been_changed,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.resource_state_has_been_changed",
        )
        signals.post_save.connect(
            accounts_handlers.trigger_scim_sync_on_resource_ok,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.trigger_scim_sync_on_resource_ok",
        )
        signals.post_save.connect(
            accounts_handlers.create_offering_users_when_resource_recovers,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_users_when_resource_recovers",
        )

        signals.post_save.connect(
            resources_handlers.resource_has_been_changed,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.resource_has_been_changed",
        )

        signals.post_save.connect(
            resources_handlers.delete_expired_project_if_every_resource_has_been_terminated,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace."
            "delete_expired_project_if_every_resource_has_been_terminated",
        )

        signals.post_save.connect(
            accounts_handlers.log_offering_user_created,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.log_offering_user_created",
        )

        signals.post_save.connect(
            accounts_handlers.clear_account_creation_failure,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.clear_account_creation_failure",
        )

        signals.post_delete.connect(
            accounts_handlers.log_offering_user_deleted,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.log_offering_user_deleted",
        )

        for posix_consumer_model in (
            models.OfferingUser,
            models.ServiceProviderAccount,
            models.RobotAccount,
            models.OfferingUserGroup,
            models.OfferingRoleGroup,
        ):
            signals.post_delete.connect(
                posix_handlers.release_posix_allocations_on_consumer_deletion,
                sender=posix_consumer_model,
                dispatch_uid="waldur_mastermind.marketplace."
                f"release_posix_allocations_on_{posix_consumer_model.__name__.lower()}_deletion",
            )

        signals.post_save.connect(
            accounts_handlers.log_offering_user_fields_updated,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.log_offering_user_fields_updated",
        )

        signals.post_save.connect(
            accounts_handlers.create_offering_user_checklist_completions,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_user_checklist_completions",
        )

        signals.pre_delete.connect(
            accounts_handlers.delete_offering_user_checklist_completions,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.delete_offering_user_checklist_completions",
        )

        signals.post_save.connect(
            site_agent_handlers.send_offering_user_created_message,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.send_offering_user_created_message",
        )

        # Provider-level accounts announce themselves on their own object type,
        # anchored on the provider's customer. The per-offering OFFERING_USER
        # events keep firing too, so a consumer that only knows those is
        # unaffected by this.
        signals.post_save.connect(
            site_agent_handlers.send_provider_account_created_message,
            sender=models.ServiceProviderAccount,
            dispatch_uid="waldur_mastermind.marketplace.send_provider_account_created_message",
        )

        signals.post_save.connect(
            site_agent_handlers.send_provider_account_updated_message,
            sender=models.ServiceProviderAccount,
            dispatch_uid="waldur_mastermind.marketplace.send_provider_account_updated_message",
        )

        signals.post_delete.connect(
            site_agent_handlers.send_provider_account_deleted_message,
            sender=models.ServiceProviderAccount,
            dispatch_uid="waldur_mastermind.marketplace.send_provider_account_deleted_message",
        )

        signals.post_save.connect(
            site_agent_handlers.send_offering_user_updated_message,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.send_offering_user_updated_message",
        )

        signals.post_save.connect(
            accounts_handlers.trigger_scim_sync_on_offering_user_ok,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.trigger_scim_sync_on_offering_user_ok",
        )

        signals.post_delete.connect(
            site_agent_handlers.send_offering_user_deleted_message,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.send_offering_user_deleted_message",
        )

        signals.post_save.connect(
            accounts_handlers.log_resource_robot_account_created_or_updated,
            sender=models.RobotAccount,
            dispatch_uid="waldur_core.marketplace.handlers.log_resource_robot_account_created_or_updated",
        )

        signals.post_delete.connect(
            accounts_handlers.log_resource_robot_account_deleted,
            sender=models.RobotAccount,
            dispatch_uid="waldur_core.marketplace.handlers.log_resource_robot_account_deleted",
        )

        # Django sends the signals with the concrete class, never with the
        # abstract ScopedServiceAccount.
        for service_account_model in (
            models.ProjectServiceAccount,
            models.CustomerServiceAccount,
        ):
            signals.post_save.connect(
                accounts_handlers.log_service_account_created_or_updated,
                sender=service_account_model,
                dispatch_uid=f"waldur_mastermind.marketplace.log_service_account_created_or_updated_{service_account_model.__name__}",
            )
            signals.post_delete.connect(
                accounts_handlers.log_service_account_deleted,
                sender=service_account_model,
                dispatch_uid=f"waldur_mastermind.marketplace.log_service_account_deleted_{service_account_model.__name__}",
            )

        signals.post_delete.connect(
            accounts_handlers.purge_offering_role_groups_on_scope_delete,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.purge_role_groups_on_resource_delete",
        )
        signals.post_delete.connect(
            accounts_handlers.purge_offering_role_groups_on_scope_delete,
            sender=models.ResourceProject,
            dispatch_uid="waldur_mastermind.marketplace.purge_role_groups_on_rp_delete",
        )

        permission_signals.role_granted.connect(
            accounts_handlers.create_offering_users_when_project_role_granted,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_user_when_project_role_created",
        )

        permission_signals.role_revoked.connect(
            accounts_handlers.request_offering_user_deletion_when_project_access_lost,
            dispatch_uid="waldur_mastermind.marketplace.request_offering_user_deletion_when_project_access_lost",
        )

        permission_signals.role_revoked.connect(
            accounts_handlers.handle_user_role_revoked,
            dispatch_uid="waldur_mastermind.marketplace.handle_user_role_revoked",
        )

        signals.post_save.connect(
            maintenance_handlers.log_maintenance_announcement_events,
            sender=models.MaintenanceAnnouncement,
            dispatch_uid="waldur_mastermind.marketplace.log_maintenance_announcement_events",
        )

        signals.pre_delete.connect(
            maintenance_handlers.log_maintenance_announcement_deleted,
            sender=models.MaintenanceAnnouncement,
            dispatch_uid="waldur_mastermind.marketplace.log_maintenance_announcement_deleted",
        )

        signals.post_save.connect(
            accounts_handlers.create_offering_users_if_order_is_valid,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_users_when_order_becomes_pending_provider",
        )

        domain_events.subscribe_on_commit(
            orders_events.ResourceProvisioned,
            accounts_handlers.create_offering_user_for_new_resource,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_user_for_new_resource",
        )

        domain_events.subscribe_in_transaction(
            catalog_events.OfferingPluginOptionsChanged,
            accounts_handlers.update_offering_user_username_after_offering_settings_change,
            dispatch_uid="waldur_mastermind.marketplace.update_offering_user_username_after_offering_settings_change",
        )

        domain_events.subscribe_on_commit(
            catalog_events.OfferingPluginOptionsChanged,
            accounts_handlers.create_offering_users_when_allowed,
            dispatch_uid="waldur_mastermind.marketplace.create_offering_users_when_allowed",
        )

        signals.post_save.connect(
            accounts_handlers.update_offering_user_username_after_provider_settings_change,
            sender=models.ServiceProvider,
            dispatch_uid="waldur_mastermind.marketplace.update_offering_user_username_after_provider_settings_change",
        )

        signals.post_save.connect(
            posix_handlers.create_provider_project_group_for_resource,
            sender=models.Resource,
            dispatch_uid="waldur_mastermind.marketplace.create_provider_project_group_for_resource",
        )

        signals.post_delete.connect(
            posix_handlers.release_provider_project_group_gid,
            sender=models.ServiceProviderProjectGroup,
            dispatch_uid="waldur_mastermind.marketplace.release_provider_project_group_gid",
        )

        signals.post_save.connect(
            posix_handlers.send_project_group_saved_message,
            sender=models.ServiceProviderProjectGroup,
            dispatch_uid="waldur_mastermind.marketplace.send_project_group_saved_message",
        )

        signals.post_delete.connect(
            posix_handlers.send_project_group_deleted_message,
            sender=models.ServiceProviderProjectGroup,
            dispatch_uid="waldur_mastermind.marketplace.send_project_group_deleted_message",
        )

        signals.post_save.connect(
            posix_handlers.send_project_groups_switch_message,
            sender=models.ServiceProvider,
            dispatch_uid="waldur_mastermind.marketplace.send_project_groups_switch_message",
        )

        signals.post_save.connect(
            posix_handlers.backfill_project_groups_when_enabled,
            sender=models.ServiceProvider,
            dispatch_uid="waldur_mastermind.marketplace.backfill_project_groups_when_enabled",
        )

        signals.post_save.connect(
            posix_handlers.backfill_project_groups_when_pool_saved,
            sender=models.PosixIdPool,
            dispatch_uid="waldur_mastermind.marketplace.backfill_project_groups_when_pool_saved",
        )

        signals.pre_delete.connect(
            posix_handlers.protect_pool_holding_project_group_gids,
            sender=models.PosixIdPool,
            dispatch_uid="waldur_mastermind.marketplace.protect_pool_holding_project_group_gids",
        )

        signals.post_save.connect(
            posix_handlers.create_provider_project_group_on_order_approval,
            sender=models.Order,
            dispatch_uid="waldur_mastermind.marketplace.create_provider_project_group_on_order_approval",
        )

        signals.post_save.connect(
            accounts_handlers.update_offering_user_username_after_user_change,
            sender=core_models.User,
            dispatch_uid="waldur_mastermind.marketplace.update_offering_user_username_after_user_change",
        )

        signals.post_save.connect(
            site_agent_handlers.send_user_attribute_update_message,
            sender=core_models.User,
            dispatch_uid="waldur_mastermind.marketplace.send_user_attribute_update_message",
        )

        signals.post_save.connect(
            site_agent_handlers.send_user_account_status_message,
            sender=core_models.User,
            dispatch_uid="waldur_mastermind.marketplace.send_user_account_status_message",
        )

        signals.pre_delete.connect(
            accounts_handlers.close_course_accounts_after_project_removal,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.marketplace.close_course_accounts_after_project_removal",
        )
        signals.post_save.connect(
            catalog_handlers.log_terms_of_service_consent_granted,
            sender=models.UserOfferingConsent,
            dispatch_uid="waldur_mastermind.marketplace.log_terms_of_service_consent_granted",
        )
        signals.post_save.connect(
            catalog_handlers.log_terms_of_service_consent_revoked,
            sender=models.UserOfferingConsent,
            dispatch_uid="waldur_mastermind.marketplace.log_terms_of_service_consent_revoked",
        )

        signals.post_save.connect(
            catalog_handlers.notify_users_about_tos_update_signal,
            sender=models.OfferingTermsOfService,
            dispatch_uid="waldur_mastermind.marketplace.notify_users_about_tos_update_signal",
        )
        signals.post_save.connect(
            catalog_handlers.notify_offering_user_about_tos_requirement,
            sender=models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace.notify_offering_user_about_tos_requirement",
        )
        # On commit: it queues a Celery task, which must not run before the
        # state it reads is committed.
        domain_events.subscribe_on_commit(
            catalog_events.OfferingStateChanged,
            resources_handlers.update_resource_scope_availability_on_offering_state_change,
            dispatch_uid="waldur_mastermind.marketplace.update_resource_scope_availability_on_offering_state_change",
        )
        domain_events.subscribe_on_commit(
            catalog_events.OfferingMoved,
            posix_handlers.ensure_groups_on_offering_moved,
            dispatch_uid="waldur_mastermind.marketplace.ensure_groups_on_offering_moved",
        )
        domain_events.subscribe_on_commit(
            resource_events.ResourceMoved,
            posix_handlers.ensure_group_on_resource_moved,
            dispatch_uid="waldur_mastermind.marketplace.ensure_group_on_resource_moved",
        )
        domain_events.subscribe_on_commit(
            orders_events.OrderInfoSet,
            site_agent_handlers.publish_order_info,
            dispatch_uid="waldur_mastermind.marketplace.publish_order_info",
        )

        signals.post_save.connect(
            accounts_handlers.trigger_scim_sync_on_login_nodes_change,
            sender=models.Offering,
            dispatch_uid="waldur_mastermind.marketplace.trigger_scim_sync_on_login_nodes_change",
        )

        signals.post_save.connect(
            resources_handlers.log_resource_limit_change_request_events,
            sender=models.ResourceLimitChangeRequest,
            dispatch_uid="waldur_mastermind.marketplace.log_resource_limit_change_request_events",
        )

        signals.post_save.connect(
            resources_handlers.log_resource_end_date_change_request_events,
            sender=models.ResourceEndDateChangeRequest,
            dispatch_uid="waldur_mastermind.marketplace.log_resource_end_date_change_request_events",
        )

        signals.post_save.connect(
            resources_handlers.notify_about_resource_end_date_change_request,
            sender=models.ResourceEndDateChangeRequest,
            dispatch_uid="waldur_mastermind.marketplace.notify_about_resource_end_date_change_request",
        )

        signals.post_save.connect(
            catalog_handlers.log_access_subnet_offering_scope_save,
            sender=models.AccessSubnetOfferingScope,
            dispatch_uid="waldur_mastermind.marketplace.log_access_subnet_offering_scope_save",
        )
        signals.post_delete.connect(
            catalog_handlers.log_access_subnet_offering_scope_deletion,
            sender=models.AccessSubnetOfferingScope,
            dispatch_uid="waldur_mastermind.marketplace.log_access_subnet_offering_scope_deletion",
        )

        signals.post_save.connect(
            catalog_handlers.log_offering_access_subnet_save,
            sender=models.OfferingAccessSubnet,
            dispatch_uid="waldur_mastermind.marketplace.log_offering_access_subnet_save",
        )
        signals.post_delete.connect(
            catalog_handlers.log_offering_access_subnet_deletion,
            sender=models.OfferingAccessSubnet,
            dispatch_uid="waldur_mastermind.marketplace.log_offering_access_subnet_deletion",
        )

        # Register user action cleanup handlers for marketplace models
        from waldur_core.user_actions.handlers import register_cleanup_handler

        register_cleanup_handler(
            models.Order, models.Offering, models.Resource, models.OfferingUser
        )

        from waldur_core.permissions.pat_filtering import register_pat_filter
        from waldur_mastermind.marketplace.api_keys.managers import (
            pat_filter_resource_api_keys,
        )

        from .core_hooks import register_core_hooks
        from .structure_hooks import register_structure_hooks

        register_core_hooks()
        register_structure_hooks()

        from waldur_core.permissions.utils import register_role_change_guard

        register_role_change_guard(
            resources_handlers.guard_terminated_resource_role_change
        )
        register_pat_filter(models.ResourceApiKey)(pat_filter_resource_api_keys)
