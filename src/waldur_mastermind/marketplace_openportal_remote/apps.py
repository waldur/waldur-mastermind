from django.apps import AppConfig
from django.conf import settings as django_settings
from django.db.models import signals


class MarketplaceOpenPortalRemoteConfig(AppConfig):
    name = "waldur_mastermind.marketplace_openportal_remote"
    verbose_name = "Marketplace OpenPortal Remote"
    service_name = "OpenPortal Remote"

    def ready(self):
        # These need to be imported here to avoid circular imports
        from waldur_core.core import events as domain_events
        from waldur_mastermind.marketplace.catalog import models as catalog_models
        from waldur_mastermind.marketplace.enums import BillingTypes, LimitPeriods
        from waldur_mastermind.marketplace.plugins import Component, PluginSpec, manager
        from waldur_mastermind.marketplace.resources import (
            handlers as resources_handlers,
        )
        from waldur_mastermind.marketplace_openportal_remote import (
            PLUGIN_NAME,
            handlers,
            processor,
        )
        from waldur_openportal import events as openportal_events
        from waldur_openportal import models as openportal_models
        from waldur_openportal.apps import OpenPortalConfig

        signals.post_save.connect(
            handlers.update_component_quota,
            sender=openportal_models.RemoteAllocation,
            dispatch_uid="waldur_mastermind.marketplace_openportal_remote.update_component_quota",
        )

        resources_handlers.connect_resource_handlers(openportal_models.RemoteAllocation)
        resources_handlers.connect_resource_metadata_handlers(
            openportal_models.RemoteAllocation
        )

        default_limits = django_settings.WALDUR_OPENPORTAL["DEFAULT_LIMITS"]

        manager.register(
            PluginSpec(
                offering_type=PLUGIN_NAME,
                create_resource_processor=processor.CreateRemoteAllocationProcessor,
                update_resource_processor=processor.UpdateRemoteAllocationLimitsProcessor,
                delete_resource_processor=processor.DeleteRemoteAllocationProcessor,
                can_update_limits=True,
                # Allocation.node_limit is a BigIntegerField.
                max_limit_decimal_places=0,
                components=(
                    Component(
                        type="node",
                        name="NODE",
                        measured_unit="hours",
                        billing_type=BillingTypes.USAGE,
                        limit_period=LimitPeriods.TOTAL,
                        limit_amount=default_limits["NODE"],
                    ),
                ),
                service_type=OpenPortalConfig.service_name,
            )
        )

        domain_events.subscribe_in_transaction(
            openportal_events.RemoteAssociationCreated,
            handlers.create_offering_user_for_openportal_remote_user,
            dispatch_uid="waldur_mastermind.marketplace_openportal_remote.create_offering_user_for_openportal_remote_user",
        )

        domain_events.subscribe_in_transaction(
            openportal_events.RemoteAssociationDeleted,
            handlers.drop_offering_user_for_openportal_remote_user,
            dispatch_uid="waldur_mastermind.marketplace_openportal_remote.drop_offering_user_for_openportal_remote_user",
        )

        signals.post_save.connect(
            handlers.sync_offering_resource_options,
            sender=catalog_models.Offering,
            dispatch_uid="waldur_mastermind.marketplace_openportal_remote."
            "sync_offering_resource_options",
        )

        # Associations of a remote allocation are concealed with it.
        from waldur_mastermind.marketplace.resources.filters import (
            register_concealment_parent,
        )

        register_concealment_parent(
            openportal_models.RemoteAssociation,
            "allocation",
            openportal_models.RemoteAllocation,
        )
