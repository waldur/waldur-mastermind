from django.apps import AppConfig
from django.db.models import signals


def _create_discounted_resource_on_activation(resource):
    from waldur_mastermind.promotions import handlers

    handlers.create_discounted_resource_on_activation(resource)


def _get_discount_for_resource(resource, year, month, unit_price):
    from waldur_mastermind.promotions import models

    return models.Campaign.get_discount_for_resource(resource, year, month, unit_price)


class BookingConfig(AppConfig):
    name = "waldur_mastermind.promotions"
    verbose_name = "Promotions"

    def ready(self):
        from waldur_core.core import contributions
        from waldur_mastermind.invoices import hooks as invoices_hooks
        from waldur_mastermind.marketplace.catalog import (
            serializers as catalog_serializers,
        )
        from waldur_mastermind.promotions import handlers, models
        from waldur_mastermind.promotions import serializers as promotions_serializers

        # Not on booking's offering, which extends the public details.
        contributions.register(
            catalog_serializers.PublicOfferingDetailsSerializer,
            promotions_serializers.OFFERING_PROMOTION_CAMPAIGNS,
            subclasses=False,
        )

        signals.post_save.connect(
            handlers.apply_campaign_to_pending_invoices,
            sender=models.Campaign,
            dispatch_uid="waldur_mastermind.promotions.apply_campaign_to_pending_invoices",
        )
        invoices_hooks.promotions.register(
            invoices_hooks.PromotionsProvider(
                create_discounted_resource_on_activation=_create_discounted_resource_on_activation,
                get_discount_for_resource=_get_discount_for_resource,
            )
        )
