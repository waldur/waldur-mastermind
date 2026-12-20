from django.apps import AppConfig
from django.db.models import signals


class BillingConfig(AppConfig):
    name = "waldur_mastermind.billing"
    verbose_name = "Billing"

    def ready(self):
        from waldur_core.core import contributions, filter_contributions
        from waldur_core.structure import filters as structure_filters
        from waldur_core.structure import serializers as structure_serializers
        from waldur_mastermind.billing import filters as billing_filters
        from waldur_mastermind.billing import serializers as billing_serializers
        from waldur_mastermind.billing.serializers import (
            CUSTOMER_PRICE_ESTIMATE,
            PROJECT_PRICE_ESTIMATE,
            FinancialReportSerializer,
        )
        from waldur_mastermind.invoices import models as invoices_models
        from waldur_mastermind.invoices import serializers as invoices_serializers
        from waldur_mastermind.marketplace.catalog import (
            serializers as catalog_serializers,
        )
        from waldur_mastermind.marketplace.resources import (
            provider_consumer_serializers as resources_provider_consumer_serializers,
        )
        from waldur_mastermind.policy import serializers as policy_serializers

        from . import handlers, models

        for index, model in enumerate(models.PriceEstimate.get_estimated_models()):
            signals.post_save.connect(
                handlers.create_price_estimate,
                sender=model,
                dispatch_uid="waldur_mastermind.billing."
                f"create_price_estimate_{index}_{model.__class__}",
            )

        for index, model in enumerate(models.PriceEstimate.get_estimated_models()):
            signals.pre_delete.connect(
                handlers.delete_stale_price_estimate,
                sender=model,
                dispatch_uid="waldur_mastermind.billing."
                f"delete_stale_price_estimate_{index}_{model.__class__}",
            )

        signals.post_save.connect(
            handlers.update_estimate_when_invoice_is_created,
            sender=invoices_models.Invoice,
            dispatch_uid="waldur_mastermind.billing."
            "update_estimate_when_invoice_is_created",
        )

        signals.post_save.connect(
            handlers.process_invoice_item,
            sender=invoices_models.InvoiceItem,
            dispatch_uid="waldur_mastermind.billing.process_invoice_item",
        )

        contributions.register(
            structure_serializers.ProjectSerializer, PROJECT_PRICE_ESTIMATE
        )

        contributions.register(
            structure_serializers.CustomerSerializer, CUSTOMER_PRICE_ESTIMATE
        )
        contributions.register(
            FinancialReportSerializer, invoices_serializers.CUSTOMER_PAYMENT_PROFILES
        )

        contributions.register(
            policy_serializers.ProjectEstimatedCostPolicySerializer,
            billing_serializers.PROJECT_POLICY_PRICE_ESTIMATE,
        )
        contributions.register(
            policy_serializers.CustomerEstimatedCostPolicySerializer,
            billing_serializers.CUSTOMER_POLICY_PRICE_ESTIMATE,
        )
        contributions.register(
            resources_provider_consumer_serializers.MarketplaceProviderCustomerSerializer,
            billing_serializers.PROVIDER_CUSTOMER_PRICE_ESTIMATE,
        )
        contributions.register(
            resources_provider_consumer_serializers.MarketplaceProviderCustomerProjectSerializer,
            billing_serializers.PROVIDER_PROJECT_PRICE_ESTIMATE,
        )
        contributions.register(
            catalog_serializers.ProviderOfferingSerializer,
            billing_serializers.OFFERING_PRICE_ESTIMATE,
        )

        filter_contributions.register(
            structure_filters.ProjectFilter,
            billing_filters.PROJECT_ESTIMATED_COST_ORDERING,
        )
