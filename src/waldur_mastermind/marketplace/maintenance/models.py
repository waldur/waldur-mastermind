from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.logging.mixins import LoggableMixin
from waldur_mastermind.marketplace.enums import (
    ImpactLevel,
    MaintenanceState,
    MaintenanceTimingBucket,
    MaintenanceType,
)

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class OwnOfferingsMixin:
    """For an announcement or a template of one."""

    if TYPE_CHECKING:
        affected_offerings: RelatedManager[Any]
        service_provider: Any

    @property
    def own_affected_offerings(self) -> list:
        """The links to offerings of its provider, which it speaks for. One to
        another provider's is left from before that offering moved."""
        return [
            link
            for link in self.affected_offerings.all()
            if link.offering.customer_id == self.service_provider.customer_id
        ]

    def remove_foreign_links(self) -> None:
        self.affected_offerings.exclude(
            offering__customer=self.service_provider.customer
        ).delete()


class MaintenanceAnnouncement(
    OwnOfferingsMixin,
    core_models.UuidMixin,
    core_models.NameMixin,
    TimeStampedModel,
    LoggableMixin,
    core_models.BackendMixin,
):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        affected_offerings: RelatedManager["MaintenanceAnnouncementOffering"]

    message = models.CharField(_("message"), max_length=2000, blank=True)
    internal_notes = models.CharField(_("internal notes"), max_length=2000, blank=True)
    maintenance_type = models.PositiveSmallIntegerField(
        choices=MaintenanceType.choices,
        default=MaintenanceType.SCHEDULED,
        help_text=_("Type of maintenance being performed"),
    )

    state = FSMIntegerField(
        default=MaintenanceState.DRAFT, choices=MaintenanceState.choices
    )

    scheduled_start = models.DateTimeField(
        help_text=_("When the maintenance is scheduled to begin")
    )
    scheduled_end = models.DateTimeField(
        help_text=_("When the maintenance is scheduled to complete")
    )
    actual_start = models.DateTimeField(
        null=True, blank=True, help_text=_("When the maintenance actually began")
    )
    actual_end = models.DateTimeField(
        null=True, blank=True, help_text=_("When the maintenance actually completed")
    )

    service_provider = models.ForeignKey(
        "marketplace.ServiceProvider",
        on_delete=models.CASCADE,
        related_name="maintenance_announcements",
        help_text=_("Service provider announcing the maintenance"),
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_maintenance_announcements",
    )

    external_reference_url = models.URLField(
        blank=True, help_text="Optional reference to an external maintenance tracker"
    )
    admin_announcement = models.OneToOneField(
        "notifications.AdminAnnouncement",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="maintenance_announcement",
        help_text="Associated admin announcement for this maintenance",
    )
    tracker = FieldTracker()

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Maintenance announcement")
        verbose_name_plural = _("Maintenance announcements")
        ordering = ["-scheduled_start", "id"]

    class Permissions:
        customer_path = "service_provider__customer"

    # Start/end deviations within this window count as on-time (see timing_bucket).
    TIMING_TOLERANCE = timedelta(minutes=15)

    @property
    def overrun_minutes(self):
        """Minutes actual_end ran past scheduled_end (negative = finished early);
        None until the maintenance has completed."""
        if not self.actual_end:
            return None
        return round((self.actual_end - self.scheduled_end).total_seconds() / 60)

    @property
    def start_delta_minutes(self):
        """Minutes actual_start deviated from scheduled_start (negative = started
        early); None until the maintenance has started."""
        if not self.actual_start:
            return None
        return round((self.actual_start - self.scheduled_start).total_seconds() / 60)

    @property
    def timing_bucket(self):
        """Classify timing against TIMING_TOLERANCE.

        One of: pending / overrun / late_start / early / on_time.
        Precedence: pending > overrun > late_start > early > on_time.
        Uses raw timedelta comparison so it stays in sync with the DB-level
        timing_bucket filter.
        """
        if not self.actual_start:
            return MaintenanceTimingBucket.PENDING
        tol = self.TIMING_TOLERANCE
        if self.actual_end and (self.actual_end - self.scheduled_end) > tol:
            return MaintenanceTimingBucket.OVERRUN
        if (self.actual_start - self.scheduled_start) > tol:
            return MaintenanceTimingBucket.LATE_START
        if self.actual_end and (self.actual_end - self.scheduled_end) < -tol:
            return MaintenanceTimingBucket.EARLY
        return MaintenanceTimingBucket.ON_TIME

    @transition(
        field=state, source=MaintenanceState.DRAFT, target=MaintenanceState.SCHEDULED
    )
    def schedule(self):
        """Publish the maintenance announcement"""
        pass

    @transition(
        field=state, source=MaintenanceState.SCHEDULED, target=MaintenanceState.DRAFT
    )
    def unschedule(self):
        """Unpublish the maintenance announcement"""
        pass

    @transition(
        field=state,
        source=MaintenanceState.SCHEDULED,
        target=MaintenanceState.IN_PROGRESS,
    )
    def start_maintenance(self):
        """Mark maintenance as started"""
        if not self.actual_start:
            self.actual_start = timezone.now()

    @transition(
        field=state,
        source=MaintenanceState.IN_PROGRESS,
        target=MaintenanceState.COMPLETED,
    )
    def complete_maintenance(self):
        """Mark maintenance as completed"""
        if not self.actual_end:
            self.actual_end = timezone.now()

    @transition(
        field=state,
        source=[MaintenanceState.DRAFT, MaintenanceState.SCHEDULED],
        target=MaintenanceState.CANCELLED,
    )
    def cancel_maintenance(self):
        """Cancel the maintenance"""
        pass

    def get_log_fields(self):
        return (
            "uuid",
            "name",
            "maintenance_type",
            "state",
            "scheduled_start",
            "scheduled_end",
            "service_provider",
            "created_by",
        )

    def __str__(self):
        return f"{self.name} - {self.state}"


class MaintenanceAnnouncementOfferingQuerySet(models.QuerySet):
    def of_own_provider(self):
        """Leave out links to offerings of another provider: an announcement
        speaks only for its own. The offering may have moved since."""
        return self.filter(
            offering__customer=models.F("maintenance__service_provider__customer")
        )


class MaintenanceAnnouncementOffering(core_models.UuidMixin, TimeStampedModel):
    objects = cast(
        "MaintenanceAnnouncementOfferingQuerySet",
        MaintenanceAnnouncementOfferingQuerySet.as_manager(),
    )

    maintenance = models.ForeignKey(
        MaintenanceAnnouncement,
        on_delete=models.CASCADE,
        related_name="affected_offerings",
    )
    offering = models.ForeignKey(
        "marketplace.Offering",
        on_delete=models.CASCADE,
        related_name="maintenance_announcements",
    )
    impact_level = models.PositiveSmallIntegerField(
        choices=ImpactLevel.choices,
        default=ImpactLevel.DEGRADED_PERFORMANCE,
        help_text=_("Expected impact on this offering"),
    )
    impact_description = models.TextField(
        blank=True,
        help_text=_("Specific description of how this offering will be affected"),
    )
    affected_partitions = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "Partitions of the offering's cluster the maintenance takes down; "
            "empty means all of them. A site agent reserves only these "
            "for a partial outage."
        ),
    )

    class Meta:
        app_label = "marketplace"
        unique_together = ("maintenance", "offering")
        verbose_name = _("Maintenance affected offering")
        verbose_name_plural = _("Maintenance affected offerings")

    class Permissions:
        customer_path = "maintenance__service_provider__customer"

    def __str__(self):
        return f"{self.maintenance.name} affects {self.offering.name}"


class MaintenanceAnnouncementTemplate(
    OwnOfferingsMixin, core_models.UuidMixin, core_models.NameMixin, TimeStampedModel
):
    message = models.CharField(_("message"), max_length=2000, blank=True)
    maintenance_type = models.PositiveSmallIntegerField(
        choices=MaintenanceType.choices,
        default=MaintenanceType.SCHEDULED,
        help_text=_("Type of maintenance being performed"),
    )

    service_provider = models.ForeignKey(
        "marketplace.ServiceProvider",
        on_delete=models.CASCADE,
        related_name="+",
        help_text=_("Service provider announcing the maintenance"),
    )

    tracker = FieldTracker()

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Maintenance announcement")
        verbose_name_plural = _("Maintenance announcements")
        ordering = ["-created", "id"]

    class Permissions:
        customer_path = "service_provider__customer"

    def __str__(self):
        return f"{self.name} - {self.get_maintenance_type_display()}"


class MaintenanceAnnouncementOfferingTemplate(core_models.UuidMixin, TimeStampedModel):
    maintenance_template = models.ForeignKey(
        MaintenanceAnnouncementTemplate,
        on_delete=models.CASCADE,
        related_name="affected_offerings",
    )
    offering = models.ForeignKey(
        "marketplace.Offering", on_delete=models.CASCADE, related_name="+"
    )
    impact_level = models.PositiveSmallIntegerField(
        choices=ImpactLevel.choices,
        default=ImpactLevel.DEGRADED_PERFORMANCE,
        help_text=_("Expected impact on this offering"),
    )
    impact_description = models.TextField(
        blank=True,
        help_text=_("Specific description of how this offering will be affected"),
    )

    class Meta:
        app_label = "marketplace"
        unique_together = ("maintenance_template", "offering")
        verbose_name = _("Maintenance affected offering")
        verbose_name_plural = _("Maintenance affected offerings")

    class Permissions:
        customer_path = "maintenance_template__service_provider__customer"

    def __str__(self):
        return f"{self.maintenance_template.name} affects {self.offering.name}"
