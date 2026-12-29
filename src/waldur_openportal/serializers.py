import json
import logging
from typing import cast

from django.core.validators import MinValueValidator
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers as rf_serializers

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions import serializers as permissions_serializers
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.managers import filter_queryset_for_user
from waldur_core.structure.permissions import _has_admin_access, _has_owner_access
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.resources import queries as resources_queries
from waldur_mastermind.marketplace.resources import serializers as resources_serializers

from . import models, usage_units, utils

logger = logging.getLogger(__name__)


class OpenPortalServiceSerializer(structure_serializers.ServiceOptionsSerializer):
    class Meta:
        secret_fields = ("instance_name", "project_template")

    instance_name = rf_serializers.CharField(
        source="options.instance_name",
        label=_("Full path name for the OpenPortal Agent managing this instance"),
        default=None,
        required=False,
    )

    project_template = rf_serializers.CharField(
        source="options.project_template",
        label=_("Class for projects created on the remote OpenPortal instance"),
        default=None,
        required=False,
    )

    allocation_unit = rf_serializers.CharField(
        source="options.allocation_unit",
        label=_("Unit for allocation limits"),
        default="NHR",
        required=False,
    )

    default_allocation = rf_serializers.FloatField(
        source="options.default_allocation",
        label=_("Default allocation for new projects on this resource"),
        default=None,
        required=False,
    )

    max_allocation = rf_serializers.FloatField(
        source="options.max_allocation",
        label=_("Maximum allocation for new projects on this resource"),
        default=None,
        required=False,
    )


class AllocationSerializer(
    structure_serializers.BaseResourceSerializer,
    core_serializers.AugmentedSerializerMixin,
):
    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Allocation
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "node_limit",
            "groupname",
            "node_usage",
            "is_active",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "node_usage",
                "is_active",
            )
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openportal-allocation-detail"},
            node_limit={"validators": [MinValueValidator(0)]},
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Skip validation on update
        if self.instance:
            return attrs

        project = attrs["project"]
        user = self.context["request"].user
        if not _has_admin_access(user, project):
            raise rf_exceptions.PermissionDenied(
                _("You do not have permissions to create allocation for given project.")
            )
        return attrs


class RemoteAllocationSerializer(
    structure_serializers.BaseResourceSerializer,
    core_serializers.AugmentedSerializerMixin,
):
    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.RemoteAllocation
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "node_limit",
            "remote_project_identifier",
            "node_usage",
            "is_active",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "node_usage",
                "is_active",
            )
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "openportal-remote-allocation-detail",
            },
            node_limit={"validators": [MinValueValidator(0)]},
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Skip validation on update
        if self.instance:
            return attrs

        project = attrs["project"]
        user = self.context["request"].user
        if not _has_admin_access(user, project):
            raise rf_exceptions.PermissionDenied(
                _("You do not have permissions to create allocation for given project.")
            )
        return attrs


class AllocationSetLimitsSerializer(rf_serializers.ModelSerializer):
    node_limit = rf_serializers.IntegerField(min_value=-1)

    class Meta:
        model = models.Allocation
        fields = ["node_limit"]


class RemoteAllocationSetLimitsSerializer(rf_serializers.ModelSerializer):
    node_limit = rf_serializers.IntegerField(min_value=-1)

    class Meta:
        model = models.RemoteAllocation
        fields = ["node_limit"]


class AllocationUserUsageSerializer(rf_serializers.HyperlinkedModelSerializer):
    full_name = rf_serializers.ReadOnlyField(source="user.full_name")

    class Meta:
        model = models.AllocationUserUsage
        fields = (
            "node_usage",
            "month",
            "year",
            "allocation",
            "user",
            "username",
            "full_name",
        )
        extra_kwargs = {
            "allocation": {
                "lookup_field": "uuid",
                "view_name": "openportal-allocation-detail",
            },
            "user": {
                "lookup_field": "uuid",
                "view_name": "user-detail",
            },
        }


class AssociationSerializer(rf_serializers.HyperlinkedModelSerializer):
    allocation = rf_serializers.HyperlinkedRelatedField(
        queryset=models.Association.objects.all(),
        view_name="openportal-allocation-detail",
        lookup_field="uuid",
    )

    class Meta:
        model = models.Association
        fields = (
            "uuid",
            "username",
            "groupname",
            "useridentifier",
            "allocation",
        )


class RemoteAssociationSerializer(rf_serializers.HyperlinkedModelSerializer):
    allocation = rf_serializers.HyperlinkedRelatedField(
        queryset=models.RemoteAssociation.objects.all(),
        view_name="openportal-remote-allocation-detail",
        lookup_field="uuid",
    )

    class Meta:
        model = models.RemoteAssociation
        fields = (
            "uuid",
            "allocation",
        )


class UsageSerializer(rf_serializers.Serializer):
    seconds = rf_serializers.IntegerField()


class DailyProjectUsageReportSerializer(rf_serializers.Serializer):
    reports = rf_serializers.DictField(
        child=UsageSerializer(), help_text="local_username → Usage"
    )
    components = rf_serializers.DictField(
        child=rf_serializers.DictField(child=UsageSerializer()),
        required=False,
        help_text='component_name → local_username → Usage. e.g. { "cpu": { "chris.aiproject": { "seconds": 41055 } } }',
    )
    user_job_counts = rf_serializers.DictField(
        child=rf_serializers.IntegerField(),
        required=False,
        help_text="local_username → job count",
    )
    user_wait_seconds = rf_serializers.DictField(
        child=rf_serializers.IntegerField(),
        required=False,
        help_text="local_username → wait seconds",
    )
    num_jobs = rf_serializers.IntegerField(required=False)
    total_wait_seconds = rf_serializers.IntegerField(required=False)
    is_complete = rf_serializers.BooleanField()


class UsageUnitSerializer(rf_serializers.Serializer):
    name = rf_serializers.CharField(help_text='e.g. "NHR", "GPUHR" or "GBP"')
    counts_per_unit = rf_serializers.IntegerField(
        help_text="How many counts (the seconds of a Usage) make one unit: 3600 "
        "for a unit of time, 1000000 for a currency."
    )


class ProjectUsageReportSerializer(rf_serializers.Serializer):
    project = rf_serializers.CharField(
        help_text='ProjectIdentifier string e.g. "aiproject.brics"'
    )
    usage_unit = UsageUnitSerializer(
        required=False,
        help_text="The unit of the usage figures. Absent from a cached report from "
        "before units whose award is not known: its figures have 3600 counts to "
        "the unit.",
    )
    component_units = rf_serializers.DictField(
        child=UsageUnitSerializer(),
        required=False,
        help_text="component_name → its unit. A component that is not listed is in "
        "usage_unit.",
    )
    reports = rf_serializers.DictField(
        child=DailyProjectUsageReportSerializer(),
        help_text='"YYYY-MM-DD" → DailyProjectUsageReportJson',
    )
    users = rf_serializers.DictField(
        child=rf_serializers.CharField(),
        help_text='UserIdentifier → local_username. e.g. { "chris.aiproject.brics": "chris.aiproject" }',
    )


class OpenPortalQuotaSerializer(rf_serializers.Serializer):
    limit = rf_serializers.CharField(
        help_text='Size limit. "unlimited" or a size string e.g. "1024.00 GB"'
    )
    usage = rf_serializers.CharField(
        required=False,
        help_text='Size usage e.g. "24.00 KB". Absent when the server has no usage data.',
    )


class DailyStorageReportSerializer(rf_serializers.Serializer):
    project = rf_serializers.CharField()
    generated_at = rf_serializers.CharField(help_text="RFC3339 timestamp")
    project_quotas = rf_serializers.DictField(
        child=OpenPortalQuotaSerializer(), help_text="Volume → Quota"
    )
    user_quotas = rf_serializers.DictField(
        child=rf_serializers.DictField(child=OpenPortalQuotaSerializer()),
        help_text="UserIdentifier → (Volume → Quota)",
    )


class ProjectStorageReportSerializer(rf_serializers.Serializer):
    project = rf_serializers.CharField()
    generated_at = rf_serializers.CharField(help_text="RFC3339 timestamp")
    project_quotas = rf_serializers.DictField(
        child=OpenPortalQuotaSerializer(), help_text="Volume → Quota"
    )
    user_quotas = rf_serializers.DictField(
        child=rf_serializers.DictField(child=OpenPortalQuotaSerializer()),
        help_text="UserIdentifier → (Volume → Quota)",
    )
    users = rf_serializers.DictField(
        child=rf_serializers.CharField(), help_text="UserIdentifier → local_username"
    )
    daily_reports = rf_serializers.DictField(
        child=DailyStorageReportSerializer(),
        required=False,
        help_text='"YYYY-MM-DD" → DailyStorageReportJson. Absent from JSON when there are no daily snapshots.',
    )


@extend_schema_field(ProjectUsageReportSerializer)
class ProjectUsageReportField(rf_serializers.JSONField):
    pass


@extend_schema_field(ProjectStorageReportSerializer)
class ProjectStorageReportField(rf_serializers.JSONField):
    pass


class CachedProjectUsageReportListSerializer(rf_serializers.ListSerializer):
    def to_representation(self, data):
        rows = list(data)
        # Looked up at once for the whole list; the child reads it.
        context = cast(dict, self.context)
        context["award_units"] = utils.get_unlabelled_report_units(rows)
        return super().to_representation(rows)


class CachedProjectUsageReportSerializer(rf_serializers.ModelSerializer):
    report = ProjectUsageReportField()

    def to_representation(self, instance):
        award_units = self.context.get("award_units")
        if award_units is None:
            award_units = utils.get_unlabelled_report_units([instance])
        data = super().to_representation(instance)
        if instance.id in award_units:
            try:
                report = instance.get_report(award_units[instance.id])
            except Exception as e:
                # Returned as stored: one bad report must not fail the list.
                logger.warning(f"Could not read usage report {instance}: {e}")
            else:
                data["report"] = json.loads(report.to_json())
        return data

    class Meta:
        model = models.CachedProjectUsageReport
        list_serializer_class = CachedProjectUsageReportListSerializer
        fields = (
            "id",
            "year",
            "month",
            "project_identifier",
            "resource",
            "is_complete",
            "report",
        )


class CachedProjectStorageReportSerializer(rf_serializers.ModelSerializer):
    report = ProjectStorageReportField()

    class Meta:
        model = models.CachedProjectStorageReport
        fields = (
            "id",
            "year",
            "month",
            "project_identifier",
            "resource",
            "report",
        )


class UserInfoSerializer(rf_serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.UserInfo
        fields = (
            "shortname",
            "user",
        )
        extra_kwargs = {
            "user": {
                "lookup_field": "uuid",
                "view_name": "user-detail",
            },
        }


class SetUserShortnameSerializer(rf_serializers.ModelSerializer):
    """
    Validates the shortname on its way in.

    A ModelSerializer carries over the validators declared on
    UserInfo.shortname - the character rules, the length limits, the ban on
    'admin' and 'root' and uniqueness - which a plain read of request.data
    does not, and turns a violation into a 400 naming the rule rather than an
    empty body.
    """

    class Meta:
        model = models.UserInfo
        fields = ("shortname",)
        extra_kwargs = {
            "shortname": {"required": True, "allow_null": False},
        }


class ProjectInfoSerializer(rf_serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.ProjectInfo
        fields = (
            "project",
            "shortname",
            "allowed_destinations",
        )
        extra_kwargs = {
            "project": {
                "lookup_field": "uuid",
                "view_name": "project-detail",
            },
        }


class SetProjectShortnameSerializer(rf_serializers.ModelSerializer):
    class Meta:
        model = models.ProjectInfo
        fields = ("shortname",)
        extra_kwargs = {
            "shortname": {"required": True, "allow_null": False},
        }


class SetAllowedDestinationsSerializer(rf_serializers.ModelSerializer):
    class Meta:
        model = models.ProjectInfo
        fields = ("allowed_destinations",)
        extra_kwargs = {
            "allowed_destinations": {
                "required": True,
                "help_text": "Comma-separated patterns, such as 'brics.aip1.*'. "
                "Null or an empty string lifts the restriction.",
            },
        }


def may_see_template_key(request, template) -> bool:
    """The template key is shared with the remote portal (#1015).

    Only those who may edit the template see it: staff and the provider's
    owners. It is hidden wherever it appears, the template itself and the
    award details a remote portal sent with it.
    """
    if request is None or template is None or template.provider is None:
        return False
    staff = has_staff_access(request)
    return _has_owner_access(request.user, template.provider, staff)


def hide_award_key(details, request, template):
    if isinstance(details, dict) and "key" in details:
        if not may_see_template_key(request, template):
            return {**details, "key": None}
    return details


class ProjectTemplateOfferingSerializer(
    resources_serializers.ResourceOfferingSerializer
):
    """
    A template's default offering as offerings_data shows it: name and uuid,
    plus the url that the writable offerings field takes.

    HomePort's template editor fills its offerings from offerings_data and
    sends back each one's url. ResourceOfferingSerializer has no url, so every
    offering already on a template went back as null and saving any edit
    failed: "offerings: Incorrect type. Expected URL string, received
    NoneType." The url is built from the same view as the offerings field, so
    what is shown is exactly what can be sent back.
    """

    url = rf_serializers.HyperlinkedIdentityField(
        view_name="marketplace-provider-offering-detail", lookup_field="uuid"
    )

    class Meta(resources_serializers.ResourceOfferingSerializer.Meta):
        fields = (
            *resources_serializers.ResourceOfferingSerializer.Meta.fields,
            "url",
        )


class ProjectTemplateSerializer(
    structure_serializers.PermissionFieldFilteringMixin,
    rf_serializers.ModelSerializer,
):
    def _reachable(self, queryset):
        """The objects a template may name: those the caller's roles reach,
        or all of them for a request acting as staff (#1063).

        A write path: global support, which only reads, and a token without
        the staff scope reach only what the user's roles do.
        """
        request = self.context["request"]
        return filter_queryset_for_user(
            queryset, request.user, sees_all=has_staff_access(request)
        )

    @staticmethod
    def _relation(field) -> rf_serializers.RelatedField:
        """The field holding the queryset: many=True keeps it on child_relation."""
        if isinstance(field, rf_serializers.ManyRelatedField):
            return field.child_relation
        return field

    def get_fields(self):
        fields = rf_serializers.ModelSerializer.get_fields(self)

        if getattr(self.context.get("request"), "user", None) is None:
            return fields

        # Create and update accept the same objects: the provider, the
        # organization projects are placed in and the offerings must be ones
        # the caller's roles reach (#1063).
        for field_name in self.get_filtered_field_names():
            if field_name not in fields:  # field could be not required by user
                continue
            relation = self._relation(fields[field_name])
            relation.queryset = self._reachable(relation.queryset)

        # Offerings already on the template being edited stay valid even if
        # the editor's roles do not reach them: HomePort sends back the whole
        # list on every edit, so refusing them would block any other change.
        if isinstance(self.instance, models.ProjectTemplate):
            offerings = catalog_models.Offering.objects.all()
            self._relation(fields["offerings"]).queryset = offerings.filter(
                Q(pk__in=self._reachable(offerings).values("pk"))
                | Q(pk__in=self.instance.offerings.values("pk"))
            )

        return fields

    provider = rf_serializers.HyperlinkedRelatedField(
        queryset=structure_models.Customer.objects.all(),
        view_name="customer-detail",
        lookup_field="uuid",
    )

    provider_data = structure_serializers.BasicCustomerSerializer(
        source="provider", read_only=True
    )

    customer = rf_serializers.HyperlinkedRelatedField(
        queryset=structure_models.Customer.objects.all(),
        view_name="customer-detail",
        lookup_field="uuid",
    )

    customer_data = structure_serializers.BasicCustomerSerializer(
        source="customer", read_only=True
    )

    offerings = rf_serializers.HyperlinkedRelatedField(
        many=True,
        queryset=catalog_models.Offering.objects.all(),
        view_name="marketplace-provider-offering-detail",
        lookup_field="uuid",
    )

    offerings_data = ProjectTemplateOfferingSerializer(
        source="offerings", many=True, read_only=True
    )

    role_mapping_data = rf_serializers.SerializerMethodField()

    def validate_allocation_units_mapping(self, value):
        """An award's units are matched to the keys as openportal spells them."""
        if not isinstance(value, dict):
            raise rf_serializers.ValidationError(
                _("Allocation units mapping must be an object of units and rates.")
            )
        return usage_units.canonicalize_mapping(value)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not may_see_template_key(self.context.get("request"), instance):
            data["key"] = None
        return data

    def get_role_mapping_data(self, obj) -> dict[str, dict[str, str]]:
        """
        Serialize the role mapping dictionary returned by get_role_mapping()
        """
        role_mapping = obj.get_role_mapping()
        if not role_mapping:
            return {}

        serialized_mapping = {}
        for key, role in role_mapping.items():
            serialized_mapping[key] = permissions_serializers.RoleDetailsSerializer(
                role
            ).data

        return serialized_mapping

    class Meta:
        model = models.ProjectTemplate
        fields = (
            "uuid",
            "name",
            "offering",
            "provider",
            "provider_data",
            "portal",
            "key",
            "customer",
            "customer_data",
            "shortname",
            "offerings",
            "offerings_data",
            "approval_limit",
            "max_credit_limit",
            "allocation_units_mapping",
            "role_mapping",
            "role_mapping_data",
        )

    def get_filtered_field_names(self):
        return ("provider", "customer", "offerings")


class ProjectAccountingSummarySerializer(rf_serializers.Serializer):
    """
    Read-only serializer for project accounting summaries.
    Data is derived from invoice items and project credits via get_project_spend_info.
    """

    project_uuid = rf_serializers.UUIDField(source="uuid", read_only=True)
    project_name = rf_serializers.CharField(source="name", read_only=True)
    customer_uuid = rf_serializers.UUIDField(source="customer.uuid", read_only=True)
    customer_name = rf_serializers.CharField(source="customer.name", read_only=True)
    start_date = rf_serializers.DateField(read_only=True, allow_null=True)
    end_date = rf_serializers.DateField(read_only=True, allow_null=True)
    total_credits = rf_serializers.DecimalField(
        max_digits=20, decimal_places=2, read_only=True
    )
    total_spend = rf_serializers.DecimalField(
        max_digits=20, decimal_places=2, read_only=True
    )
    current_month_spend = rf_serializers.DecimalField(
        max_digits=20, decimal_places=2, read_only=True
    )

    def to_representation(self, project):
        import decimal

        from . import utils as openportal_utils

        data = {
            "project_uuid": str(project.uuid),
            "project_name": project.name,
            "customer_uuid": str(project.customer.uuid),
            "customer_name": project.customer.name,
            "start_date": (project.start_date or project.created.date()).isoformat(),
            "end_date": project.end_date.isoformat() if project.end_date else None,
        }

        try:
            (credits_no_current, spend_no_current) = (
                openportal_utils.get_project_spend_info(
                    project, include_current_month=False, silent=True
                )
            )
            (credits_with_current, spend_with_current) = (
                openportal_utils.get_project_spend_info(
                    project, include_current_month=True, silent=True
                )
            )
            data["total_credits"] = credits_with_current
            data["total_spend"] = spend_no_current
            data["current_month_spend"] = spend_with_current - spend_no_current
        except Exception as e:
            logger.error(f"Error computing spend info for project {project}: {e}")
            data["total_credits"] = decimal.Decimal(0)
            data["total_spend"] = decimal.Decimal(0)
            data["current_month_spend"] = decimal.Decimal(0)

        return data


class LinkSerializer(rf_serializers.Serializer):
    """Serializer for an OpenPortal Link (optional id + optional URL)."""

    id = rf_serializers.CharField(required=False, allow_blank=True, allow_null=True)
    url = rf_serializers.URLField(required=False, allow_blank=True, allow_null=True)


class NoteSerializer(rf_serializers.Serializer):
    timestamp = rf_serializers.DateTimeField(
        help_text="When the note was created (UTC)"
    )
    author = rf_serializers.CharField(
        help_text="Name of the person who created the note"
    )
    text = rf_serializers.CharField(help_text="Free-text content of the note")


class AwardDetailsSerializer(rf_serializers.Serializer):
    """
    Mirrors the JSON produced by openportal.AwardDetails.to_json().
    Field names and shapes are the wire format used by the OpenPortal Rust
    library (note: "template", not "project_template" — the JSON key differs
    from the Python property name).
    """

    name = rf_serializers.CharField(
        allow_null=True, help_text="The name of the project"
    )
    template = rf_serializers.CharField(
        allow_null=True, help_text="The template used for the project"
    )
    key = rf_serializers.CharField(
        allow_null=True,
        help_text="Shared secret required to access a particular project template",
    )
    description = rf_serializers.CharField(
        allow_null=True, help_text="The description of the project"
    )
    members = rf_serializers.DictField(
        child=rf_serializers.CharField(),
        allow_null=True,
        help_text="Email addresses of project members (keys) and their roles (values)",
    )
    start_date = rf_serializers.DateField(
        allow_null=True, help_text="Proposed start date of the project"
    )
    end_date = rf_serializers.DateField(
        allow_null=True, help_text="Proposed end date of the project"
    )
    allocation = rf_serializers.CharField(
        allow_null=True,
        help_text='The allocation of resource for this project (e.g. "1000 NHR")',
    )
    breakdown = rf_serializers.DictField(
        child=rf_serializers.CharField(),
        required=False,
        help_text="Free-form breakdown of the allocation into named components",
    )
    award = LinkSerializer(
        required=False, help_text="Link back to the award record on the funder's system"
    )
    call = LinkSerializer(
        required=False,
        help_text="Link to the funding call from which the award was made",
    )
    project_link = LinkSerializer(
        required=False,
        help_text="Link to the project page on the remote/awarding portal",
    )
    renewal = LinkSerializer(
        required=False, help_text="Link to where renewal or more time can be requested"
    )
    notes = NoteSerializer(
        many=True, help_text="Notes attached to this award (append-only log)"
    )
    earliest_approve = rf_serializers.DateTimeField(
        required=False,
        help_text="Earliest UTC time at which this award may be approved",
    )
    membership_control = rf_serializers.ChoiceField(
        choices=models.MembershipControlChoices.choices,
        required=False,
        help_text="Whether the receiving portal may independently modify membership or roles. Absent means 'open'.",
    )
    allowed_domains = rf_serializers.ListField(
        child=rf_serializers.CharField(),
        allow_null=True,
        help_text="Allowed email domain glob patterns. null means all domains are allowed; [] means none are.",
    )


@extend_schema_field(AwardDetailsSerializer)
class AwardDetailsField(rf_serializers.JSONField):
    pass


class ManagedProjectApproveSerializer(core_serializers.ReviewCommentSerializer):
    expected_allocation = rf_serializers.DecimalField(
        max_digits=22,
        decimal_places=7,
        required=False,
        allow_null=True,
        help_text=_(
            "The allocation, in credits, the reviewer is approving: the "
            "managed project's pending_allocation when an allocation increase "
            "is waiting, otherwise the credits of the requested allocation. "
            "The approval is refused with 409 if the figure has changed since. "
            "Whether or not it is sent, no more than the figure waiting at the "
            "time of approval is applied: a later increase waits for review "
            "again. Omitting it approves whatever figure is waiting when the "
            "request arrives, which may be higher than the one the reviewer saw."
        ),
    )


class ProjectAttachSerializer(rf_serializers.Serializer):
    project_uuid = rf_serializers.UUIDField(
        help_text="UUID of the project to attach to this managed project"
    )

    def validate_project_uuid(self, value):
        """Validate that the project exists and is accessible"""
        try:
            structure_models.Project.objects.get(uuid=value)
            return value
        except structure_models.Project.DoesNotExist:
            raise rf_serializers.ValidationError(
                "Project with this UUID does not exist"
            )


class ManagedProjectSerializer(
    structure_serializers.PermissionFieldFilteringMixin,
    rf_serializers.ModelSerializer,
):
    state = rf_serializers.CharField(source="get_state_display", read_only=True)

    reviewed_by_full_name = rf_serializers.CharField(
        read_only=True, source="reviewed_by.full_name"
    )
    reviewed_by_uuid = rf_serializers.UUIDField(
        read_only=True, source="reviewed_by.uuid"
    )

    project = rf_serializers.HyperlinkedRelatedField(
        queryset=structure_models.Project.objects.all(),
        view_name="project-detail",
        lookup_field="uuid",
    )

    project_data = structure_serializers.BasicProjectSerializer(
        source="project", read_only=True
    )

    details = AwardDetailsField(
        read_only=True,
        help_text=_("Details of the project as provided by the remote OpenPortal."),
    )

    project_template = rf_serializers.HyperlinkedRelatedField(
        queryset=models.ProjectTemplate.objects.all(),
        view_name="openportal-project-template-detail",
        lookup_field="uuid",
    )

    project_template_data = ProjectTemplateSerializer(
        source="project_template", read_only=True
    )

    approved_credits = rf_serializers.DecimalField(
        max_digits=22,
        decimal_places=7,
        read_only=True,
        allow_null=True,
        help_text=_(
            "Credits last approved, by a local reviewer or within the project "
            "template's approval limit. Allocation increases are measured "
            "against this."
        ),
    )

    pending_allocation = rf_serializers.DecimalField(
        max_digits=22,
        decimal_places=7,
        read_only=True,
        allow_null=True,
        help_text=_(
            "Credits of an allocation increase waiting for review. Every other "
            "change to the award has been applied."
        ),
    )

    class Meta:
        model = models.ManagedProject

        fields = (
            "state",
            "created",
            "reviewed_at",
            "reviewed_by_full_name",
            "reviewed_by_uuid",
            "review_comment",
            "identifier",
            "destination",
            "details",
            "project",
            "project_data",
            "project_template",
            "project_template_data",
            "local_identifier",
            "approved_credits",
            "pending_allocation",
        )

    def get_filtered_field_names(self):
        return ("project",)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["details"] = hide_award_key(
            data.get("details"),
            self.context.get("request"),
            instance.project_template,
        )
        return data


class RemoteProjectAllocationEntrySerializer(rf_serializers.ModelSerializer):
    is_confirmed = rf_serializers.BooleanField(read_only=True)
    delta = rf_serializers.DecimalField(max_digits=20, decimal_places=2, read_only=True)
    source_project_name = rf_serializers.CharField(
        source="source_project.name", read_only=True
    )
    source_project_uuid = rf_serializers.UUIDField(
        source="source_project.uuid", read_only=True
    )

    class Meta:
        model = models.RemoteProjectAllocationEntry
        fields = (
            "id",
            "allocation",
            "previous_allocation",
            "delta",
            "source_project_name",
            "source_project_uuid",
            "submitted_at",
            "confirmed_at",
            "is_confirmed",
            "note",
        )


class RemoteProjectAuditEntrySerializer(rf_serializers.ModelSerializer):
    performed_by_full_name = rf_serializers.CharField(
        source="performed_by.full_name", read_only=True
    )
    performed_by_uuid = rf_serializers.UUIDField(
        source="performed_by.uuid", read_only=True
    )
    remote_project_uuid = rf_serializers.UUIDField(
        source="remote_project.uuid", read_only=True
    )
    remote_project_url = rf_serializers.HyperlinkedRelatedField(
        source="remote_project",
        view_name="openportal-remote-project-detail",
        lookup_field="uuid",
        read_only=True,
    )
    previous_details = AwardDetailsField(read_only=True, allow_null=True)
    new_details = AwardDetailsField(read_only=True, allow_null=True)

    class Meta:
        model = models.RemoteProjectAuditEntry
        fields = (
            "id",
            "timestamp",
            "event_type",
            "previous_details",
            "new_details",
            "performed_by_full_name",
            "performed_by_uuid",
            "remote_project_uuid",
            "remote_project_url",
            "remote_response",
            "note",
        )


class ManagedProjectAuditEntrySerializer(rf_serializers.ModelSerializer):
    performed_by_full_name = rf_serializers.CharField(
        source="performed_by.full_name", read_only=True
    )
    performed_by_uuid = rf_serializers.UUIDField(
        source="performed_by.uuid", read_only=True
    )
    previous_details = AwardDetailsField(read_only=True, allow_null=True)
    new_details = AwardDetailsField(read_only=True, allow_null=True)

    class Meta:
        model = models.ManagedProjectAuditEntry
        fields = (
            "id",
            "identifier",
            "destination",
            "timestamp",
            "event_type",
            "previous_details",
            "new_details",
            "performed_by_full_name",
            "performed_by_uuid",
            "note",
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        managed = instance.managed_project
        template = managed.project_template if managed else None
        request = self.context.get("request")
        for field in ("previous_details", "new_details"):
            data[field] = hide_award_key(data.get(field), request, template)
        return data


class AddNoteSerializer(rf_serializers.Serializer):
    # The author is taken from the authenticated user, not the request body:
    # a note is an audit record and must not be attributable to someone else.
    text = rf_serializers.CharField()


class AddManagedProjectNoteSerializer(rf_serializers.Serializer):
    text = rf_serializers.CharField()


class SetEarliestApproveSerializer(rf_serializers.Serializer):
    earliest_approve = rf_serializers.DateTimeField(allow_null=True)


class SetMembershipControlSerializer(rf_serializers.Serializer):
    membership_control = rf_serializers.ChoiceField(
        choices=models.MembershipControlChoices.choices,
        allow_null=True,
    )


class SetAllowedDomainsSerializer(rf_serializers.Serializer):
    # null clears the restriction entirely; an empty list is a valid value
    # meaning that no address is allowed to join.
    allowed_domains = rf_serializers.ListField(
        child=rf_serializers.CharField(max_length=255),
        allow_empty=True,
        allow_null=True,
    )


class SetLinksSerializer(rf_serializers.Serializer):
    """
    Update any combination of the four award links in one call.
    Pass null to clear a link.
    """

    award = LinkSerializer(required=False, allow_null=True)
    call = LinkSerializer(required=False, allow_null=True)
    project_link = LinkSerializer(required=False, allow_null=True)
    renewal = LinkSerializer(required=False, allow_null=True)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        # Ensure Serializer instances are converted to plain dicts
        for key in ("award", "call", "project_link", "renewal"):
            if key in value and value[key] is not None:
                value[key] = dict(value[key])
        return value


class RemoteProjectReportQuerySerializer(rf_serializers.Serializer):
    start = rf_serializers.DateField(
        required=False,
        help_text="First day to include. Defaults to when the award was first attached.",
    )
    end = rf_serializers.DateField(
        required=False,
        help_text="Last day to include. Defaults to today. A start after the end "
        "gives an empty report.",
    )


class RemoteProjectReportWindowSerializer(rf_serializers.Serializer):
    """One period the award was attached to a local project."""

    project_uuid = rf_serializers.UUIDField(
        format="hex",
        allow_null=True,
        help_text="Null if the project was deleted or the caller cannot see it.",
    )
    project_name = rf_serializers.CharField(
        allow_null=True,
        help_text="Null if the project was deleted or the caller cannot see it.",
    )
    start = rf_serializers.DateField(
        allow_null=True,
        format="iso-8601",
        help_text="Null if when the award arrived was not recorded.",
    )
    end = rf_serializers.DateField(
        allow_null=True,
        format="iso-8601",
        help_text="Inclusive. Null while still attached.",
    )


class RemoteProjectUsageReportSerializer(rf_serializers.Serializer):
    """
    An award's usage across every project it has been attached to. Each
    project's usage counts only for the days the award was attached there; on
    the day the award moved, the project it moved to claims the whole day.
    """

    start = rf_serializers.DateField(allow_null=True, format="iso-8601")
    end = rf_serializers.DateField(format="iso-8601")
    total_hours = rf_serializers.FloatField()
    report = ProjectUsageReportField(
        allow_null=True,
        help_text="The combined OpenPortal ProjectUsageReport. Null if the award "
        "has no identifier and no attachment to report under.",
    )
    windows = RemoteProjectReportWindowSerializer(many=True)


class RemoteProjectStorageReportSerializer(rf_serializers.Serializer):
    """
    An award's storage across every project it has been attached to. Storage
    is a series of dated snapshots: each project contributes only the
    snapshots taken while the award was attached there.
    """

    start = rf_serializers.DateField(allow_null=True, format="iso-8601")
    end = rf_serializers.DateField(format="iso-8601")
    latest = rf_serializers.DateTimeField(
        allow_null=True,
        format="iso-8601",
        help_text="When the latest snapshot in range was taken. Null if none was.",
    )
    report = ProjectStorageReportField(
        allow_null=True,
        help_text="The combined OpenPortal ProjectStorageReport. Its top level is "
        "the latest snapshot in range; daily_reports holds the others. Null if "
        "the award has no identifier and no attachment to report under.",
    )
    windows = RemoteProjectReportWindowSerializer(many=True)


def _load_remote_project_resource_uuids(remote_projects, ctx):
    uuids = resources_queries.load_marketplace_uuids_for_model(
        models.RemoteAllocation,
        (rp.remote_allocation_id for rp in remote_projects),
    )
    return {
        rp.pk: uuids[rp.remote_allocation_id]
        for rp in remote_projects
        if rp.remote_allocation_id in uuids
    }


class RemoteProjectSerializer(
    contributions.BatchFieldsMixin, rf_serializers.ModelSerializer
):
    """
    Serializer for RemoteProject.

    Privileged fields (raw AwardDetails JSON, notes) are only returned
    to staff, support, or CustomerOwner of the organisation that owns
    current_project.  All other fields (including earliest_approve) are
    visible to any authenticated user who can see the project.
    """

    batch_fields = (
        contributions.FieldBatch(
            key="resource_uuid",
            load=_load_remote_project_resource_uuids,
            fields={
                "resource_uuid": contributions.Projection(
                    rf_serializers.UUIDField(read_only=True, allow_null=True)
                )
            },
        ),
    )

    state_display = rf_serializers.CharField(source="get_state_display", read_only=True)
    current_project_name = rf_serializers.CharField(
        source="current_project.name", read_only=True
    )
    current_project_uuid = rf_serializers.UUIDField(
        source="current_project.uuid", read_only=True
    )
    has_pending_change = rf_serializers.BooleanField(read_only=True)

    link_award = LinkSerializer(read_only=True, allow_null=True)
    link_call = LinkSerializer(read_only=True, allow_null=True)
    link_project = LinkSerializer(read_only=True, allow_null=True)
    link_renewal = LinkSerializer(read_only=True, allow_null=True)
    allowed_domains = rf_serializers.ListField(
        child=rf_serializers.CharField(), read_only=True, allow_null=True
    )
    breakdown = rf_serializers.DictField(
        child=rf_serializers.CharField(), read_only=True
    )

    resource_name = rf_serializers.SerializerMethodField()

    # Privileged-only fields exposed via SerializerMethodField so that
    # unprivileged users receive null rather than a 403.
    last_sent_details = rf_serializers.SerializerMethodField()
    last_confirmed_details = rf_serializers.SerializerMethodField()
    pending_details = rf_serializers.SerializerMethodField()
    award_details = rf_serializers.SerializerMethodField()
    notes = rf_serializers.SerializerMethodField()
    earliest_approve = rf_serializers.SerializerMethodField()
    allocation_string = rf_serializers.SerializerMethodField()

    class Meta:
        model = models.RemoteProject
        fields = (
            # Identity
            "uuid",
            "destination",
            "identifier",
            "resource_name",
            # State
            "state",
            "state_display",
            # Allocation
            "current_allocation",
            "pending_allocation",
            "allocation_string",
            # Links (always visible)
            "link_award",
            "link_call",
            "link_project",
            "link_renewal",
            # Award extras (always visible)
            "membership_control",
            "allowed_domains",
            "breakdown",
            # Privileged
            "last_sent_details",
            "last_confirmed_details",
            "pending_details",
            "award_details",
            "pending_since",
            "notes",
            "earliest_approve",
            # Error
            "error_message",
            # Misc
            "has_pending_change",
            "current_project_name",
            "current_project_uuid",
            "last_contact_time",
            "created",
            "modified",
        )

    def _is_privileged(self, obj):
        """
        True for staff, support, or CustomerOwner of the organisation
        that owns current_project.
        """
        request = self.context.get("request")
        if request is None:
            return False
        user = request.user
        if user.is_staff or getattr(user, "is_support", False):
            return True
        if obj.current_project is None:
            return False
        customer = obj.current_project.customer
        from waldur_core.permissions.fixtures import CustomerRole

        return customer.has_user(user, CustomerRole.OWNER)

    @extend_schema_field(rf_serializers.CharField(allow_null=True))
    def get_resource_name(self, obj):
        if obj.remote_allocation is None:
            return None
        return obj.remote_allocation.name

    @extend_schema_field(AwardDetailsSerializer(allow_null=True))
    def get_last_sent_details(self, obj):
        return obj.last_sent_details if self._is_privileged(obj) else None

    @extend_schema_field(AwardDetailsSerializer(allow_null=True))
    def get_last_confirmed_details(self, obj):
        return obj.last_confirmed_details if self._is_privileged(obj) else None

    @extend_schema_field(AwardDetailsSerializer(allow_null=True))
    def get_pending_details(self, obj):
        return obj.pending_details if self._is_privileged(obj) else None

    def _safe_award_details(self, obj):
        """``obj.award_details()``, or None if it cannot be derived.

        These two fields are computed per row inside a list serializer, and
        ``award_details()`` runs the openportal library over data stored
        possibly years ago. If that raises, DRF has already started building
        the response, so the failure is not one bad row -- it is a 500 for the
        whole page, and every other project on it becomes unreachable too.

        A remote project whose details will not derive is worth knowing about,
        so it is logged with its uuid rather than swallowed; but it is not
        worth taking the organisation's project list down for. Only the
        library's own error type is caught, so a bug in our code still
        surfaces as a bug. The library's message is not logged: it can name a
        member's email address.

        Both fields need the details, so they are derived once per row.
        """
        cache = self.__dict__.setdefault("_award_details_by_pk", {})
        if obj.pk in cache:
            return cache[obj.pk]
        try:
            details = obj.award_details()
        except OSError as exc:
            logger.warning(
                "Cannot derive award details for remote project %s (%s)",
                obj.uuid.hex,
                type(exc).__name__,
            )
            details = None
        cache[obj.pk] = details
        return details

    @extend_schema_field(AwardDetailsSerializer(allow_null=True))
    def get_award_details(self, obj):
        if not self._is_privileged(obj):
            return None
        details = self._safe_award_details(obj)
        if details is None:
            return None
        return json.loads(details.to_json())

    @extend_schema_field(rf_serializers.CharField(allow_null=True))
    def get_allocation_string(self, obj):
        details = self._safe_award_details(obj)
        if details is None:
            return None
        return json.loads(details.to_json()).get("allocation")

    @extend_schema_field(NoteSerializer(many=True, allow_null=True))
    def get_notes(self, obj):
        return obj.notes if self._is_privileged(obj) else None

    @extend_schema_field(OpenApiTypes.DATETIME)
    def get_earliest_approve(self, obj):
        if obj.earliest_approve is None:
            return None
        return obj.earliest_approve.isoformat()


class AccessResourceSerializer(rf_serializers.Serializer):
    name = rf_serializers.CharField()
    username = rf_serializers.CharField()


class AccessProjectSerializer(rf_serializers.Serializer):
    name = rf_serializers.CharField()
    resources = AccessResourceSerializer(many=True)


class AccessResponseSerializer(rf_serializers.Serializer):
    email = rf_serializers.EmailField()
    status = rf_serializers.CharField()
    short_name = rf_serializers.CharField()
    projects = rf_serializers.DictField(child=AccessProjectSerializer())
    invited_by = rf_serializers.CharField(allow_blank=True)
    reason = rf_serializers.CharField(allow_blank=True)


class OfferingMappingSerializer(rf_serializers.Serializer):
    uuid = rf_serializers.CharField()
    name = rf_serializers.CharField()
    description = rf_serializers.CharField()
    slug = rf_serializers.CharField()


class ProjectMappingSerializer(rf_serializers.Serializer):
    uuid = rf_serializers.CharField()
    name = rf_serializers.CharField()
    customer_uuid = rf_serializers.CharField()
    customer_name = rf_serializers.CharField()


class UserMappingSerializer(rf_serializers.Serializer):
    uuid = rf_serializers.CharField()
    full_name = rf_serializers.CharField()
    email = rf_serializers.EmailField()
    username = rf_serializers.CharField()


class ProjectEmailPolicyResponseSerializer(rf_serializers.Serializer):
    allowed_domains = rf_serializers.ListField(
        child=rf_serializers.CharField(),
        allow_null=True,
    )
