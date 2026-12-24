import logging

from django.db.models import Q

from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_mastermind.promotions import models
from waldur_mastermind.promotions.models import Campaign

logger = logging.getLogger(__name__)


def apply_campaign_to_pending_invoices(
    sender, instance: Campaign, created=False, **kwargs
):
    """Apply campaign discounts to pending invoices and create discounted resources."""
    from waldur_mastermind.invoices import models as invoices_models
    from waldur_mastermind.marketplace.resources import models as resources_models

    campaign = instance

    if created:
        return

    if not campaign.tracker.has_changed("state"):
        return

    if campaign.state != models.Campaign.States.ACTIVE:
        return

    if not campaign.auto_apply:
        return

    #  check if there are resources that match the campaign.
    #  If there are, then we create object of DiscountedResource
    for resource in resources_models.Resource.objects.filter(
        state=ResourceStates.OK,
    ):
        if campaign.check_resource_on_conditions_of_campaign(resource):
            models.DiscountedResource.objects.create(
                campaign=campaign,
                resource=resource,
            )

    # We discount the price if the campaign has already started,
    # otherwise we only create an object of the DiscountedResource model,
    # and the discount will be created when the invoice is created.
    for invoice_item in invoices_models.InvoiceItem.objects.filter(
        invoice__state__in=invoices_models.Invoice.States.MUTABLE_STATES,
        invoice__year=campaign.start_date.year,
        invoice__month=campaign.start_date.month,
        # Imported items have no resource, and items outlive a deleted one.
        resource__isnull=False,
    ):
        resource = invoice_item.resource

        if campaign.check_resource_on_conditions_of_campaign(resource):
            unit_price = invoice_item.details.get("unit_price", invoice_item.unit_price)
            discount_price = campaign.get_discount_price(unit_price)

            if discount_price < invoice_item.unit_price:
                if (
                    invoice_item.invoice.year == campaign.start_date.year
                    and invoice_item.invoice.month == campaign.start_date.month
                ):
                    invoice_item.unit_price = discount_price
                    invoice_item.details["campaign_uuid"] = campaign.uuid.hex
                    invoice_item.details["unit_price"] = float(unit_price)
                    invoice_item.save()


def create_discounted_resource_on_activation(instance: Resource):
    """
    Signal handler to check for and apply campaign discounts when a resource
    becomes active.
    """
    order = instance.creation_order
    if not order:
        return

    coupon_code = order.attributes.get("coupon", "")

    # Find all active campaigns that could potentially apply
    applicable_campaigns = models.Campaign.objects.filter(
        state=models.Campaign.States.ACTIVE,
        start_date__lte=instance.created,
        end_date__gte=instance.created,
    ).filter(Q(coupon__isnull=True) | Q(coupon="") | Q(coupon=coupon_code))

    for campaign in applicable_campaigns:
        if campaign.check_resource_on_conditions_of_campaign(instance):
            discounted_resource, created = (
                models.DiscountedResource.objects.get_or_create(
                    campaign=campaign,
                    resource=instance,
                )
            )
            if created:
                logger.info(
                    f"Resource {instance.uuid} has been linked to campaign '{campaign.name}'."
                )


def count_active_campaigns(service_provider, today) -> int:
    """Count active campaigns for ``service_provider`` covering ``today``."""
    return models.Campaign.objects.filter(
        service_provider=service_provider,
        state=models.Campaign.States.ACTIVE,
        start_date__lte=today,
        end_date__gte=today,
    ).count()
