import datetime
from typing import TYPE_CHECKING, cast

from django.db.models import (
    Avg,
    Count,
    DurationField,
    ExpressionWrapper,
    F,
    Prefetch,
    Q,
    QuerySet,
)
from django.db.models.functions import TruncDate
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import exceptions as rf_exceptions
from rest_framework import permissions as rf_permissions
from rest_framework import status
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.structure import filters as structure_filters
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.enums import (
    ImpactLevel,
    MaintenanceState,
    MaintenanceType,
)
from waldur_mastermind.marketplace.maintenance import (
    permissions as maintenance_permissions,
)
from waldur_mastermind.marketplace.shared.public_access import PublicViewsetMixin

from . import filters, models, reservations, serializers


def with_announcement_serialization_hints(queryset):
    """Preload the provider and the affected offerings of every announcement."""
    return queryset.select_related("service_provider__customer").prefetch_related(
        Prefetch(
            "affected_offerings",
            models.MaintenanceAnnouncementOffering.objects.of_own_provider().select_related(
                "offering"
            ),
        )
    )


@extend_schema_view(
    list=extend_schema(
        summary="List maintenance announcements",
        description="Returns a paginated list of maintenance announcements.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a maintenance announcement",
        description="Returns the details of a specific maintenance announcement.",
    ),
    create=extend_schema(
        summary="Create a maintenance announcement",
        description="Creates a new maintenance announcement in the 'Draft' state.",
    ),
    update=extend_schema(
        summary="Update a maintenance announcement",
        description="Updates an existing maintenance announcement.",
    ),
    partial_update=extend_schema(
        summary="Partially update a maintenance announcement",
        description="Partially updates an existing maintenance announcement.",
    ),
    destroy=extend_schema(
        summary="Delete a maintenance announcement",
        description="Deletes a maintenance announcement.",
    ),
)
class MaintenanceAnnouncementViewSet(core_views.ActionsViewSet):
    lookup_field = "uuid"
    queryset = models.MaintenanceAnnouncement.objects.all().order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = filters.MaintenanceAnnouncementFilter
    serializer_class = serializers.MaintenanceAnnouncementSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in ("list", "retrieve"):
            queryset = with_announcement_serialization_hints(queryset)
        return queryset

    create_permissions = [
        maintenance_permissions.check_maintenance_announcement_create_permissions
    ]
    update_permissions = partial_update_permissions = destroy_permissions = (
        schedule_permissions
    ) = unschedule_permissions = start_maintenance_permissions = (
        complete_maintenance_permissions
    ) = cancel_maintenance_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
            ["service_provider.customer", "service_provider"],
        )
    ]

    # Read actions that list the announcements as list does.
    access_filtered_actions = ("maintenance_stats",)
    update_validators = partial_update_validators = [
        core_validators.StateValidator(
            MaintenanceState.DRAFT,
            MaintenanceState.SCHEDULED,
            MaintenanceState.IN_PROGRESS,
            state_enum=MaintenanceState,
        )
    ]

    schedule_validators = [
        core_validators.StateValidator(
            MaintenanceState.DRAFT, state_enum=MaintenanceState
        )
    ]

    @extend_schema(
        summary="Schedule/publish the maintenance announcement",
        description="Transitions a 'Draft' maintenance announcement to the 'Scheduled' state, making it publicly visible.",
        request=None,
        responses={200: serializers.MaintenanceActionResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def schedule(self, request, uuid=None):
        maintenance: models.MaintenanceAnnouncement = self.get_object()

        maintenance.schedule()
        maintenance.save()
        return Response(
            {"detail": "Maintenance announcement has been scheduled"},
            status=status.HTTP_200_OK,
        )

    unschedule_validators = [
        core_validators.StateValidator(
            MaintenanceState.SCHEDULED, state_enum=MaintenanceState
        )
    ]

    @extend_schema(
        summary="Unschedule/unpublish the maintenance announcement",
        description="Transitions a 'Scheduled' maintenance announcement back to the 'Draft' state, hiding it from public view.",
        request=None,
        responses={200: serializers.MaintenanceActionResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def unschedule(self, request, uuid=None):
        maintenance: models.MaintenanceAnnouncement = self.get_object()

        maintenance.unschedule()
        maintenance.save()
        return Response(
            {"detail": "Maintenance announcement has been unscheduled"},
            status=status.HTTP_200_OK,
        )

    start_maintenance_validators = [
        core_validators.StateValidator(
            MaintenanceState.SCHEDULED, state_enum=MaintenanceState
        )
    ]

    @extend_schema(
        summary="Start the maintenance announcement",
        description="Transitions a 'Scheduled' maintenance announcement to 'In progress', indicating that the maintenance work has begun.",
        request=None,
        responses={200: serializers.MaintenanceActionResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def start_maintenance(self, request, uuid=None):
        maintenance: models.MaintenanceAnnouncement = self.get_object()

        maintenance.start_maintenance()
        maintenance.save()
        return Response(
            {"detail": "Maintenance announcement has been started"},
            status=status.HTTP_200_OK,
        )

    complete_maintenance_validators = [
        core_validators.StateValidator(
            MaintenanceState.IN_PROGRESS, state_enum=MaintenanceState
        )
    ]

    @extend_schema(
        summary="Complete the maintenance announcement",
        description="Transitions an 'In progress' maintenance announcement to 'Completed', indicating that the maintenance work has finished.",
        request=None,
        responses={200: serializers.MaintenanceActionResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def complete_maintenance(self, request, uuid=None):
        maintenance: models.MaintenanceAnnouncement = self.get_object()

        maintenance.complete_maintenance()
        maintenance.save()
        return Response(
            {"detail": "Maintenance announcement has been completed"},
            status=status.HTTP_200_OK,
        )

    cancel_maintenance_validators = [
        core_validators.StateValidator(
            MaintenanceState.DRAFT,
            MaintenanceState.SCHEDULED,
            state_enum=MaintenanceState,
        )
    ]

    @extend_schema(
        summary="Cancel the maintenance announcement",
        description="Transitions a 'Draft' or 'Scheduled' maintenance announcement to 'Cancelled'.",
        request=None,
        responses={200: serializers.MaintenanceActionResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def cancel_maintenance(self, request, uuid=None):
        maintenance: models.MaintenanceAnnouncement = self.get_object()

        maintenance.cancel_maintenance()
        maintenance.save()
        return Response(
            {"detail": "Maintenance announcement has been cancelled"},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Get maintenance announcement statistics",
        description="Returns comprehensive statistics for maintenance announcements including counts by state, type, impact level, and daily breakdown.",
        parameters=[
            OpenApiParameter(
                name="start",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Start date in YYYY-MM-DD format. Defaults to 90 days ago.",
            ),
            OpenApiParameter(
                name="end",
                type=str,
                location=OpenApiParameter.QUERY,
                description="End date in YYYY-MM-DD format. Defaults to 30 days in the future.",
            ),
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by service provider UUID.",
            ),
        ],
        responses=serializers.MaintenanceStatsResponseSerializer,
    )
    @action(detail=False, methods=["get"])
    def maintenance_stats(self, request, *args, **kwargs):
        """Return comprehensive maintenance statistics for reporting dashboards."""

        # Parse date parameters
        start_str = request.query_params.get("start")
        end_str = request.query_params.get("end")

        if start_str:
            try:
                start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
            except ValueError:
                raise rf_exceptions.ValidationError(
                    "start must be in YYYY-MM-DD format"
                )
        else:
            start_date = (timezone.now() - datetime.timedelta(days=90)).date()

        if end_str:
            try:
                end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()
            except ValueError:
                raise rf_exceptions.ValidationError("end must be in YYYY-MM-DD format")
        else:
            end_date = (timezone.now() + datetime.timedelta(days=30)).date()

        # Build base queryset with role-based filtering applied
        # GenericRoleFilter ensures users only see announcements they have access to:
        # - Staff: all announcements
        # - Service provider owners/managers: their provider's announcements
        # - Project members: announcements affecting offerings they consume
        queryset = cast(
            "QuerySet[models.MaintenanceAnnouncement]",
            self.filter_queryset(self.get_queryset()),
        ).filter(
            scheduled_start__date__gte=start_date,
            scheduled_end__date__lte=end_date,
        )

        # Apply optional provider filter
        provider_uuid = request.query_params.get("provider_uuid")
        if provider_uuid:
            queryset = queryset.filter(service_provider__uuid=provider_uuid)

        # Calculate summary stats
        total = queryset.count()

        # Count currently active (in progress)
        active_count = queryset.filter(state=MaintenanceState.IN_PROGRESS).count()

        # Count scheduled (upcoming)
        scheduled_count = queryset.filter(state=MaintenanceState.SCHEDULED).count()

        # Calculate average duration (for completed maintenances with actual times)
        completed_with_times = queryset.filter(
            state=MaintenanceState.COMPLETED,
            actual_start__isnull=False,
            actual_end__isnull=False,
        )
        avg_duration_hours = None
        if completed_with_times.exists():
            durations = []
            for m in completed_with_times:
                # The query leaves out those without actual times.
                actual_start = cast(datetime.datetime, m.actual_start)
                actual_end = cast(datetime.datetime, m.actual_end)
                duration = (actual_end - actual_start).total_seconds() / 3600
                durations.append(duration)
            if durations:
                avg_duration_hours = sum(durations) / len(durations)

        # On-time completion rate (completed within scheduled window)
        completed_count = queryset.filter(state=MaintenanceState.COMPLETED).count()
        on_time_count = queryset.filter(
            state=MaintenanceState.COMPLETED,
            actual_end__isnull=False,
            actual_end__lte=F("scheduled_end"),
        ).count()
        on_time_rate = (
            (on_time_count / completed_count * 100) if completed_count > 0 else None
        )

        # On-time rate within a 15-minute tolerance (fraction 0-1): completed
        # maintenances that finished no later than 15 min past scheduled_end.
        completed_within_15min = queryset.filter(
            state=MaintenanceState.COMPLETED,
            actual_end__isnull=False,
            actual_end__lte=F("scheduled_end")
            + models.MaintenanceAnnouncement.TIMING_TOLERANCE,
        ).count()
        on_time_rate_15min = (
            completed_within_15min / completed_count if completed_count > 0 else None
        )

        # Mean overrun (hours) across completed maintenances that ran over.
        overrun_agg = queryset.filter(
            state=MaintenanceState.COMPLETED,
            actual_end__isnull=False,
            actual_end__gt=F("scheduled_end"),
        ).aggregate(
            avg=Avg(
                ExpressionWrapper(
                    F("actual_end") - F("scheduled_end"),
                    output_field=DurationField(),
                )
            )
        )
        avg_overrun = overrun_agg["avg"]
        avg_overrun_hours = avg_overrun.total_seconds() / 3600 if avg_overrun else None

        emergency_count = queryset.filter(
            maintenance_type=MaintenanceType.EMERGENCY
        ).count()

        # State counts
        state_counts_raw = dict(
            queryset.values("state")
            .annotate(count=Count("id"))
            .values_list("state", "count")
        )
        state_int_to_label = dict(MaintenanceState.choices)
        state_counts = {
            state_int_to_label.get(state, str(state)): count
            for state, count in state_counts_raw.items()
        }

        # Type counts
        type_counts_raw = dict(
            queryset.values("maintenance_type")
            .annotate(count=Count("id"))
            .values_list("maintenance_type", "count")
        )
        type_int_to_label = dict(MaintenanceType.choices)
        type_counts = {
            type_int_to_label.get(t, str(t)): count
            for t, count in type_counts_raw.items()
        }

        # Impact level counts (max impact per announcement)
        # We need to get the max impact level from affected offerings
        impact_counts = {label: 0 for _, label in ImpactLevel.choices}
        for announcement in with_announcement_serialization_hints(queryset):
            max_impact = ImpactLevel.NO_IMPACT
            for offering in announcement.affected_offerings.all():
                if offering.impact_level and offering.impact_level > max_impact:
                    max_impact = offering.impact_level
            impact_label = dict(ImpactLevel.choices).get(
                max_impact, ImpactLevel.NO_IMPACT.label
            )
            impact_counts[impact_label] = impact_counts.get(impact_label, 0) + 1

        # Daily breakdown
        daily_stats = list(
            queryset.annotate(date=TruncDate("scheduled_start"))
            .values("date")
            .annotate(count=Count("id"))
            .order_by("date")
        )

        # Daily state breakdown
        daily_state_counts = {}
        state_by_day = (
            queryset.annotate(date=TruncDate("scheduled_start"))
            .values("date", "state")
            .annotate(count=Count("id"))
        )
        for row in state_by_day:
            date_str = row["date"].isoformat()
            if date_str not in daily_state_counts:
                daily_state_counts[date_str] = {}
            state_label = state_int_to_label.get(row["state"], str(row["state"]))
            daily_state_counts[date_str][state_label] = row["count"]

        # Combine daily data
        daily_data = []
        for row in daily_stats:
            date_str = row["date"].isoformat()
            daily_data.append(
                {
                    "date": row["date"],
                    "count": row["count"],
                    "by_state": daily_state_counts.get(date_str, {}),
                }
            )

        # Provider breakdown
        providers = list(
            queryset.values(
                "service_provider__uuid",
                "service_provider__customer__name",
            )
            .annotate(
                total=Count("id"),
                active=Count("id", filter=Q(state=MaintenanceState.IN_PROGRESS)),
                scheduled=Count("id", filter=Q(state=MaintenanceState.SCHEDULED)),
                completed=Count("id", filter=Q(state=MaintenanceState.COMPLETED)),
            )
            .order_by("-total")
        )

        result = {
            "summary": {
                "total": total,
                "active": active_count,
                "scheduled": scheduled_count,
                "completed": completed_count,
                "average_duration_hours": avg_duration_hours,
                "on_time_completion_rate": on_time_rate,
                "on_time_rate_15min": on_time_rate_15min,
                "avg_overrun_hours": avg_overrun_hours,
                "emergency_count": emergency_count,
            },
            "by_state": state_counts,
            "by_type": type_counts,
            "by_impact_level": impact_counts,
            "daily": daily_data,
            "providers": [
                {
                    "uuid": str(p["service_provider__uuid"]),
                    "name": p["service_provider__customer__name"],
                    "total": p["total"],
                    "active": p["active"],
                    "scheduled": p["scheduled"],
                    "completed": p["completed"],
                }
                for p in providers
                if p["service_provider__uuid"]
            ],
        }

        serializer = serializers.MaintenanceStatsResponseSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        summary="List affected offerings for maintenance",
        description="Returns a paginated list of offerings affected by maintenance announcements.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an affected offering link",
        description="Returns the details of a specific link between a maintenance announcement and an offering, including the impact level and description.",
    ),
    create=extend_schema(
        summary="Link an offering to a maintenance announcement",
        description="Creates a new association between an offering and a maintenance announcement, specifying the expected impact.",
    ),
    update=extend_schema(
        summary="Update an affected offering link",
        description="Updates the impact level or description for an offering linked to a maintenance announcement.",
    ),
    partial_update=extend_schema(
        summary="Partially update an affected offering link",
        description="Partially updates the impact level or description for an offering linked to a maintenance announcement.",
    ),
    destroy=extend_schema(
        summary="Unlink an offering from a maintenance announcement",
        description="Removes the association between an offering and a maintenance announcement.",
    ),
)
class MaintenanceAnnouncementOfferingViewSet(core_views.ActionsViewSet):
    """
    Manage the relationship between maintenance announcements and the specific offerings they affect.

    This viewset allows service providers to specify which of their offerings will be impacted
    by a maintenance event, and to describe the level and nature of that impact.
    """

    lookup_field = "uuid"
    queryset = models.MaintenanceAnnouncementOffering.objects.select_related(
        "maintenance", "offering"
    ).order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    serializer_class = serializers.MaintenanceAnnouncementOfferingSerializer

    create_permissions = [
        maintenance_permissions.check_maintenance_announcement_offering_create_permissions
    ]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
            [
                "maintenance.service_provider.customer",
                "maintenance.service_provider",
            ],
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List maintenance announcement templates",
        description="Returns a paginated list of reusable templates for maintenance announcements.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a maintenance announcement template",
        description="Returns the details of a specific maintenance announcement template.",
    ),
    create=extend_schema(
        summary="Create a maintenance announcement template",
        description="Creates a new reusable template for maintenance announcements, including a default message and type.",
    ),
    update=extend_schema(
        summary="Update a maintenance announcement template",
        description="Updates an existing maintenance announcement template.",
    ),
    partial_update=extend_schema(
        summary="Partially update a maintenance announcement template",
        description="Partially updates an existing maintenance announcement template.",
    ),
    destroy=extend_schema(
        summary="Delete a maintenance announcement template",
        description="Deletes a maintenance announcement template.",
    ),
)
class MaintenanceAnnouncementTemplateViewSet(core_views.ActionsViewSet):
    """
    Manage reusable templates for maintenance announcements.

    Templates allow service providers to quickly create new maintenance announcements
    by pre-filling common information, such as the message format and maintenance type.
    """

    lookup_field = "uuid"
    queryset = models.MaintenanceAnnouncementTemplate.objects.all().order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = filters.MaintenanceAnnouncementTemplateFilter
    serializer_class = serializers.MaintenanceAnnouncementTemplateSerializer

    create_permissions = [
        maintenance_permissions.check_maintenance_announcement_create_permissions
    ]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
            ["service_provider.customer", "service_provider"],
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List affected offering templates",
        description="Returns a paginated list of associations between maintenance announcement templates and offerings.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an affected offering template link",
        description="Returns the details of a specific link between a maintenance announcement template and an offering.",
    ),
    create=extend_schema(
        summary="Link an offering to a maintenance template",
        description="Creates a reusable association between an offering and a maintenance announcement template, specifying a default impact level and description.",
    ),
    update=extend_schema(
        summary="Update an affected offering template link",
        description="Updates the default impact level or description for an offering linked to a maintenance template.",
    ),
    partial_update=extend_schema(
        summary="Partially update an affected offering template link",
        description="Partially updates the default impact level or description for an offering linked to a maintenance template.",
    ),
    destroy=extend_schema(
        summary="Unlink an offering from a maintenance template",
        description="Removes the association between an offering and a maintenance announcement template.",
    ),
)
class MaintenanceAnnouncementOfferingTemplateViewSet(core_views.ActionsViewSet):
    """
    Manage the default relationships between maintenance announcement templates and offerings.

    This allows service providers to pre-configure which offerings are typically affected
    by a certain type of maintenance, streamlining the creation of new announcements.
    When a new announcement is created from a template, these associations can be
    automatically applied.
    """

    lookup_field = "uuid"
    queryset = models.MaintenanceAnnouncementOfferingTemplate.objects.all().order_by(
        "-created"
    )
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = filters.MaintenanceAnnouncementOfferingTemplateFilter
    serializer_class = serializers.MaintenanceAnnouncementOfferingTemplateSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "list":
            # A new announcement is filled in from these, and could not be
            # linked to an offering that has moved to another provider. By UUID
            # such a link is still found, so that it can be removed.
            queryset = queryset.filter(
                offering__customer=F("maintenance_template__service_provider__customer")
            )
        return queryset

    create_permissions = [
        maintenance_permissions.check_maintenance_announcement_offering_template_create_permissions
    ]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
            [
                "maintenance_template.service_provider.customer",
                "maintenance_template.service_provider",
            ],
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List public maintenance announcements",
        description="Returns a paginated list of public maintenance announcements. Only announcements that are 'Scheduled', 'In progress', or 'Completed' are visible. This endpoint is accessible to unauthenticated users.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a public maintenance announcement",
        description="Returns the details of a specific public maintenance announcement.",
    ),
)
class PublicMaintenanceAnnouncementViewSet(
    PublicViewsetMixin, rf_viewsets.ReadOnlyModelViewSet
):
    """
    Provides public, read-only access to maintenance announcements.

    This viewset allows all users, including anonymous ones, to view upcoming and ongoing
    maintenance events. It exposes a limited set of fields, excluding sensitive
    information like the creator of the announcement.
    """

    lookup_field = "uuid"
    serializer_class = serializers.PublicMaintenanceAnnouncementSerializer
    permission_classes = (rf_permissions.AllowAny,)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.MaintenanceAnnouncementFilter

    def get_queryset(self):
        """Filter to only show scheduled, in-progress, and completed maintenance announcements."""
        return with_announcement_serialization_hints(
            models.MaintenanceAnnouncement.objects.filter(
                state__in=[
                    MaintenanceState.SCHEDULED,
                    MaintenanceState.IN_PROGRESS,
                    MaintenanceState.COMPLETED,
                ]
            )
        ).order_by("-scheduled_start")


if TYPE_CHECKING:
    # What the mixin below is mixed into.
    _ViewSetHost = rf_viewsets.GenericViewSet
else:
    _ViewSetHost = object


class ProviderOfferingMaintenanceMixin(_ViewSetHost):
    """Maintenance reservations of a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="Maintenance reservations the cluster should hold",
        description="For site agents with maintenance sync enabled on the offering "
        "(plugin option slurm_maintenance_sync_enabled): the Slurm MAINT "
        "reservations that published maintenance announcements call for. The agent "
        "creates, updates and removes reservations named with `prefix` to match "
        "this list and leaves every other reservation alone.",
        responses={200: serializers.MaintenanceReservationListSerializer},
    )
    @action(detail=True, methods=["get"])
    def maintenance_reservations(self, request, uuid=None):
        offering = self.get_object()
        data = {
            "enabled": reservations.is_enabled(offering),
            "prefix": reservations.RESERVATION_PREFIX,
            "reservations": reservations.desired_reservations(offering),
        }
        return Response(serializers.MaintenanceReservationListSerializer(data).data)

    maintenance_reservations_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    @extend_schema(
        summary="Import the cluster's maintenance reservations as drafts",
        description="Site agents report the MAINT reservations made on the cluster; "
        "each becomes a draft maintenance announcement for the provider to review "
        "and publish. Reservations named with the Waldur prefix are ignored. Only "
        "when maintenance sync is enabled on the offering.",
        request=serializers.MaintenanceReservationImportSerializer,
        responses={200: serializers.MaintenanceReservationImportResultSerializer},
    )
    @action(detail=True, methods=["post"])
    def import_maintenance_reservations(self, request, uuid=None):
        offering = self.get_object()
        if not reservations.is_enabled(offering):
            raise ValidationError("Maintenance sync is not enabled for this offering.")
        serializer = serializers.MaintenanceReservationImportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        result = reservations.import_site_reservations(
            offering,
            [
                reservations.SiteReservation(**item)
                for item in serializer.validated_data["reservations"]
            ],
            request.user,
        )
        return Response(
            serializers.MaintenanceReservationImportResultSerializer(result).data
        )

    import_maintenance_reservations_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
