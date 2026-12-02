import logging

from celery import shared_task
from django.utils import timezone
from django_fsm import TransitionNotAllowed

from waldur_mastermind.marketplace.enums import MaintenanceState
from waldur_mastermind.marketplace.task_names import task_name

from . import models

logger = logging.getLogger(__name__)


@shared_task(name=task_name("process_maintenance_announcement_transitions"))
def process_maintenance_announcement_transitions():
    """Advance scheduled maintenance announcements based on their time window.

    Auto-starts scheduled announcements once their start time has passed and
    auto-completes in-progress announcements once their end time has passed.
    Mirrors the manual start/complete actions so the AdminAnnouncement banner is
    refreshed by the existing post_save handler.
    """
    now = timezone.now()

    # .order_by() clears the model's default ordering; row order is irrelevant.
    to_start = models.MaintenanceAnnouncement.objects.filter(
        state=MaintenanceState.SCHEDULED, scheduled_start__lte=now
    ).order_by()
    for maintenance in to_start:
        try:
            # Use the scheduled time, not now(): the task may run late or catch
            # up after downtime, where now() would misrepresent the window.
            maintenance.actual_start = maintenance.scheduled_start
            maintenance.start_maintenance()
            maintenance.save(update_fields=["state", "actual_start", "modified"])
            logger.info(
                "Auto-started maintenance announcement %s (%s).",
                maintenance.uuid,
                maintenance.name,
            )
        except TransitionNotAllowed:
            # Benign race with a concurrent run or manual action; already moved on.
            logger.debug(
                "Skipping auto-start of maintenance announcement %s: no longer schedulable.",
                maintenance.uuid,
            )
        except Exception:
            logger.exception(
                "Failed to auto-start maintenance announcement %s.", maintenance.uuid
            )

    to_complete = models.MaintenanceAnnouncement.objects.filter(
        state=MaintenanceState.IN_PROGRESS, scheduled_end__lte=now
    ).order_by()
    for maintenance in to_complete:
        try:
            maintenance.actual_end = maintenance.scheduled_end
            maintenance.complete_maintenance()
            maintenance.save(update_fields=["state", "actual_end", "modified"])
            logger.info(
                "Auto-completed maintenance announcement %s (%s).",
                maintenance.uuid,
                maintenance.name,
            )
        except TransitionNotAllowed:
            logger.debug(
                "Skipping auto-complete of maintenance announcement %s: no longer in progress.",
                maintenance.uuid,
            )
        except Exception:
            logger.exception(
                "Failed to auto-complete maintenance announcement %s.", maintenance.uuid
            )
