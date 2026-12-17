from django.apps import AppConfig
from django.db.models import signals

from waldur_mastermind.marketplace.enums import REMOTE_OFFERING


class MarketplaceRemoteConfig(AppConfig):
    name = "waldur_mastermind.marketplace_remote"
    verbose_name = "Remote Marketplace"

    def ready(self):
        from waldur_core.permissions import signals as permission_signals
        from waldur_core.structure import hooks as structure_hooks
        from waldur_core.structure.models import Project
        from waldur_mastermind.marketplace import plugins
        from waldur_mastermind.marketplace.orders import models as orders_models
        from waldur_mastermind.marketplace.resources import models as resources_models
        from waldur_mastermind.marketplace_remote import (
            constants,
            handlers,
            processors,
            serializers,
        )

        ProjectUpdateRequest = self.get_model("ProjectUpdateRequest")

        plugins.manager.register(
            plugins.PluginSpec(
                offering_type=REMOTE_OFFERING,
                create_resource_processor=processors.RemoteCreateResourceProcessor,
                update_resource_processor=processors.RemoteUpdateResourceProcessor,
                delete_resource_processor=processors.RemoteDeleteResourceProcessor,
                can_update_limits=True,
                can_manage_offering_components=False,
                plan_fields_that_cannot_be_edited=constants.PLAN_FIELDS,
                can_manage_plans=False,
                synced_offering_fields=constants.OFFERING_FIELDS,
                local_plugin_options=constants.LOCAL_PLUGIN_OPTIONS,
                secret_options_serializer=serializers.RemoteServiceSecretOptionsSerializer,
            )
        )

        permission_signals.role_granted.connect(
            handlers.sync_permission_with_remote,
            dispatch_uid="marketplace_remote.sync_permission_when_role_granted",
        )

        permission_signals.role_revoked.connect(
            handlers.sync_permission_with_remote,
            dispatch_uid="marketplace_remote.sync_permission_when_role_revoked",
        )

        permission_signals.role_updated.connect(
            handlers.sync_permission_with_remote,
            dispatch_uid="marketplace_remote.sync_permission_when_role_updated",
        )

        signals.post_save.connect(
            handlers.create_request_when_project_is_updated,
            sender=Project,
            dispatch_uid="marketplace_remote.create_request_when_project_is_updated",
        )

        signals.post_save.connect(
            handlers.sync_remote_project_when_request_is_approved,
            sender=ProjectUpdateRequest,
            dispatch_uid="marketplace_remote.sync_remote_project_when_request_is_approved",
        )

        signals.post_save.connect(
            handlers.log_request_events,
            sender=ProjectUpdateRequest,
            dispatch_uid="marketplace_remote.log_request_events",
        )

        signals.post_save.connect(
            handlers.notify_about_project_details_update,
            sender=ProjectUpdateRequest,
            dispatch_uid="marketplace_remote.notify_about_project_details_update",
        )

        signals.post_delete.connect(
            handlers.delete_remote_project,
            sender=Project,
            dispatch_uid="marketplace_remote.delete_remote_project",
        )

        signals.post_save.connect(
            handlers.trigger_order_callback,
            sender=orders_models.Order,
            dispatch_uid="marketplace_remote.trigger_order_notification",
        )

        signals.post_save.connect(
            handlers.update_remote_resource_options,
            sender=resources_models.Resource,
            dispatch_uid="marketplace_remote.update_remote_resource_options",
        )

        signals.post_save.connect(
            handlers.update_remote_resource_end_date,
            sender=resources_models.Resource,
            dispatch_uid="marketplace_remote.update_remote_resource_end_date",
        )

        structure_hooks.register_remote_project_sync_handler(
            handlers.schedule_sync_remote_project
        )
        structure_hooks.register_remote_project_clean_handler(
            handlers.schedule_clean_remote_projects
        )
