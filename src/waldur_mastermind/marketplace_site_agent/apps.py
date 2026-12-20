from django.apps import AppConfig
from django.db.models import signals

from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING


def _generate_agent_config(validated_offerings, validated_data, waldur_api_url: str):
    from waldur_mastermind.marketplace_site_agent import config_builder

    source = validated_data["configuration_source"]
    generated = config_builder.GeneratedAgentConfig(
        validated_data["secret_format"], source
    )
    generated.config["timezone"] = validated_data.get("timezone", "UTC")
    include_policy = validated_data.get("include_policy_settings", True)

    for offering in validated_offerings:
        if source == config_builder.WALDUR_SOURCE:
            offering_config = config_builder.build_bootstrap_offering_config(
                offering, waldur_api_url, generated
            )
        else:
            offering_config = config_builder.build_offering_config(
                offering, waldur_api_url, include_policy, generated
            )
        generated.config["offerings"].append(offering_config)
    return generated


def _offering_agent_config(offering) -> dict[str, object]:
    from waldur_mastermind.marketplace_site_agent import config_builder, config_drift

    served = config_builder.offering_agent_config(offering)
    # Kept so that an agent that loads this version can later be told what
    # changed since (#1641).
    config_drift.record_served(offering, served)
    return served


def _import_agent_configuration(
    request, view, offering, data: dict[str, object]
) -> dict[str, object]:
    from waldur_mastermind.marketplace_site_agent import agent_import_options

    return agent_import_options.run_import(request, view, offering, data)


def _count_disconnected_agents(offering) -> int:
    from waldur_mastermind.marketplace.site_agent.models import IntegrationStatus

    # A usage reporter runs on a schedule, so it is disconnected between runs.
    return (
        IntegrationStatus.objects.filter(
            offering=offering, status=IntegrationStatus.States.DISCONNECTED
        )
        .exclude(agent_type=IntegrationStatus.AgentTypes.USAGE_REPORTING)
        .count()
    )


class MarketplaceSlurmConfig(AppConfig):
    name = "waldur_mastermind.marketplace_site_agent"
    verbose_name = "Marketplace SLURM Remote"
    service_name = "SLURM remote"

    def ready(self):
        from waldur_core.core import events as domain_events
        from waldur_core.permissions import signals as permission_signals
        from waldur_core.structure import events as structure_events
        from waldur_mastermind.marketplace import hooks as marketplace_hooks
        from waldur_mastermind.marketplace.accounts import models as accounts_models
        from waldur_mastermind.marketplace.plugins import PluginSpec, manager
        from waldur_mastermind.marketplace.resources import events as resource_events
        from waldur_mastermind.marketplace.resources import models as resources_models
        from waldur_mastermind.marketplace_site_agent import (
            capabilities,
            executors,
            handlers,
            models,
            pat_templates,
            processor,
            serializers,
            utils,
        )

        pat_templates.register_templates()

        manager.register(
            PluginSpec(
                offering_type=SITE_AGENT_OFFERING,
                create_resource_processor=processor.CreateAllocationProcessor,
                update_resource_processor=processor.UpdateAllocationLimitsProcessor,
                delete_resource_processor=processor.DeleteAllocationProcessor,
                can_update_limits=True,
                enable_remote_support=True,
                pull_resource_executor=executors.AgentResourcePullExecutor,
                supports_order_retry=True,
                # No max_limit_decimal_places: this one offering type fronts every
                # site agent, and its backends disagree about whether a limit can
                # hold a fraction. The advisory says what is known about the
                # individual offering instead of capping the whole type.
                limit_precision_advisory=utils.get_limit_precision_advisory,
                supports_releases=True,
                release_change_refusal=capabilities.get_release_change_refusal,
                release_advisory=capabilities.get_release_advisory,
                plugin_options_serializer=serializers.AgentPluginOptionsSerializer,
            )
        )

        signals.post_save.connect(
            handlers.send_offering_user_username_message,
            sender=accounts_models.OfferingUser,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_offering_user_username_message",
        )

        signals.post_save.connect(
            handlers.send_resource_update_message_to_queue,
            sender=resources_models.Resource,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_resource_update_message_to_queue",
        )

        permission_signals.role_granted.connect(
            handlers.send_role_granted_message_to_queue,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_role_granted_message_to_queue",
        )

        permission_signals.role_revoked.connect(
            handlers.send_role_revoked_message_to_queue,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_role_revoked_message_to_queue",
        )

        signals.post_save.connect(
            handlers.send_project_service_account_info,
            sender=accounts_models.ProjectServiceAccount,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_project_service_account_info",
        )

        signals.post_save.connect(
            handlers.send_project_service_account_deletion_info,
            sender=accounts_models.ProjectServiceAccount,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_project_service_account_deletion_info",
        )

        signals.post_save.connect(
            handlers.send_course_account_info,
            sender=accounts_models.CourseAccount,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_course_account_info",
        )

        signals.post_save.connect(
            handlers.send_course_account_deletion_info,
            sender=accounts_models.CourseAccount,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_course_account_deletion_info",
        )

        signals.pre_delete.connect(
            handlers.cleanup_agent_identity_queue,
            sender=models.AgentIdentity,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.cleanup_agent_identity_queue",
        )

        domain_events.subscribe_on_commit(
            structure_events.ProjectMoved,
            handlers.send_resource_messages_on_project_move,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.send_resource_messages_on_project_move",
        )

        domain_events.subscribe_on_commit(
            resource_events.ResourceGracePeriodChanged,
            handlers.push_resource_when_grace_period_changes,
            dispatch_uid="waldur_mastermind.marketplace_site_agent.push_resource_when_grace_period_changes",
        )

        marketplace_hooks.site_agent.register(
            marketplace_hooks.SiteAgentProvider(
                generate_agent_config=_generate_agent_config,
                offering_agent_config=_offering_agent_config,
                import_agent_configuration=_import_agent_configuration,
                count_disconnected_agents=_count_disconnected_agents,
            )
        )
