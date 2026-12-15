from django.apps import AppConfig
from django.db.models import signals


class MarketplaceSupportConfig(AppConfig):
    name = "waldur_mastermind.marketplace_support"
    verbose_name = "Marketplace supports"

    def ready(self):
        from waldur_core.core import signals as core_signals
        from waldur_core.core.models import SshPublicKey
        from waldur_core.permissions.models import UserRole
        from waldur_mastermind.marketplace.enums import SUPPORT_OFFERING
        from waldur_mastermind.marketplace.orders import models as orders_models
        from waldur_mastermind.marketplace.orders import (
            serializers as orders_serializers,
        )
        from waldur_mastermind.marketplace.plugins import PluginSpec, manager
        from waldur_mastermind.marketplace_support.serializers import (
            SupportPluginOptionsSerializer,
            SupportSecretOptionsSerializer,
            add_issue,
            attach_issues,
        )
        from waldur_mastermind.support import models as support_models

        from . import handlers, processor

        signals.post_save.connect(
            handlers.update_order_if_issue_was_complete,
            sender=support_models.Issue,
            dispatch_uid="waldur_mastermind.marketplace_support.update_order_if_issue_was_complete",
        )

        signals.post_save.connect(
            handlers.notify_about_request_based_item_creation,
            sender=support_models.Issue,
            dispatch_uid="waldur_mastermind.marketplace_support.notify_about_request_based_item_creation",
        )

        manager.register(
            PluginSpec(
                offering_type=SUPPORT_OFFERING,
                create_resource_processor=processor.CreateRequestProcessor,
                update_resource_processor=processor.UpdateRequestProcessor,
                delete_resource_processor=processor.DeleteRequestProcessor,
                can_terminate_order=True,
                enable_usage_notifications=True,
                enable_remote_support=True,
                can_update_limits=True,
                plugin_options_serializer=SupportPluginOptionsSerializer,
                secret_options_serializer=SupportSecretOptionsSerializer,
            )
        )

        core_signals.pre_serializer_fields.connect(
            sender=orders_serializers.OrderDetailsSerializer,
            receiver=add_issue,
        )
        orders_serializers.OrderDetailsSerializer.page_loaders.append(attach_issues)

        signals.post_save.connect(
            handlers.create_issue_for_pending_support_order,
            sender=orders_models.Order,
            dispatch_uid="waldur_mastermind.marketplace_support.create_issue_for_pending_support_order",
        )

        signals.post_save.connect(
            handlers.create_issue_if_membership_changed,
            sender=UserRole,
            dispatch_uid="waldur_mastermind.marketplace_support.create_issue_if_membership_changed",
        )

        signals.post_save.connect(
            handlers.create_issue_if_ssh_key_added,
            sender=SshPublicKey,
            dispatch_uid="waldur_mastermind.marketplace_support.create_issue_if_ssh_key_added",
        )

        signals.post_delete.connect(
            handlers.create_issue_if_ssh_key_removed,
            sender=SshPublicKey,
            dispatch_uid="waldur_mastermind.marketplace_support.create_issue_if_ssh_key_removed",
        )
