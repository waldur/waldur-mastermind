from django.apps import AppConfig
from django.db.models import signals

from waldur_core.configuration.signals import setting_updated


class InvoiceConfig(AppConfig):
    name = "waldur_mastermind.invoices"
    verbose_name = "Invoices"

    def ready(self):
        from waldur_core.core import contributions
        from waldur_core.core import events as domain_events
        from waldur_core.structure import events as structure_events
        from waldur_core.structure import models as structure_models
        from waldur_core.structure import serializers as structure_serializers
        from waldur_mastermind.invoices import checks  # noqa: F401

        from . import handlers, models, serializers

        setting_updated.connect(
            handlers.refresh_vat_rates_when_enabled,
            dispatch_uid="waldur_mastermind.invoices.refresh_vat_rates_when_enabled",
        )

        signals.post_save.connect(
            handlers.notify_owners_about_invoice_emails_change,
            sender=structure_models.Customer,
            dispatch_uid="waldur_mastermind.invoices.notify_owners_about_invoice_emails_change",
        )

        signals.pre_save.connect(
            handlers.set_tax_percent_on_invoice_creation,
            sender=models.Invoice,
            dispatch_uid="waldur_mastermind.invoices.set_tax_percent_on_invoice_creation",
        )

        signals.post_save.connect(
            handlers.log_invoice_state_transition,
            sender=models.Invoice,
            dispatch_uid="waldur_mastermind.invoices.log_invoice_state_transition",
        )

        signals.post_save.connect(
            handlers.accrue_affiliate_fees_when_invoice_is_finalized,
            sender=models.Invoice,
            dispatch_uid="waldur_mastermind.invoices.accrue_affiliate_fees_when_invoice_is_finalized",
        )

        signals.post_save.connect(
            handlers.set_project_name_on_invoice_item_creation,
            sender=models.InvoiceItem,
            dispatch_uid="waldur_mastermind.invoices.set_project_name_on_invoice_item_creation",
        )

        signals.post_save.connect(
            handlers.update_cache_when_invoice_item_is_updated,
            sender=models.InvoiceItem,
            dispatch_uid="waldur_mastermind.invoices.update_cache_when_invoice_item_is_updated_%s",
        )

        signals.post_delete.connect(
            handlers.update_cache_when_invoice_item_is_deleted,
            sender=models.InvoiceItem,
            dispatch_uid="waldur_mastermind.invoices.update_cache_when_invoice_item_is_deleted",
        )

        signals.post_save.connect(
            handlers.update_invoice_item_on_project_name_update,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.invoices.update_invoice_item_on_project_name_update",
        )

        domain_events.subscribe_in_transaction(
            structure_events.ProjectMoved,
            handlers.projects_customer_has_been_changed,
            dispatch_uid="waldur_mastermind.invoices.projects_customer_has_been_changed",
        )

        signals.post_save.connect(
            handlers.create_carried_over_usage_if_invoice_has_been_created,
            sender=models.Invoice,
            dispatch_uid="waldur_mastermind.invoices.create_carried_over_usage_if_invoice_has_been_created",
        )

        signals.post_save.connect(
            handlers.log_credit,
            sender=models.CustomerCredit,
            dispatch_uid="waldur_mastermind.invoices.log_credit",
        )

        signals.post_save.connect(
            handlers.record_credit_transaction,
            sender=models.CustomerCredit,
            dispatch_uid="waldur_mastermind.invoices.record_credit_transaction",
        )

        signals.post_save.connect(
            handlers.record_credit_transaction,
            sender=models.ProjectCredit,
            dispatch_uid="waldur_mastermind.invoices.record_project_credit_transaction",
        )

        signals.post_save.connect(
            handlers.log_affiliate,
            sender=models.CustomerAffiliate,
            dispatch_uid="waldur_mastermind.invoices.log_affiliate",
        )

        signals.pre_delete.connect(
            handlers.delete_project_credits_with_customer_credit,
            sender=models.CustomerCredit,
            dispatch_uid="waldur_mastermind.invoices.delete_project_credits_with_customer_credit",
        )

        signals.post_save.connect(
            handlers.log_project_credit,
            sender=models.ProjectCredit,
            dispatch_uid="waldur_mastermind.invoices.log_project_credit",
        )

        signals.post_save.connect(
            handlers.log_invoice_item_save,
            sender=models.InvoiceItem,
            dispatch_uid="waldur_mastermind.invoices.log_invoice_item_save",
        )

        signals.post_delete.connect(
            handlers.log_invoice_item_delete,
            sender=models.InvoiceItem,
            dispatch_uid="waldur_mastermind.invoices.log_invoice_item_delete",
        )

        signals.pre_delete.connect(
            handlers.refund_project_credit_on_project_removal,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.invoices.refund_project_credit_on_project_removal",
        )

        from waldur_core.core.handlers import create_initial_revision

        signals.post_save.connect(
            create_initial_revision,
            sender=models.Invoice,
            dispatch_uid="waldur_mastermind.invoices.create_initial_revision_Invoice",
        )

        from waldur_core.permissions.pat_filtering import register_pat_filter
        from waldur_core.structure import hooks as structure_hooks
        from waldur_mastermind.marketplace.resources import events as resource_events
        from waldur_mastermind.marketplace.usage import models as usage_models

        from . import billing_usage, filters, marketplace_hooks, vat

        domain_events.subscribe_in_transaction(
            resource_events.ResourceLifecycleEvent,
            handlers.bill_resource_lifecycle_event,
            dispatch_uid="waldur_mastermind.invoices.bill_resource_lifecycle_event",
        )
        signals.post_save.connect(
            billing_usage.schedule_component_usage_billing,
            sender=usage_models.ComponentUsage,
            dispatch_uid="waldur_mastermind.marketplace.schedule_component_usage_billing",
        )

        register_pat_filter(models.CustomerCredit)(filters.pat_filter_customer_credits)
        register_pat_filter(models.ProjectCredit)(filters.pat_filter_project_credits)
        register_pat_filter(models.CreditTransaction)(
            filters.pat_filter_credit_transactions
        )

        structure_hooks.register_project_bulk_fetcher(
            field_name="project_credit",
            bulk_key="project_credits",
            default_factory=dict,
            fetcher=handlers.bulk_fetch_project_credits,
        )
        contributions.register(
            structure_serializers.CustomerSerializer,
            serializers.CUSTOMER_PAYMENT_PROFILES,
            serializers.CUSTOMER_CREDIT,
            serializers.CUSTOMER_AFFILIATE_LINKS,
        )
        structure_hooks.register_customer_vat_explainer(vat.explain_customer_vat)
        marketplace_hooks.register_marketplace_hooks()
