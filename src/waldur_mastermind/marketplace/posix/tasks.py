import logging

from celery import shared_task

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.task_names import task_name

from . import project_groups

logger = logging.getLogger(__name__)


@shared_task(name=task_name("backfill_provider_project_groups"))
def backfill_provider_project_groups(service_provider_uuid):
    """Create the POSIX project groups of projects already using a provider."""
    provider = catalog_models.ServiceProvider.objects.filter(
        uuid=service_provider_uuid
    ).first()
    if provider is None or not provider.project_groups_enabled:
        return
    rows = project_groups.backfill(provider)
    logger.info("Backfilled %s POSIX project group(s) for %s.", len(rows), provider)
