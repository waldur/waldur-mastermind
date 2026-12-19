import logging

from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.marketplace_openportal import PLUGIN_NAME
from waldur_openportal import events as openportal_events

logger = logging.getLogger(__name__)

COMPONENT_FIELDS = {
    "node_usage",
    "node_limit",
}


def update_component_quota(sender, instance, created=False, **kwargs):
    if created:
        return

    if not set(instance.tracker.changed()) & COMPONENT_FIELDS:
        return

    usage_utils.update_component_quota(instance, PLUGIN_NAME)


def create_offering_user_for_openportal_user(
    event: openportal_events.AssociationCreated,
):
    allocation, user = event.allocation, event.user
    logger.info(f"OpenPortal - creating offering user for user {user} in {allocation}")
    try:
        offering = catalog_models.Offering.objects.get(
            scope=allocation.service_settings
        )
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Skipping OpenPortal user synchronization because offering is not found. "
            "OpenPortal settings ID: %s",
            allocation.service_settings_id,
        )
        return

    # Through the shared creator so a provider-scoped offering gets a backed
    # account rather than one that stays unbacked until an adoption run.
    accounts_utils.create_offering_user(user, offering)


def drop_offering_user_for_openportal_user(event: openportal_events.AssociationDeleted):
    allocation, user = event.allocation, event.user
    logger.info(f"OpenPortal - dropping offering user for user {user} in {allocation}")
    try:
        offering = catalog_models.Offering.objects.get(
            scope=allocation.service_settings
        )
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Skipping OpenPortal user synchronization because offering is not found. "
            "OpenPortal settings ID: %s",
            allocation.service_settings_id,
        )
        return

    accounts_models.OfferingUser.objects.filter(offering=offering, user=user).delete()


def sync_component_user_usage_when_allocation_user_usage_is_submitted(
    sender, instance, **kwargs
):
    usage_utils.sync_component_user_usage(instance, PLUGIN_NAME)
