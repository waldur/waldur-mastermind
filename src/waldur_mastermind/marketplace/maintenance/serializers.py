from typing import Literal, cast

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_mastermind.marketplace.enums import MaintenanceTimingBucket
from waldur_mastermind.marketplace.maintenance import (
    permissions as maintenance_permissions,
)

from . import models

ImpactLevelType = Literal[
    "No impact",
    "Degraded performance",
    "Partial outage",
    "Full outage",
]
MaintenanceStateType = Literal[
    "Draft",
    "Scheduled",
    "In progress",
    "Completed",
    "Cancelled",
]
PublicMaintenanceStateType = Literal[
    "Scheduled",
    "In progress",
    "Completed",
]


class MaintenanceAnnouncementOfferingSerializer(serializers.HyperlinkedModelSerializer):
    impact_level_display = serializers.SerializerMethodField()
    affected_partitions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        help_text="Partitions the maintenance takes down; empty means all. "
        "A site agent with maintenance sync reserves only these for a "
        "partial outage.",
    )
    offering_name = serializers.CharField(read_only=True, source="offering.name")

    # The field naming the announcement, or the template, the offering is linked to.
    announcement_field = "maintenance"

    def get_impact_level_display(
        self, obj: models.MaintenanceAnnouncementOffering
    ) -> ImpactLevelType:
        return cast(ImpactLevelType, obj.get_impact_level_display())

    class Meta:
        model = models.MaintenanceAnnouncementOffering
        fields = [
            "url",
            "uuid",
            "maintenance",
            "offering",
            "impact_level",
            "impact_level_display",
            "impact_description",
            "affected_partitions",
            "offering_name",
        ]
        extra_kwargs = {
            "url": {
                "view_name": "maintenance-announcement-offering-detail",
                "lookup_field": "uuid",
            },
            "maintenance": {
                "view_name": "maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    def validate_maintenance(self, value):
        user = self.context["request"].user
        if user.is_staff:
            return value
        if not maintenance_permissions.has_maintenance_announcement_permission(
            self.context["request"], value.service_provider
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        return value

    def validate_offering(self, value):
        if not value.shared:
            raise serializers.ValidationError(
                "Only shared offerings can be included in maintenance announcements."
            )
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)

        def value(name):
            return attrs[name] if name in attrs else getattr(self.instance, name)

        # Rights are checked on the announcement alone, and a published one can
        # reserve the cluster of the offerings it names.
        service_provider = value(self.announcement_field).service_provider
        if value("offering").customer_id != service_provider.customer_id:
            raise serializers.ValidationError(
                {"offering": _("The offering belongs to another service provider.")}
            )
        return attrs

    def validate_affected_partitions(self, value):
        if not isinstance(value, list) or not all(
            isinstance(name, str) and name.strip() for name in value
        ):
            raise serializers.ValidationError("Must be a list of partition names.")
        return sorted({name.strip() for name in value})


class MaintenanceAnnouncementSerializer(serializers.HyperlinkedModelSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingSerializer(
        source="own_affected_offerings",
        many=True,
        read_only=True,
    )
    service_provider_name = serializers.CharField(
        read_only=True, source="service_provider.customer.name"
    )
    state = serializers.SerializerMethodField()
    overrun_minutes = serializers.SerializerMethodField()
    start_delta_minutes = serializers.SerializerMethodField()
    timing_bucket = serializers.SerializerMethodField()

    def get_state(self, obj: models.MaintenanceAnnouncement) -> MaintenanceStateType:
        return cast(MaintenanceStateType, obj.get_state_display())

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_overrun_minutes(self, obj: models.MaintenanceAnnouncement):
        return obj.overrun_minutes

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_start_delta_minutes(self, obj: models.MaintenanceAnnouncement):
        return obj.start_delta_minutes

    @extend_schema_field(
        serializers.ChoiceField(choices=MaintenanceTimingBucket.choices)
    )
    def get_timing_bucket(self, obj: models.MaintenanceAnnouncement):
        return obj.timing_bucket

    class Meta:
        model = models.MaintenanceAnnouncement
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "internal_notes",
            "maintenance_type",
            "external_reference_url",
            "state",
            "scheduled_start",
            "scheduled_end",
            "actual_start",
            "actual_end",
            "overrun_minutes",
            "start_delta_minutes",
            "timing_bucket",
            "service_provider",
            "created_by",
            "affected_offerings",
            "service_provider_name",
            "state",
            "backend_id",
        ]
        read_only_fields = (
            "state",
            "actual_start",
            "actual_end",
            "created_by",
            "backend_id",
        )
        extra_kwargs = {
            "service_provider": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "url": {
                "view_name": "maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
            "created_by": {
                "view_name": "user-detail",
                "lookup_field": "uuid",
                "read_only": True,
            },
        }

    def validate_service_provider(self, value):
        user = self.context["request"].user
        if (
            not user.is_staff
            and not maintenance_permissions.has_maintenance_announcement_permission(
                self.context["request"], value
            )
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        if (
            self.instance is not None
            and value != self.instance.service_provider
            and any(
                link.offering.customer_id != value.customer_id
                for link in self.instance.own_affected_offerings
            )
        ):
            raise serializers.ValidationError(
                _(
                    "Offerings of the current service provider are linked. "
                    "Unlink them first."
                )
            )
        return value

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        return super().create(validated_data)

    def update(self, instance, validated_data):
        provider = validated_data.get("service_provider", instance.service_provider)
        if provider != instance.service_provider:
            # Links left from before an offering moved are not shown, and must
            # not take effect because the offering is the new provider's.
            instance.remove_foreign_links()
        return super().update(instance, validated_data)


class PublicMaintenanceAnnouncementSerializer(serializers.HyperlinkedModelSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingSerializer(
        source="own_affected_offerings",
        many=True,
        read_only=True,
    )
    service_provider_name = serializers.CharField(
        read_only=True, source="service_provider.customer.name"
    )
    state = serializers.SerializerMethodField()
    maintenance_type_display = serializers.CharField(
        read_only=True, source="get_maintenance_type_display"
    )

    def get_state(
        self, obj: models.MaintenanceAnnouncement
    ) -> PublicMaintenanceStateType:
        return cast(PublicMaintenanceStateType, obj.get_state_display())

    class Meta:
        model = models.MaintenanceAnnouncement
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "maintenance_type",
            "maintenance_type_display",
            "external_reference_url",
            "state",
            "scheduled_start",
            "scheduled_end",
            "actual_start",
            "actual_end",
            "affected_offerings",
            "service_provider_name",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "public-maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
        }


class MaintenanceAnnouncementOfferingTemplateSerializer(
    MaintenanceAnnouncementOfferingSerializer
):
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")

    announcement_field = "maintenance_template"

    class Meta(MaintenanceAnnouncementOfferingSerializer.Meta):
        model = models.MaintenanceAnnouncementOfferingTemplate
        fields = [
            "url",
            "uuid",
            "maintenance_template",
            "offering",
            "offering_name",
            "offering_uuid",
            "impact_level",
            "impact_description",
        ]

        extra_kwargs = {
            "url": {
                "view_name": "maintenance-announcement-template-offering-detail",
                "lookup_field": "uuid",
            },
            "maintenance_template": {
                "view_name": "maintenance-announcement-template-detail",
                "lookup_field": "uuid",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    def validate_maintenance_template(self, value):
        user = self.context["request"].user
        if user.is_staff:
            return value
        if not maintenance_permissions.has_maintenance_announcement_permission(
            self.context["request"], value.service_provider
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        return value


class MaintenanceAnnouncementTemplateSerializer(MaintenanceAnnouncementSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingTemplateSerializer(
        source="own_affected_offerings",
        many=True,
        read_only=True,
    )

    class Meta(MaintenanceAnnouncementSerializer.Meta):
        model = models.MaintenanceAnnouncementTemplate
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "maintenance_type",
            "service_provider",
            "affected_offerings",
        ]
        extra_kwargs = {
            "service_provider": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "url": {
                "view_name": "maintenance-announcement-template-detail",
                "lookup_field": "uuid",
            },
        }

    def create(self, validated_data):
        return serializers.HyperlinkedModelSerializer.create(self, validated_data)


class MaintenanceActionResponseSerializer(serializers.Serializer):
    """Serializer for maintenance action responses."""

    detail = serializers.CharField(
        help_text="Response message describing the action result"
    )


class MaintenanceStatsSummarySerializer(serializers.Serializer):
    """Summary statistics for maintenance announcements."""

    total = serializers.IntegerField(
        help_text="Total number of maintenance announcements"
    )
    active = serializers.IntegerField(
        help_text="Number of currently active maintenances"
    )
    scheduled = serializers.IntegerField(help_text="Number of scheduled maintenances")
    completed = serializers.IntegerField(help_text="Number of completed maintenances")
    average_duration_hours = serializers.FloatField(
        allow_null=True, help_text="Average duration of completed maintenances in hours"
    )
    on_time_completion_rate = serializers.FloatField(
        allow_null=True, help_text="Percentage of maintenances completed on time"
    )
    on_time_rate_15min = serializers.FloatField(
        allow_null=True,
        help_text="Fraction (0-1) of completed maintenances that finished within "
        "15 minutes of their scheduled end",
    )
    avg_overrun_hours = serializers.FloatField(
        allow_null=True,
        help_text="Mean overrun in hours across completed maintenances that ran "
        "past their scheduled end",
    )
    emergency_count = serializers.IntegerField(
        help_text="Number of emergency-type maintenances in the window"
    )


class DailyMaintenanceStatsSerializer(serializers.Serializer):
    """Daily maintenance statistics."""

    date = serializers.DateField(help_text="Date")
    count = serializers.IntegerField(help_text="Number of maintenances on this day")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Maintenance counts grouped by state",
    )


class MaintenanceProviderStatsSerializer(serializers.Serializer):
    """Maintenance statistics per provider."""

    uuid = serializers.CharField(help_text="Service provider UUID")
    name = serializers.CharField(help_text="Service provider name")
    total = serializers.IntegerField(help_text="Total maintenances")
    active = serializers.IntegerField(help_text="Active maintenances")
    scheduled = serializers.IntegerField(help_text="Scheduled maintenances")
    completed = serializers.IntegerField(help_text="Completed maintenances")


class MaintenanceStatsResponseSerializer(serializers.Serializer):
    """Comprehensive maintenance statistics response for reporting dashboards."""

    summary = MaintenanceStatsSummarySerializer(help_text="Summary statistics")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by maintenance type",
    )
    by_impact_level = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by max impact level",
    )
    daily = DailyMaintenanceStatsSerializer(many=True, help_text="Daily breakdown")
    providers = MaintenanceProviderStatsSerializer(
        many=True, help_text="Statistics per provider"
    )


class MaintenanceReservationSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Slurm reservation name to use.")
    maintenance_uuid = serializers.UUIDField()
    maintenance_name = serializers.CharField()
    state = serializers.CharField()
    impact_level = serializers.CharField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    partitions = serializers.ListField(
        child=serializers.CharField(),
        help_text="Partitions to reserve; empty means all nodes.",
    )
    flags = serializers.ListField(child=serializers.CharField())


class MaintenanceReservationListSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(
        help_text="Maintenance sync is enabled for the offering."
    )
    prefix = serializers.CharField(
        help_text="Reservations with this name prefix are Waldur's to manage."
    )
    reservations = MaintenanceReservationSerializer(many=True)


class SiteMaintenanceReservationSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    partitions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        default=list,
        help_text="Affected partitions; empty means the whole cluster.",
    )
    node_list = serializers.CharField(required=False, allow_blank=True, default="")
    flags = serializers.ListField(
        child=serializers.CharField(max_length=50), required=False, default=list
    )

    def validate(self, attrs):
        if attrs["end"] <= attrs["start"]:
            raise serializers.ValidationError({"end": "Must be after start."})
        attrs["flags"] = tuple(attrs["flags"])
        return attrs


class MaintenanceReservationImportSerializer(serializers.Serializer):
    reservations = SiteMaintenanceReservationSerializer(
        many=True,
        # many=True hands it to the ListSerializer.
        max_length=500,  # ty: ignore[unknown-argument]
    )


class MaintenanceReservationImportResultSerializer(serializers.Serializer):
    created = serializers.ListField(child=serializers.CharField())
    updated = serializers.ListField(child=serializers.CharField())
    unchanged = serializers.ListField(child=serializers.CharField())
    skipped = serializers.ListField(child=serializers.CharField())
