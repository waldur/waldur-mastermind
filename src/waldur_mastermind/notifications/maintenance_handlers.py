"""Signal handlers bridging marketplace MaintenanceAnnouncement to AdminAnnouncement."""

import datetime
import logging
from operator import attrgetter
from typing import TYPE_CHECKING, Any, cast

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.marketplace.enums import MaintenanceState
from waldur_mastermind.notifications.maintenance_utils import (
    MaintenanceAnnouncementTemplate,
)
from waldur_mastermind.notifications.models import AdminAnnouncement
from waldur_mastermind.notifications.settings_groups import (
    MaintenanceAnnouncementSettings,
)

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.maintenance.models import (
        MaintenanceAnnouncement,
        MaintenanceAnnouncementOffering,
    )


logger = logging.getLogger(__name__)


def manage_maintenance_admin_announcements(sender, instance, created, **kwargs):
    """
    Manage AdminAnnouncement lifecycle based on MaintenanceAnnouncement state changes.

    Handles:
    - Creation when DRAFT → SCHEDULED
    - Cleanup when SCHEDULED → DRAFT (unschedule)
    - Cleanup when → CANCELLED
    - Refresh content/timing on SCHEDULED → IN_PROGRESS
    - Collapse window on IN_PROGRESS → COMPLETED
    - Update content when maintenance or affected offerings change
    """

    # Get previous state to detect transitions
    if not created and instance.tracker.has_changed("state"):
        old_state = instance.tracker.previous("state")
        new_state = instance.state

        # DRAFT → SCHEDULED: Create AdminAnnouncement
        if (
            old_state == MaintenanceState.DRAFT
            and new_state == MaintenanceState.SCHEDULED
        ):
            _create_maintenance_announcement(instance)

        # SCHEDULED → DRAFT: Remove AdminAnnouncement (unscheduled)
        elif (
            old_state == MaintenanceState.SCHEDULED
            and new_state == MaintenanceState.DRAFT
        ):
            _cleanup_maintenance_announcement(instance)

        # → CANCELLED: Remove AdminAnnouncement
        elif new_state == MaintenanceState.CANCELLED:
            _cleanup_maintenance_announcement(instance)

        # SCHEDULED → IN_PROGRESS: refresh content/window to use actual_start
        elif (
            old_state == MaintenanceState.SCHEDULED
            and new_state == MaintenanceState.IN_PROGRESS
            and _check_and_handle_missing_admin_announcement(instance)
        ):
            _update_maintenance_announcement_content(instance)

        # IN_PROGRESS → COMPLETED: collapse window to actual_end + buffer
        elif (
            old_state == MaintenanceState.IN_PROGRESS
            and new_state == MaintenanceState.COMPLETED
            and _check_and_handle_missing_admin_announcement(instance)
        ):
            _collapse_announcement_on_completion(instance)

    # Handle content/timing updates while maintenance is scheduled or in progress
    elif (
        not created
        and instance.state in (MaintenanceState.SCHEDULED, MaintenanceState.IN_PROGRESS)
        and _has_content_changes(instance)
        and _check_and_handle_missing_admin_announcement(instance)
    ):
        _update_maintenance_announcement_content(instance)


def _compute_announcement_window(maintenance):
    """Compute (active_from, active_to) for the announcement.

    Prefers actual_start/actual_end when set so an overrun or early finish is
    reflected. Honours the trailing buffer Constance setting so the banner
    stays visible briefly after completion.
    """
    maintenance_announcement_settings = MaintenanceAnnouncementSettings.load()
    notify_before_minutes = maintenance_announcement_settings.notify_before_minutes
    trailing_buffer_minutes = int(
        maintenance_announcement_settings.trailing_buffer_minutes
    )

    start_reference = maintenance.actual_start or maintenance.scheduled_start
    active_from = start_reference - datetime.timedelta(minutes=notify_before_minutes)

    effective_end = maintenance.actual_end or maintenance.scheduled_end
    # During an overrun the scheduled_end may be in the past; keep the banner
    # visible until now() + buffer so it doesn't disappear before the operator
    # patches scheduled_end.
    if (
        maintenance.state == MaintenanceState.IN_PROGRESS
        and not maintenance.actual_end
        and timezone.now() > effective_end
    ):
        effective_end = max(effective_end, timezone.now())
    active_to = effective_end + datetime.timedelta(minutes=trailing_buffer_minutes)

    return active_from, active_to


def _create_maintenance_announcement(maintenance):
    """Create AdminAnnouncement with rich markdown content."""

    # Delete any existing announcement first (defensive)
    if maintenance.admin_announcement:
        maintenance.admin_announcement.delete()

    # Generate content
    content = MaintenanceAnnouncementTemplate.generate_announcement_content(maintenance)
    announcement_type = MaintenanceAnnouncementTemplate.get_announcement_priority(
        maintenance
    )

    active_from, active_to = _compute_announcement_window(maintenance)

    # Create announcement
    admin_announcement = AdminAnnouncement.objects.create(
        description=content,
        type=announcement_type,
        active_from=active_from,
        active_to=active_to,
    )

    _update_admin_announcement_reference(maintenance, admin_announcement)


def _cleanup_maintenance_announcement(maintenance):
    """Remove associated AdminAnnouncement."""
    if maintenance.admin_announcement:
        maintenance.admin_announcement.delete()
        _update_admin_announcement_reference(maintenance, None)


def _update_maintenance_announcement_content(maintenance):
    """Update AdminAnnouncement content and window from current maintenance state."""

    if not maintenance.admin_announcement:
        return

    try:
        # Regenerate content
        content = MaintenanceAnnouncementTemplate.generate_announcement_content(
            maintenance
        )
        announcement_type = MaintenanceAnnouncementTemplate.get_announcement_priority(
            maintenance
        )

        active_from, active_to = _compute_announcement_window(maintenance)

        maintenance.admin_announcement.description = content
        maintenance.admin_announcement.type = announcement_type
        maintenance.admin_announcement.active_from = active_from
        maintenance.admin_announcement.active_to = active_to
        maintenance.admin_announcement.save()

    except AdminAnnouncement.DoesNotExist:
        # AdminAnnouncement was manually deleted
        _clear_admin_announcement_reference(maintenance)


def _collapse_announcement_on_completion(maintenance):
    """Recompute window on completion so the banner clears after the buffer."""
    _update_maintenance_announcement_content(maintenance)


def _has_content_changes(maintenance):
    """Check if maintenance has changes that affect announcement content or window."""
    content_fields = [
        "name",
        "message",
        "scheduled_start",
        "scheduled_end",
        "actual_start",
        "actual_end",
        "maintenance_type",
    ]
    return any(maintenance.tracker.has_changed(field) for field in content_fields)


def _update_admin_announcement_reference(maintenance, admin_announcement=None):
    """
    Update the AdminAnnouncement reference without triggering signals.

    Args:
        maintenance: MaintenanceAnnouncement instance
        admin_announcement: AdminAnnouncement instance or None to clear
    """
    # Update using direct SQL to avoid triggering signals and potential recursion
    maintenance.__class__.objects.filter(pk=maintenance.pk).update(
        admin_announcement=admin_announcement
    )
    maintenance.admin_announcement = admin_announcement


def _clear_admin_announcement_reference(maintenance, reason="was manually deleted"):
    """
    Clear the AdminAnnouncement reference from maintenance.

    Args:
        maintenance: MaintenanceAnnouncement instance
        reason: Reason for clearing (used in log message)
    """
    logger.warning(
        f"AdminAnnouncement for maintenance {maintenance.uuid} {reason}. "
        f"Clearing reference and not regenerating."
    )
    _update_admin_announcement_reference(maintenance, None)


def _check_and_handle_missing_admin_announcement(maintenance, action="update"):
    """
    Check if AdminAnnouncement still exists and handle if missing.

    Args:
        maintenance: MaintenanceAnnouncement instance
        action: Action being performed (used in log message)

    Returns:
        bool: True if AdminAnnouncement exists, False if it was cleared
    """
    if not maintenance.admin_announcement_id:
        return False

    if not AdminAnnouncement.objects.filter(
        id=maintenance.admin_announcement_id
    ).exists():
        reason_msg = (
            "was manually deleted. Not regenerating unless maintenance is updated"
        )
        _clear_admin_announcement_reference(maintenance, reason_msg)
        return False

    return True


def update_maintenance_announcement_on_offering_change(sender, instance, **kwargs):
    """Update AdminAnnouncement when affected offerings change."""

    maintenance = instance.maintenance
    if maintenance.state in (
        MaintenanceState.SCHEDULED,
        MaintenanceState.IN_PROGRESS,
    ) and _check_and_handle_missing_admin_announcement(maintenance, "offering_change"):
        _update_maintenance_announcement_content(maintenance)


def cleanup_admin_announcement_on_maintenance_deletion(sender, instance, **kwargs):
    """Ensure AdminAnnouncement is cleaned up when MaintenanceAnnouncement is deleted."""
    if instance.admin_announcement:
        try:
            instance.admin_announcement.delete()
        except (ObjectDoesNotExist, AdminAnnouncement.DoesNotExist):
            # AdminAnnouncement was already deleted - this is fine
            logger.debug(
                f"AdminAnnouncement for maintenance {instance.uuid} was already deleted"
            )
        except Exception as e:
            # Log other unexpected exceptions but don't break the deletion process
            logger.warning(
                f"Failed to delete AdminAnnouncement for maintenance {instance.uuid}: {e}"
            )


def load_announcement_maintenances(announcements, ctx):
    """The maintenance announcement behind each admin announcement, with its
    provider and affected offerings, in two queries."""
    # marketplace's models, reached through the relations rather than imported.
    maintenance_model = cast(
        "type[MaintenanceAnnouncement]",
        AdminAnnouncement._meta.get_field("maintenance_announcement").related_model,
    )
    links = maintenance_model._meta.get_field("affected_offerings").related_model
    return {
        maintenance.admin_announcement_id: maintenance
        for maintenance in maintenance_model.objects.filter(
            admin_announcement_id__in=[a.pk for a in announcements]
        )
        .select_related("service_provider__customer")
        .prefetch_related(
            Prefetch(
                "affected_offerings",
                cast("type[MaintenanceAnnouncementOffering]", links)
                .objects.of_own_provider()
                .select_related("offering"),
            )
        )
    }


def _affected_offerings(maintenance) -> list[dict[str, Any]]:
    return [
        {
            "uuid": str(affected.offering.uuid),
            "name": affected.offering.name,
            "impact_level": affected.impact_level,
            "impact_level_display": affected.get_impact_level_display(),
            "impact_description": affected.impact_description,
        }
        for affected in maintenance.affected_offerings.all()
    ]


def _maintenance_field(schema, get, default=None):
    # Values go out as the model holds them, as the getters returned them.
    return contributions.Projection(
        contributions.ValueField(schema=schema), get=get, default=default
    )


_STRING = serializers.CharField()
_DATETIME = serializers.DateTimeField()

# What an admin announcement made for a scheduled maintenance tells of it.
ANNOUNCEMENT_MAINTENANCE = contributions.Contribution(
    key="notifications.announcement_maintenance",
    load=load_announcement_maintenances,
    fields={
        "maintenance_uuid": _maintenance_field(_STRING, lambda m: str(m.uuid)),
        "maintenance_name": _maintenance_field(_STRING, attrgetter("name")),
        "maintenance_type": _maintenance_field(_STRING, attrgetter("maintenance_type")),
        "maintenance_state": _maintenance_field(_STRING, attrgetter("state")),
        "maintenance_scheduled_start": _maintenance_field(
            _DATETIME, attrgetter("scheduled_start")
        ),
        "maintenance_scheduled_end": _maintenance_field(
            _DATETIME, attrgetter("scheduled_end")
        ),
        "maintenance_service_provider": _maintenance_field(
            _STRING,
            lambda m: m.service_provider.customer.name if m.service_provider else None,
        ),
        "maintenance_affected_offerings": _maintenance_field(
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "uuid": {"type": "string", "format": "uuid"},
                        "name": {"type": "string"},
                        "impact_level": {"type": "string"},
                        "impact_level_display": {"type": "string"},
                        "impact_description": {"type": "string"},
                    },
                },
            },
            _affected_offerings,
            default=[],
        ),
        "maintenance_external_reference_url": _maintenance_field(
            _STRING, attrgetter("external_reference_url")
        ),
    },
)
