import dataclasses
import datetime
import json
from typing import cast

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import (
    ObjectDoesNotExist,
    ValidationError,
)
from django.db import transaction
from django.db.models import (
    Count,
    Manager,
    Prefetch,
    Q,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.utils import html

from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core import signals as core_signals
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.core.validators import BackendURLValidator
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.pat_filtering import PATScopeListFilter
from waldur_core.permissions.utils import (
    build_role_index,
    get_permissions,
    has_permission,
    has_permission_on_any_source,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.filters import is_read_only_project_action
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_read_only_only_project_ids,
)
from waldur_mastermind.common.serializers import (
    get_hidden_options,
    get_submitted_secrets,
    strip_hidden_options,
    validate_options,
)
from waldur_mastermind.marketplace import (
    billing_mode,
    hooks,
    model_lists,
    plugins,
)
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog.fields import PublicPlanField
from waldur_mastermind.marketplace.catalog.options import (
    display_limits,
)
from waldur_mastermind.marketplace.catalog.serializers import (
    NestedEndpointSerializer,
    OfferingAccountSettingsSerializer,
    OfferingComponentSerializer,
)
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    OfferingUserStates,
    OfferingUserStatesType,
    OrderStates,
    OrderTypes,
    RenewalTerms,
    ResourceStates,
    ResourceStatesType,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.managers import OfferingQuerySet
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions

# The smallest price step, used to render prices with a fixed number of places.
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders.serializers import OrderDetailsSerializer
from waldur_mastermind.marketplace.orders.utils import check_pending_order_exists
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    option_references,
    option_secrets,
    resource_api_keys,
)
from waldur_mastermind.marketplace.resources import permissions as resources_permissions
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.resources.item_serializers import (
    BaseItemSerializer,
    validate_plan,
)
from waldur_mastermind.marketplace.resources.option_secret_serializers import (
    OPTION_SECRETS_HELP_TEXT,
    ResourceOptionSecretStatusSerializer,
    serialize_secret_statuses,
)
from waldur_mastermind.marketplace.resources.utils import validate_end_date
from waldur_mastermind.marketplace.shared import (
    spending_limit_serializers as shared_spending_limit_serializers,
)
from waldur_mastermind.marketplace.shared.fields import (
    LimitValueField,
)
from waldur_mastermind.marketplace.shared.spending_limit_serializers import (
    SpendingLimitsField,
)
from waldur_mastermind.marketplace.usage import spending_limits
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.marketplace.usage.serializers import (
    BaseComponentUsageSerializer,
)


class ReportSectionSerializer(serializers.Serializer):
    header = serializers.CharField(help_text="Section header text")
    body = serializers.CharField(help_text="Section body content")


class ResourceReportSerializer(serializers.Serializer):
    report = ReportSectionSerializer(many=True)

    def validate_report(self, report):
        if len(report) == 0:
            raise serializers.ValidationError(
                "Report object should contain at least one section."
            )

        return report


class DetailResponseSerializer(serializers.Serializer):
    """A plain ``{"detail": "..."}`` body.

    Declared on non-2xx responses (e.g. 409/429) so the generated SDK
    clients treat them as known outcomes instead of raising
    ``UnexpectedStatus``.
    """

    detail = serializers.CharField(read_only=True)


class MemberSyncFieldsMixin(serializers.Serializer):
    """Adds agent-reported sync fields to a UserRole-shaped serializer.

    The fields are emitted only when the view put a ``member_sync_index``
    into the context (i.e. the offering opted in via
    ``enable_membership_sync_status`` and the view prefetched the rows).
    Otherwise they are dropped from the payload entirely, so opted-out
    offerings keep today's exact response shape. An index hit of None
    serializes as null — "the agent has not reported on this grant",
    which is distinct from any real state.
    """

    sync_state = serializers.SerializerMethodField()
    sync_message = serializers.SerializerMethodField()
    sync_reported_at = serializers.SerializerMethodField()

    def _sync_row(self, user_role):
        index = self.context.get("member_sync_index")
        if index is None:
            return None
        scope = user_role.scope
        if isinstance(scope, resource_projects_models.ResourceProject):
            key = (user_role.user_id, "resource_project", scope.id, user_role.role.name)
        else:
            key = (user_role.user_id, "resource", None, user_role.role.name)
        return index.get(key)

    def get_sync_state(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.state

    def get_sync_message(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.message

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_sync_reported_at(self, user_role):
        row = self._sync_row(user_role)
        if row is None:
            return None
        # A report leaves unchanged rows untouched, so when the agent last
        # reported lives on the resource. Rows stored before that record
        # existed fall back to their own timestamp.
        return self.context.get("member_sync_reported_at") or row.modified

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("member_sync_index") is None:
            for field in ("sync_state", "sync_message", "sync_reported_at"):
                data.pop(field, None)
        return data


class NestedResourceProjectPermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """Mirrors NestedProjectPermissionSerializer from waldur_core.structure
    but for ResourceProject scope. Used inside ResourceTeamMemberSerializer
    to expose a user's per-resource_project role grants under one Resource."""

    url = serializers.HyperlinkedRelatedField(
        source="scope",
        lookup_field="uuid",
        view_name="marketplace-resource-project-detail",
        read_only=True,
    )
    uuid = serializers.CharField(read_only=True, source="scope.uuid")
    name = serializers.CharField(read_only=True, source="scope.name")
    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "url",
            "uuid",
            "name",
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class NestedResourceRolePermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """A single resource-scope role grant. Used inside
    ResourceTeamMemberSerializer.roles so users holding several
    resource-scope roles expose all of them, not just one."""

    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class MemberSyncStatusEntrySerializer(serializers.Serializer):
    """One reported grant in a set_membership_sync_statuses payload."""

    username = serializers.CharField(required=False, allow_blank=True)
    user_uuid = serializers.UUIDField(required=False)
    scope_type = serializers.ChoiceField(
        choices=resource_projects_models.ResourceMemberSyncStatus.ScopeTypes.CHOICES
    )
    resource_project_uuid = serializers.UUIDField(required=False)
    # Bounded by the column: a longer name used to reach the INSERT and fail
    # there with a DataError (HTTP 500) instead of a 400.
    role_name = serializers.CharField(
        max_length=resource_projects_models.ResourceMemberSyncStatus._meta.get_field(
            "role_name"
        ).max_length
    )
    state = serializers.ChoiceField(
        choices=resource_projects_models.ResourceMemberSyncStatus.States.CHOICES
    )
    message = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if not attrs.get("username") and not attrs.get("user_uuid"):
            raise rf_exceptions.ValidationError(
                "Either username or user_uuid is required."
            )
        if (
            attrs["scope_type"]
            == resource_projects_models.ResourceMemberSyncStatus.ScopeTypes.RESOURCE_PROJECT
            and not attrs.get("resource_project_uuid")
        ):
            raise rf_exceptions.ValidationError(
                "resource_project_uuid is required for resource_project scope."
            )
        return attrs


class MemberSyncStatusReportSerializer(serializers.Serializer):
    """Full-replace report of a resource's member sync statuses."""

    statuses = MemberSyncStatusEntrySerializer(many=True)


class MemberSyncStatusReportResultSerializer(serializers.Serializer):
    """Result of a sync-status report: how many rows landed, what was skipped."""

    stored = serializers.IntegerField()
    skipped = serializers.ListField(child=serializers.CharField())


class SpendingLimitStatusSerializer(
    shared_spending_limit_serializers.SpendingLimitUsageSerializer
):
    last_reported_at = serializers.DateTimeField(
        allow_null=True, help_text="When usage of the component was last reported."
    )


class SetResourceSpendingLimitsSerializer(serializers.Serializer):
    """Body of ``set_spending_limits``.

    The component must not be named ``ResourceSpendingLimits``. The Python
    client names the inline ``spending_limits`` object on ``Resource`` that,
    and a clash makes it drop the ``Resource`` model.
    """

    spending_limits = shared_spending_limit_serializers.SpendingLimitsField(
        help_text="The resource's spending limits, replacing the current ones: "
        "{component_type: {period: amount}}. A missing or null period clears "
        "that limit; an empty object clears them all.",
    )


# Maximum prepaid renewal duration in months (50 years).
MAX_RENEWAL_MONTHS = 600


@extend_schema_field(serializers.ListField(child=ReportSectionSerializer()))
class ResourceReportField(serializers.JSONField):
    pass


class LimitsField(serializers.DictField):
    """Component limits, from a JSON body or from a multipart one.

    A request that carries a file is sent as multipart/form-data, and clients
    (the generated SDK among them) send a nested object there as a JSON string
    under the field's own name. DRF's DictField reads that key as an explicit
    empty dict and drops its value, so the limits a purchase order was uploaded
    with vanished from the order. The DRF form encoding (``limits.<type>=<n>``)
    is still read as before.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("child", LimitValueField(min_value=0))
        super().__init__(**kwargs)

    def get_value(self, dictionary):
        if html.is_html_input(dictionary) and self.field_name in dictionary:
            value = dictionary.get(self.field_name)
            if isinstance(value, str) and value.strip():
                try:
                    return json.loads(value)
                except (ValueError, RecursionError):
                    # Left to to_internal_value, which rejects a non-dict.
                    return value
        return super().get_value(dictionary)


class BackendMetadataSerializer(serializers.Serializer):
    state = serializers.CharField(read_only=True, help_text="Backend resource state")
    runtime_state = serializers.CharField(
        read_only=True, help_text="Runtime state of the backend resource"
    )
    action = serializers.CharField(
        read_only=True, help_text="Current action being performed"
    )
    instance_name = serializers.CharField(
        read_only=True, allow_null=True, help_text="Name of the backend instance"
    )


def _validate_renewal_duration_against_component(
    duration_in_months: int, component, field_name: str
):
    """
    Validate renewal duration against a component's renewal-specific
    min/max/step constraints. Raises serializers.ValidationError if invalid.
    """
    min_dur = component.min_renewal_duration
    max_dur = component.max_renewal_duration
    step = component.renewal_duration_step or 1

    if min_dur is not None and duration_in_months < min_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The renewal duration of {d} months is less than the minimum "
                    "allowed renewal duration of {min} months for component '{name}'."
                ).format(d=duration_in_months, min=min_dur, name=component.name)
            }
        )

    if max_dur is not None and duration_in_months > max_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The renewal duration of {d} months exceeds the maximum "
                    "allowed renewal duration of {max} months for component '{name}'."
                ).format(d=duration_in_months, max=max_dur, name=component.name)
            }
        )

    if step > 1:
        base = min_dur or 0
        if (duration_in_months - base) % step != 0:
            raise serializers.ValidationError(
                {
                    field_name: _(
                        "The renewal duration of {d} months is not valid for component '{name}'. "
                        "Valid durations start at {base} months with a step of {step} months "
                        "(e.g. {base}, {next}, ...)."
                    ).format(
                        d=duration_in_months,
                        name=component.name,
                        base=base,
                        step=step,
                        next=base + step,
                    )
                }
            )


class RenewalEstimateRequestSerializer(serializers.Serializer):
    extension_months = serializers.IntegerField(
        min_value=1, max_value=MAX_RENEWAL_MONTHS
    )
    limits = serializers.DictField(child=LimitValueField(min_value=0), required=False)

    def validate(self, attrs):
        resource = self.context.get("resource")
        if resource is not None:
            extension_months = attrs.get("extension_months")
            if extension_months is not None:
                for component in resource.offering.components.filter(is_prepaid=True):
                    _validate_renewal_duration_against_component(
                        extension_months, component, "extension_months"
                    )
        return attrs


class RenewalEstimateComponentSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    component_name = serializers.CharField()
    billing_type = serializers.CharField()
    billing_period = serializers.CharField(allow_null=True)
    term = serializers.ChoiceField(
        choices=RenewalTerms.CHOICES,
        allow_null=True,
        help_text=_(
            "For a prepaid line, the term it covers: the rest of the current "
            "term, charged for a raised limit, or the extension."
        ),
    )
    # Prepaid limits are in display units (limit / factor), which can be
    # fractional, e.g. 1.5 GB of RAM.
    current_limit = serializers.FloatField()
    new_limit = serializers.FloatField()
    unit_price = serializers.DecimalField(max_digits=22, decimal_places=10)
    measured_unit = serializers.CharField(allow_blank=True)
    period_description = serializers.CharField()
    period_start = serializers.DateField(allow_null=True)
    period_end = serializers.DateField(allow_null=True)
    days = serializers.IntegerField(
        allow_null=True,
        help_text=_(
            "For the rest of the current term, the days left to period_end. "
            "Null for the extension and for limit-based components."
        ),
    )
    months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        allow_null=True,
        help_text=_(
            "For a prepaid line, the calendar months it is priced for, a "
            "partial month as the fraction of its own days: whole months for "
            "the extension. Null for limit-based components."
        ),
    )
    quantity = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        allow_null=True,
        help_text=_("For a prepaid line, the units charged: limit x months_exact."),
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The line's price before any volume discount."),
    )
    discount_percent = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The volume discount the invoice will give this line, in percent. "
            "0 when there is none, or when it is deferred."
        ),
    )
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discount on this line, as a positive amount."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount may apply on the invoice that cannot be priced "
            "now, because it is aggregated over the organization's resources."
        )
    )


class LimitChangeEstimateRequestSerializer(serializers.Serializer):
    limits = serializers.DictField(child=LimitValueField(min_value=0))


class LimitChangeEstimateLineSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    component_name = serializers.CharField()
    # In display units (limit / factor), which can be fractional.
    current_limit = serializers.FloatField()
    new_limit = serializers.FloatField()
    unit_price = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The plan's price per unit per month."),
    )
    measured_unit = serializers.CharField(allow_blank=True)
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    months = serializers.IntegerField(
        help_text=_(
            "The months left of the term, a partial month counted as a whole "
            "one. Kept for older clients: the line is priced on months_exact."
        )
    )
    months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The calendar months left of the term, which the line is priced "
            "for: whole months counted back from the end date, and the days "
            "left over as the fraction of the month they fall in."
        ),
    )
    days = serializers.IntegerField(help_text=_("The days left of the term."))
    quantity = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The units charged: the limit difference x months_exact; negative "
            "for a credit."
        ),
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The line's price before any volume discount; negative for a credit."
        ),
    )
    discount_percent = serializers.DecimalField(max_digits=22, decimal_places=10)
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discount on this line, with the line's sign."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount may apply on the invoice that cannot be priced "
            "now, because it is aggregated over the organization's resources."
        )
    )


class LimitChangeEstimateResponseSerializer(serializers.Serializer):
    lines = LimitChangeEstimateLineSerializer(many=True)
    remaining_months = serializers.IntegerField(
        help_text=_(
            "The months left of the term, a partial month counted as a whole "
            "one. Kept for older clients: the change is priced on "
            "remaining_months_exact."
        )
    )
    remaining_months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The calendar months left of the term, a partial month as the "
            "fraction of its own days, which the change is priced for."
        ),
    )
    remaining_days = serializers.IntegerField(help_text=_("The days left of the term."))
    end_date = serializers.DateField(allow_null=True)
    new_end_date = serializers.DateField(
        allow_null=True,
        help_text=_(
            "The end date after the change: later than end_date when the "
            "offering moves the end date out for a lowered limit instead of "
            "crediting it."
        ),
    )
    discount_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "What the limit change is charged now, less known discounts; "
            "negative for a credit."
        ),
    )


class RenewalEstimateResponseSerializer(serializers.Serializer):
    components = RenewalEstimateComponentSerializer(many=True)
    subscription_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    limit_change_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discounts known now, as a positive amount."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount aggregated over the organization's resources may "
            "still lower the invoice."
        )
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("What the renewal is charged: the totals less discount_total."),
    )
    remaining_days = serializers.IntegerField()
    paid_up_end_date = serializers.DateField(
        help_text=_(
            "Where the extension starts: the current end date, or later when "
            "the renewal only lowers limits and the offering's "
            "renewal_limit_decrease_policy spreads the value already paid for "
            "the rest of the current term over the lower limits."
        )
    )
    new_end_date = serializers.DateField()


class CheckUniqueBackendIDSerializer(serializers.Serializer):
    backend_id = serializers.CharField(
        required=True, max_length=255, help_text="Backend identifier to check"
    )
    check_all_offerings = serializers.BooleanField(
        required=False, default=False, help_text="Check across all offerings"
    )
    use_offering_rules = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Apply the offering's backend_id_rules for format and uniqueness validation",
    )


class CheckUniqueBackendIDResponseSerializer(serializers.Serializer):
    is_unique = serializers.BooleanField(help_text="Whether the backend ID is unique")
    is_valid_format = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether the backend ID matches the offering's format regex (null if no rules configured)",
    )
    errors = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of validation error messages",
    )


class AdjustResourceDatesSerializer(serializers.Serializer):
    start_date = serializers.DateField(
        help_text=_("New start date of the originating order."),
    )
    end_date = serializers.DateField(
        help_text=_("New end date of the resource."),
    )
    comment = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
        help_text=_("Optional reason captured in the audit trail."),
    )

    def validate(self, attrs):
        if attrs["start_date"] >= attrs["end_date"]:
            raise serializers.ValidationError(
                {"end_date": _("End date must be after start date.")}
            )
        if attrs["end_date"] < timezone.localdate():
            raise serializers.ValidationError(
                {"end_date": _("End date must not be in the past.")}
            )
        return attrs


class ProjectHyperlinkSerializer(serializers.Serializer):
    url = serializers.HyperlinkedRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        view_name="project-detail",
        lookup_field="uuid",
    )

    def to_internal_value(self, data):
        return super().to_internal_value(data)["url"]


class MoveResourceSerializer(serializers.Serializer):
    project = ProjectHyperlinkSerializer(
        write_only=True,
        help_text="Target project URL where the resource should be moved",
    )


# Who ResourceSuggestNameSerializer.get_fields lets suggest a name. Change the
# two together.
SUGGEST_NAME_ACCESS = access.custom(
    "Any signed-in user, for a project they can see and an offering they may "
    "order or that the provider offering list shows them: "
    + OfferingQuerySet.USER_VISIBILITY
)


class ResourceSuggestNameSerializer(serializers.ModelSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.objects.all(), slug_field="uuid"
    )
    offering = serializers.SlugRelatedField(
        queryset=catalog_models.Offering.objects.all(), slug_field="uuid"
    )
    plan = serializers.SlugRelatedField(
        queryset=catalog_models.Plan.objects.all(),
        slug_field="uuid",
        required=False,
        allow_null=True,
    )
    attributes = serializers.JSONField(required=False, default=dict)

    class Meta:
        model = resources_models.Resource
        fields = ("project", "offering", "plan", "attributes")

    def get_fields(self):
        fields = super().get_fields()

        request = self.context["request"]

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        user = request.user
        fields["project"].queryset = filter_queryset_for_user(
            fields["project"].queryset, user
        )
        # The offering preview shows the order form of any offering on the
        # provider offering list, drafts included, so an offering that list
        # shows the user is accepted as well as one they may order.
        offerings = fields["offering"].queryset
        fields["offering"].queryset = offerings.filter(
            Q(
                id__in=offerings.filter_by_ordering_availability_for_user(user).values(
                    "id"
                )
            )
            | Q(id__in=offerings.filter_for_user(user).values("id"))
        )
        return fields


@dataclasses.dataclass
class ResourcePage:
    """What a page of resources needs about its viewer, loaded once for the page.

    Attached to every resource of the page as ``serialization_page`` by
    ``ResourceListSerializer``. Fields left as None are not loaded, and the
    serializer falls back to its per-resource lookups for them.
    """

    scopes: "resources_utils.ResourceViewerScopes | None" = None
    role_index: dict | None = None
    usernames: dict | None = None
    requires_reconsent: dict | None = None
    period_usages: dict | None = None
    api_key_counts: dict | None = None
    option_secrets: dict | None = None


class ResourceListSerializer(serializers.ListSerializer):
    """Loads what a page of resources needs once, rather than once per row."""

    def to_representation(self, data):
        resources = list(data.all() if isinstance(data, Manager) else data)
        self.child.load_page(resources)
        return super().to_representation(resources)


class ResourceReleaseSettingsSerializer(serializers.Serializer):
    """How the resource's offering names its releases, and whether it has any."""

    enabled = serializers.BooleanField()
    label = serializers.CharField(help_text="What the offering calls a release.")
    upgrade_policy = serializers.ChoiceField(
        choices=catalog_releases.UPGRADE_POLICY_CHOICES
    )


class ResourceSerializer(core_serializers.SlugSerializerMixin, BaseItemSerializer):
    project_slug = serializers.ReadOnlyField(source="project.slug")
    spending_limits = SpendingLimitsField(
        read_only=True,
        help_text="Spending limits on usage-based components, per period. "
        "Changed with the set_spending_limits action.",
    )
    spending_limit_status = serializers.SerializerMethodField()
    customer_slug = serializers.ReadOnlyField(source="project.customer.slug")
    customer_abbreviation = serializers.ReadOnlyField(
        source="project.customer.abbreviation"
    )
    renewal_date = serializers.SerializerMethodField()
    offering_state = serializers.SerializerMethodField()
    offering_components = serializers.SerializerMethodField()
    has_api_keys = serializers.SerializerMethodField(
        help_text="Whether the resource owns any API keys, so the portal can offer "
        "key management without knowing which backend serves the resource."
    )
    api_key_counts = serializers.SerializerMethodField(
        help_text="How many keys the resource has in each state, deleted ones "
        "left out, as {state: count}. States with no keys are absent."
    )
    offering_account_settings = serializers.SerializerMethodField()
    offering_release_settings = serializers.SerializerMethodField()
    option_secrets = serializers.SerializerMethodField(
        help_text=OPTION_SECRETS_HELP_TEXT
    )
    # Declared explicitly (rather than auto-derived from the model CharField) so
    # the blank state — "" when no restriction is active — is surfaced in the
    # OpenAPI schema as a BlankEnum member. Without allow_blank the generated
    # enum is only {paused, downscaled}, and SDK clients raise
    # (ValueError: '' is not a valid UsageLimitRestrictionEnum) on the empty
    # string the API returns for every unrestricted resource (WAL-10158).
    usage_limit_restriction = serializers.ChoiceField(
        choices=UsageLimitAction.FLAG_CHOICES,
        read_only=True,
        allow_blank=True,
        help_text=(
            "Which restriction (paused or downscaled) was automatically applied "
            "because reported usage reached a component limit. Empty when no such "
            "restriction is active. Used so the automatic lift never clears a "
            "restriction that was set for another reason."
        ),
    )

    class Meta(BaseItemSerializer.Meta):
        model = resources_models.Resource
        fields = BaseItemSerializer.Meta.fields + (
            "url",
            "scope",
            "description",
            "state",
            "resource_uuid",
            "backend_id",
            "effective_id",
            "resource_type",
            "project",
            "project_uuid",
            "project_name",
            "project_description",
            "project_start_date",
            "project_end_date",
            "project_effective_end_date",
            "resource_effective_end_date",
            "project_is_in_grace_period",
            "is_in_grace_period",
            "grace_period_end_date",
            "project_end_date_requested_by",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "offering_slug",
            "parent_offering_uuid",
            "parent_offering_name",
            "parent_offering_slug",
            "offering_backend_id",
            "parent_uuid",
            "parent_name",
            "backend_metadata",
            "is_usage_based",
            "is_limit_based",
            "name",
            "slug",
            "current_usages",
            "can_terminate",
            "report",
            "end_date",
            "end_date_requested_by",
            "end_date_updated_at",
            "terminated_at",
            "username",
            "limit_usage",
            "prepaid_total_component_types",
            "downscaled",
            "restrict_member_access",
            "paused",
            "usage_limit_restriction",
            "usage_limit_resumes_at",
            "spending_limits",
            "spending_limit_status",
            "endpoints",
            "error_message",
            "error_traceback",
            "options",
            "available_actions",
            "last_sync",
            "order_in_progress",
            "creation_order",
            "service_settings_uuid",
            "project_slug",
            "customer_slug",
            "customer_abbreviation",
            "user_requires_reconsent",
            "renewal_date",
            "offering_state",
            "offering_components",
            "has_api_keys",
            "api_key_counts",
            "offering_account_settings",
            "display_limits",
            "option_secrets",
            "offering_release_settings",
        )
        read_only_fields = (
            "backend_metadata",
            "has_api_keys",
            "api_key_counts",
            "scope",
            "current_usages",
            "backend_id",
            "effective_id",
            "report",
            "description",
            "limit_usage",
            "end_date_requested_by",
            "end_date_updated_at",
            "terminated_at",
            "error_message",
            "error_traceback",
            "options",
            "restrict_member_access",
            "last_sync",
            "project_slug",
            "customer_slug",
            "customer_abbreviation",
            "offering_components",
            "usage_limit_resumes_at",
        )
        view_name = "marketplace-resource-detail"
        list_serializer_class = ResourceListSerializer
        extra_kwargs = dict(
            **BaseItemSerializer.Meta.extra_kwargs,
            url={"lookup_field": "uuid"},
            end_date_requested_by={"lookup_field": "uuid", "view_name": "user-detail"},
        )

    @staticmethod
    def eager_load(queryset):
        """The relations the fields of this serializer read, for a list."""
        orders = OrderDetailsSerializer.eager_load(orders_models.Order.objects.all())
        return (
            queryset.select_related(
                "offering",
                "offering__category",
                "offering__customer__serviceprovider",
                "offering__parent",
                "project",
                "project__customer",
                "plan",
                "plan__offering",
                "parent",
            )
            .prefetch_related(
                # offering_components and the billing mode behind
                # is_usage_based, is_limit_based and renewal_date.
                "offering__components",
                "endpoints",
                # creation_order and order_in_progress (see the model).
                Prefetch(
                    "order_set",
                    queryset=orders.filter(type=OrderTypes.CREATE),
                    to_attr="prefetched_create_orders",
                ),
                Prefetch(
                    "order_set",
                    queryset=orders.filter(state__in=OrderStates.PENDING_STATES),
                    to_attr="prefetched_pending_orders",
                ),
            )
            .annotate(
                # One subquery rather than an api_keys.exists() per row.
                has_api_keys_annotation=resource_api_keys.get().exist()
            )
        )

    def load_page(self, resources: list[resources_models.Resource]) -> None:
        """Answer the per-row viewer questions for a whole page at once."""
        if not resources:
            return
        fields = self.fields
        if "order_in_progress" in fields or "creation_order" in fields:
            OrderDetailsSerializer.load_page(
                [
                    order
                    for resource in resources
                    for attr in (
                        "prefetched_create_orders",
                        "prefetched_pending_orders",
                    )
                    for order in getattr(resource, attr, None) or []
                ]
            )

        page = ResourcePage()
        if "limit_usage" in fields:
            page.period_usages = usage_utils.load_current_period_usages(resources)
        if "api_key_counts" in fields:
            page.api_key_counts = self._load_api_key_counts(resources)
        if "option_secrets" in fields:
            page.option_secrets = option_secrets.load_secret_statuses(
                (resource.id, resource.offering) for resource in resources
            )
        for resource in resources:
            resource.serialization_page = page

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return

        offering_ids = {resource.offering_id for resource in resources}
        if not (user.is_staff or user.is_support):
            page.scopes = resources_utils.ResourceViewerScopes(
                user, [resource.id for resource in resources]
            )
            if "can_terminate" in fields:
                page.role_index = build_role_index(
                    user,
                    [
                        (PermissionEnum.TERMINATE_RESOURCE, scope)
                        for resource in resources
                        for scope in (
                            resource.project,
                            resource.project.customer,
                            resource.offering.customer,
                        )
                    ],
                )
        if "username" in fields:
            page.usernames = dict(
                accounts_models.OfferingUser.objects.filter(
                    user=user, offering_id__in=offering_ids
                ).values_list("offering_id", "username")
            )
        if "user_requires_reconsent" in fields:
            page.requires_reconsent = self._load_requires_reconsent(
                user,
                {resource.offering_id: resource.offering for resource in resources},
            )

    @staticmethod
    def _load_api_key_counts(resources) -> dict[int, dict[str, int]]:
        """``get_api_key_counts`` for a page of resources, in one query."""
        counts = resource_api_keys.get().state_counts(resources)
        return {resource.id: counts.get(resource.id, {}) for resource in resources}

    @staticmethod
    def _load_requires_reconsent(user, offerings) -> dict:
        """``get_user_requires_reconsent`` for many offerings, by offering id."""
        if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            return {}
        if user.is_staff or user.is_support:
            return {}
        candidates = [
            offering_id
            for offering_id, offering in offerings.items()
            if offering.plugin_options.get(
                "service_provider_can_create_offering_user", False
            )
        ]
        active_tos = {
            tos.offering_id: tos
            for tos in catalog_models.OfferingTermsOfService.objects.filter(
                offering_id__in=candidates, is_active=True
            )
        }
        consents = {}
        for consent in catalog_models.UserOfferingConsent.objects.filter(
            user=user, offering_id__in=list(active_tos), revocation_date__isnull=True
        ):
            # The default ordering puts the consent .first() would pick first.
            consents.setdefault(consent.offering_id, consent)
        result = {}
        for offering_id, tos in active_tos.items():
            consent = consents.get(offering_id)
            if consent is None:
                result[offering_id] = True
            else:
                result[offering_id] = (
                    tos.requires_reconsent and consent.version != tos.version
                )
        return result

    def _page(self, resource) -> ResourcePage | None:
        return getattr(resource, "serialization_page", None)

    state = serializers.SerializerMethodField()
    scope = core_serializers.GenericRelatedField(read_only=True)
    resource_uuid = serializers.UUIDField(
        read_only=True, source="backend_uuid", allow_null=True
    )
    resource_type = serializers.ReadOnlyField(source="backend_type")
    service_settings_uuid = serializers.UUIDField(
        read_only=True, source="scope.service_settings.uuid"
    )
    project = serializers.HyperlinkedRelatedField(
        lookup_field="uuid",
        view_name="project-detail",
        read_only=True,
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.ReadOnlyField(source="project.name")
    project_start_date = serializers.ReadOnlyField(source="project.start_date")
    project_end_date = serializers.ReadOnlyField(source="project.end_date")
    project_effective_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        source="project.end_date_with_grace",
        help_text="Effective project end date including grace period. After this date, resources are terminated, except resources of offerings that disable the grace period — those are terminated on the raw project end date.",
    )
    resource_effective_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        source="effective_end_date",
        help_text="The date this resource is scheduled to terminate: the earliest "
        "of its own end date and the project end date, each plus the grace "
        "length the offering resolves. Unset offering grace keeps a resource "
        "end date as a hard stop and inherits the project grace. "
        "grace_period_days 0, and disable_grace_period, use the raw project "
        "end date.",
    )
    project_is_in_grace_period = serializers.BooleanField(
        read_only=True,
        source="project.is_in_grace_period",
        help_text="True if the project is past its end date but still within "
        "the organization and project grace period. This is the project clock. "
        "is_in_grace_period is the clock this resource's offering resolves.",
    )
    is_in_grace_period = serializers.BooleanField(
        read_only=True,
        help_text="True when this resource is past a raw end date and still "
        "within the grace period its offering resolves. Independent of whether "
        "the resource is paused.",
    )
    grace_period_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        help_text="The last day of this resource's grace window. Empty when "
        "the offering gives it no grace period.",
    )
    project_end_date_requested_by = serializers.HyperlinkedRelatedField(
        source="project.end_date_requested_by",
        lookup_field="uuid",
        view_name="user-detail",
        read_only=True,
        allow_null=True,
    )
    project_description = serializers.ReadOnlyField(source="project.description")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_slug = serializers.ReadOnlyField(source="offering.slug")
    offering_backend_id = serializers.ReadOnlyField(source="offering.backend_id")
    parent_offering_uuid = serializers.UUIDField(
        read_only=True, source="offering.parent.uuid"
    )
    parent_offering_name = serializers.ReadOnlyField(source="offering.parent.name")
    parent_uuid = serializers.UUIDField(read_only=True, source="parent.uuid")
    parent_name = serializers.ReadOnlyField(source="parent.name")
    parent_offering_slug = serializers.ReadOnlyField(source="parent.slug")
    # If resource is usage-based, frontend would render button to show and report usage
    is_usage_based = serializers.ReadOnlyField(
        help_text="Returns True if the resource bills any component by usage under its plan.",
    )
    is_limit_based = serializers.ReadOnlyField(
        help_text="Returns True if the resource bills any component on user-adjustable limits under its plan.",
    )
    can_terminate = serializers.SerializerMethodField()
    report = ResourceReportField(read_only=True)
    username = serializers.SerializerMethodField()
    limit_usage = serializers.SerializerMethodField(
        help_text="Dictionary mapping limit-based component types to their consumed usage. "
        "Sums the ComponentUsage rows of the component's current period (the monthly "
        "billing period unless the component defines a longer limit_period), i.e. the "
        "period's high-watermark rather than the instantaneous current_usages value."
    )
    prepaid_total_component_types = serializers.SerializerMethodField(
        help_text="Component types whose limit_usage covers the whole subscription, "
        "so the UI shows their limit as the monthly limit times the months ordered. "
        "Empty unless the offering shows prepaid limits as a total "
        "(display_prepaid_limits_as_total)."
    )
    endpoints = NestedEndpointSerializer(many=True, read_only=True)
    available_actions = serializers.SerializerMethodField()
    limits = serializers.SerializerMethodField()
    display_limits = serializers.SerializerMethodField(
        help_text=_(
            "Resource option values shown as the limits of usage-based components. "
            "Display only: not stored in limits, billed or enforced."
        )
    )
    attributes = serializers.SerializerMethodField()
    current_usages = serializers.SerializerMethodField(
        help_text="Dictionary mapping component types to their latest reported usage amounts."
    )
    order_in_progress = serializers.SerializerMethodField(allow_null=True)
    creation_order = serializers.SerializerMethodField(allow_null=True)
    backend_metadata = serializers.SerializerMethodField()
    user_requires_reconsent = serializers.SerializerMethodField()

    def get_can_terminate(self, resource) -> bool:
        view = self.context["view"]
        page = self._page(resource)
        try:
            resources_permissions.user_can_terminate_resource(
                view.request,
                view,
                resource,
                role_index=page.role_index if page else None,
            )
        except APIException:
            return False
        except ObjectDoesNotExist:
            return False
        validator = core_validators.StateValidator(
            ResourceStates.OK, ResourceStates.ERRED
        )
        try:
            validator(resource)
        except APIException:
            return False

        try:
            structure_utils.check_customer_blocked_or_archived(resource.project)
        except ValidationError:
            return False

        return not check_pending_order_exists(resource)

    def get_username(self, resource) -> str | None:
        page = self._page(resource)
        if page and page.usernames is not None:
            return page.usernames.get(resource.offering_id)
        user = self.context["request"].user
        offering_user = accounts_models.OfferingUser.objects.filter(
            offering=resource.offering, user=user
        ).first()
        if offering_user:
            return offering_user.username

    @extend_schema_field(
        serializers.DictField(
            child=serializers.FloatField(),
            help_text="Dictionary mapping limit-based component types to their consumed usage. "
            "For monthly periods, maps from current_usages; for longer periods, aggregates historical usage.",
        )
    )
    def get_limit_usage(self, resource: resources_models.Resource) -> dict[str, float]:
        """
        Calculates and returns the consumption of limit-based components.
        Delegates to `get_current_period_usage`, which sums the `ComponentUsage`
        rows of each component's current period (monthly by default, or the
        component's own `limit_period` for quarterly/annual/total). This is the
        period high-watermark, shared with SLURM QoS policy enforcement — not the
        instantaneous `current_usages` value (which may be lower after usage
        drops mid-period).

        An offering with `display_prepaid_limits_as_total` also gets the usage
        of its prepaid components over the whole subscription, to set against
        the total limit the portal then shows.
        """
        if not resource.plan:
            return {}

        page = self._page(resource)
        usages = (
            page.period_usages.get(resource.id)
            if page and page.period_usages is not None
            else None
        )
        result = {}
        if resource.is_limit_based:
            result = usage_utils.get_current_period_usage(resource, usages=usages)
        if usage_utils.shows_prepaid_limits_as_total(resource.offering):
            result.update(usage_utils.get_prepaid_total_usage(resource, usages=usages))
        return result

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_prepaid_total_component_types(
        self, resource: resources_models.Resource
    ) -> list[str]:
        if not resource.plan or not usage_utils.shows_prepaid_limits_as_total(
            resource.offering
        ):
            return []
        return sorted(usage_utils.get_prepaid_total_types(resource))

    def get_available_actions(self, resource: resources_models.Resource) -> list[str]:
        return plugins.manager.get_available_resource_actions(resource)

    def get_limits(self, resource: resources_models.Resource) -> dict[str, float]:
        # float, not int: a component may allow fractional limits, and the
        # annotation is what the generated clients are typed from.
        return resource.limits

    @extend_schema_field(SpendingLimitStatusSerializer(many=True))
    def get_spending_limit_status(self, resource: resources_models.Resource):
        """Each spending limit with its usage so far, reset time and whether it is reached."""
        return SpendingLimitStatusSerializer(
            spending_limits.get_status(resource), many=True
        ).data

    def get_display_limits(
        self, resource: resources_models.Resource
    ) -> dict[str, float]:
        # Kept out of limits: clients read limits as the stored quantities
        # and send them back or compare them with a backend's (see display_limits).
        shown = display_limits.get_display_limits(
            resource.offering.resource_options, resource.options
        )
        if not shown:
            return {}
        stored = resource.limits or {}
        plan = resource.plan
        billed = {}
        if plan and plan.billing_mode in billing_mode.OVERRIDING_BILLING_MODES:
            # A plan may bill a component stored as usage-based by limit;
            # what it holds then is a quantity, not a quota to show.
            # resolve_for_resource reuses the prefetched offering components.
            billed = billing_mode.resolve_for_resource(resource).limit_components
        return {
            key: value
            for key, value in shown.items()
            if key not in billed and key not in stored
        }

    def get_attributes(self, resource: resources_models.Resource) -> dict:
        return resource.safe_attributes

    @extend_schema_field(
        serializers.DictField(
            child=serializers.FloatField(),
            help_text="Dictionary mapping component types to their latest reported usage amounts.",
        )
    )
    def get_current_usages(
        self, resource: resources_models.Resource
    ) -> dict[str, float]:
        return resource.current_usages

    @extend_schema_field(BackendMetadataSerializer)
    def get_backend_metadata(self, resource: resources_models.Resource):
        return resource.backend_metadata

    @extend_schema_field(OfferingAccountSettingsSerializer)
    def get_offering_account_settings(self, resource: resources_models.Resource):
        return resource.offering.account_settings

    @extend_schema_field(ResourceReleaseSettingsSerializer)
    def get_offering_release_settings(self, resource: resources_models.Resource):
        settings = catalog_releases.ReleaseSettings.of(resource.offering)
        return {
            "enabled": settings.enabled,
            "label": settings.label,
            "upgrade_policy": settings.upgrade_policy,
        }

    @extend_schema_field(serializers.DictField(child=serializers.IntegerField()))
    def get_api_key_counts(self, resource: resources_models.Resource) -> dict[str, int]:
        page = self._page(resource)
        if page and page.api_key_counts is not None:
            return page.api_key_counts.get(resource.id, {})
        return self._load_api_key_counts([resource])[resource.id]

    @extend_schema_field(
        serializers.DictField(child=ResourceOptionSecretStatusSerializer())
    )
    def get_option_secrets(self, resource: resources_models.Resource):
        page = getattr(resource, "serialization_page", None)
        if page and page.option_secrets is not None:
            statuses = page.option_secrets.get(resource.id, {})
        else:
            statuses = option_secrets.secret_statuses(resource)
        return serialize_secret_statuses(statuses)

    def get_has_api_keys(self, resource: resources_models.Resource) -> bool:
        # ConsumerResourceViewSet annotates this, so listing resources costs one
        # subquery instead of a query per row. The fallback is required rather than
        # defensive: this serializer is also instantiated on un-annotated instances
        # (marketplace_script tasks, action responses), where the attribute is absent.
        annotated = getattr(resource, "has_api_keys_annotation", None)
        if annotated is not None:
            return annotated
        return resource_api_keys.get().has_keys(resource)

    def get_user_requires_reconsent(self, resource: resources_models.Resource) -> bool:
        """Check if the current user needs to re-consent for this resource's offering."""
        page = self._page(resource)
        if page and page.requires_reconsent is not None:
            return page.requires_reconsent.get(resource.offering_id, False)

        if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            return False

        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return False

        user = request.user
        offering = resource.offering

        if (
            user.is_staff
            or user.is_support
            or not offering.plugin_options.get(
                "service_provider_can_create_offering_user", False
            )
            or not offering.has_terms_of_service()
        ):
            return False

        consent = catalog_models.UserOfferingConsent.objects.filter(
            user=user,
            offering=offering,
            revocation_date__isnull=True,
        ).first()

        if not consent:
            return True

        # Check if active ToS requires reconsent AND user's version is outdated
        active_tos = offering.terms_of_service_configs.filter(is_active=True).first()

        if not active_tos or not active_tos.requires_reconsent:
            return False

        return consent.version != active_tos.version

    @extend_schema_field(OrderDetailsSerializer)
    def get_order_in_progress(self, resource: resources_models.Resource):
        if not self._user_can_see_order_workflow(resource):
            return None
        if resource.order_in_progress:
            return OrderDetailsSerializer(
                instance=resource.order_in_progress, context=self.context
            ).data

    @extend_schema_field(OrderDetailsSerializer)
    def get_creation_order(self, resource: resources_models.Resource):
        if not self._user_can_see_order_workflow(resource):
            return None
        if resource.creation_order:
            return OrderDetailsSerializer(
                instance=resource.creation_order, context=self.context
            ).data

    def _user_can_see_order_workflow(self, resource: resources_models.Resource) -> bool:
        request = self.context.get("request")
        if not request or getattr(request, "user", None) is None:
            return True
        page = self._page(resource)
        return resources_utils.user_can_see_resource_order_workflow(
            request.user, resource, page.scopes if page else None
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._user_can_see_order_workflow(instance):
            for hidden in ("project_description",):
                data.pop(hidden, None)
        request = self.context.get("request")
        page = self._page(instance)
        if request and resources_utils.is_resource_project_only_viewer(
            getattr(request, "user", None), instance, page.scopes if page else None
        ):
            for hidden in resources_utils.RESOURCE_PROJECT_ONLY_HIDDEN_FIELDS:
                data.pop(hidden, None)
        if instance.project_id in self._read_only_only_project_ids():
            for hidden in self.READ_ONLY_GRANT_HIDDEN_FIELDS:
                data.pop(hidden, None)
            for order_field in ("creation_order", "order_in_progress"):
                if order_field in data:
                    data[order_field] = None
        return data

    # Backend details withheld from a reader whose only access to the
    # resource's project is a read-only grant (a call manager following what
    # the call allocated): providers put access instructions in ``report``,
    # ``attributes`` can carry user data, and the rest describes the backend.
    # The orders (``creation_order``, ``order_in_progress``) carry their cost
    # and are nulled for the same readers.
    READ_ONLY_GRANT_HIDDEN_FIELDS = (
        "report",
        "backend_metadata",
        "options",
        "attributes",
        "endpoints",
        "error_traceback",
    )

    def _read_only_only_project_ids(self) -> set:
        """Ids of the projects the requesting user reads solely through a
        read-only grant. Computed once per serializer tree; empty unless the
        view is serving one of the actions it opened to such grants."""
        cache_key = "read_only_only_resource_project_ids"
        if cache_key in self.context:
            return self.context[cache_key]
        request = self.context.get("request")
        view = self.context.get("view")
        hidden = set()
        if request is not None and is_read_only_project_action(view):
            hidden = get_read_only_only_project_ids(getattr(request, "user", None))
        self.context[cache_key] = hidden
        return hidden

    def get_state(self, resource: resources_models.Resource) -> ResourceStatesType:
        return resource.get_state_display()

    @extend_schema_field(serializers.ChoiceField(choices=OfferingStates.VALUES))
    def get_offering_state(self, resource: resources_models.Resource):
        return resource.offering.get_state_display()

    @extend_schema_field(OfferingComponentSerializer(many=True))
    def get_offering_components(self, resource: resources_models.Resource):
        """
        Get offering components with their billing type and limit period.

        Returns:
            list: List of offering components for the resource's offering
        """
        if not resource.offering_id:
            return []

        components = resource.offering.components.all()
        return OfferingComponentSerializer(
            components, many=True, context=self.context
        ).data

    def get_fields(self):
        fields = super().get_fields()
        if "attributes" in fields:
            fields["attributes"] = serializers.SerializerMethodField()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        request = self.context["request"]
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # error_traceback may contain stack frames, file paths, internal
        # state — staff/support only. Mirrors the OrderDetailsSerializer
        # convention.
        user = getattr(request, "user", None)
        if (
            not user or user.is_anonymous or not (user.is_staff or user.is_support)
        ) and "error_traceback" in fields:
            del fields["error_traceback"]

        keys = request.query_params.getlist(self.FIELDS_PARAM_NAME)
        for key in ("order_in_progress", "creation_order"):
            if keys and key not in keys and key in fields:
                del fields[key]
        return fields

    @extend_schema_field(
        serializers.DictField(child=serializers.DateField(), allow_null=True)
    )
    def get_renewal_date(self, resource: resources_models.Resource):
        """
        Calculate renewal dates for all limit-based components in the resource's offering.

        Returns a dictionary mapping component types to their next renewal dates.
        The renewal date is the first day of the month when the next invoice item
        for each component would be created by the billing service.

        Returns:
            dict: Mapping of component_type -> renewal_date for limit-based components
            None: If no limit-based components exist
        """
        # Check if resource has an offering with limit-based components
        if not resource.offering_id:
            return None

        # Resolve through the resource's plan: a usage plan has no renewal dates
        # for the builtin components even though they are stored as LIMIT.
        limit_components_data = [
            (effective.type, effective.limit_period)
            for effective in billing_mode.resolve_for_resource(
                resource
            ).components.values()
            if effective.billing_type == BillingTypes.LIMIT and effective.limit_period
        ]

        if not limit_components_data:
            return None

        # Calculate renewal date for each component using the fetched data
        renewal_dates = {}

        for component_type, limit_period in limit_components_data:
            renewal_date = self._calculate_renewal_date_for_period(limit_period)
            if renewal_date:
                renewal_dates[component_type] = renewal_date

        return renewal_dates

    def _calculate_renewal_date_for_period(self, limit_period):
        """
        Calculate the next renewal date for a specific limit period.

        Args:
            limit_period: The billing period (MONTH, QUARTERLY, ANNUAL, TOTAL)

        Returns:
            date: Next renewal date, or None for TOTAL periods
        """
        now = timezone.now().date()
        if limit_period == LimitPeriods.MONTH:
            # Monthly billing: next month's first day
            return (now + relativedelta(months=1)).replace(day=1)

        elif limit_period == LimitPeriods.QUARTERLY:
            # Quarterly billing: first day of next quarter
            # Quarters start in January, April, July, October
            current_quarter = ((now.month - 1) // 3) + 1
            if current_quarter == 4:
                # Q4 -> Q1 next year
                return datetime.date(now.year + 1, 1, 1)
            else:
                # Move to next quarter
                next_quarter_month = current_quarter * 3 + 1
                return datetime.date(now.year, next_quarter_month, 1)

        elif limit_period == LimitPeriods.ANNUAL:
            # Annual billing: first day of next year
            return datetime.date(now.year + 1, 1, 1)

        elif limit_period == LimitPeriods.TOTAL:
            # No renewal for total limits
            return None
        else:
            return None


class ResourceReallocateLimitsResponseSerializer(serializers.Serializer):
    source_order_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the source order for limit reallocation"
    )
    target_order_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        read_only=True,
        help_text="List of UUIDs for target orders receiving the reallocated limits",
    )


class ReleaseChangelogSerializer(serializers.Serializer):
    version = serializers.CharField()
    released_at = serializers.DateTimeField(allow_null=True)
    changelog = serializers.CharField(help_text="Markdown.")


class ResourceReleaseSerializer(ReleaseChangelogSerializer):
    uuid = serializers.UUIDField()
    status = serializers.ChoiceField(
        choices=catalog_models.OfferingRelease.Statuses.CHOICES
    )
    stability = serializers.SerializerMethodField()

    @extend_schema_field(
        serializers.ChoiceField(choices=catalog_releases.STABILITY_CHOICES)
    )
    def get_stability(self, release) -> str:
        return catalog_releases.parse(release.version).stability


class ResourceReleaseTargetSerializer(ResourceReleaseSerializer):
    is_upgrade = serializers.SerializerMethodField()
    included_releases = serializers.SerializerMethodField()

    def get_is_upgrade(self, release) -> bool:
        current = self.context["current"]
        if not current:
            return True
        try:
            return (
                catalog_releases.parse(release.version).key
                > catalog_releases.parse(current).key
            )
        except ValueError:
            return True

    @extend_schema_field(ReleaseChangelogSerializer(many=True))
    def get_included_releases(self, release):
        """The releases the move brings in, oldest first, with their changelogs."""
        return ReleaseChangelogSerializer(
            catalog_releases.releases_between(
                self.context["releases"], self.context["current"], release
            ),
            many=True,
        ).data


class ResourceReleaseTargetsSerializer(serializers.Serializer):
    current_version = serializers.CharField(
        help_text="The release the resource runs; empty when none."
    )
    current = ResourceReleaseSerializer(
        allow_null=True,
        help_text="The offering's release the resource runs, if the offering "
        "still has it.",
    )
    pending_version = serializers.CharField(
        help_text="The release an unfinished order moves the resource to; empty "
        "when none."
    )
    settings = ResourceReleaseSettingsSerializer()
    targets = ResourceReleaseTargetSerializer(
        many=True, help_text="The releases the resource may move to, newest first."
    )
    change_refusal = serializers.CharField(
        allow_blank=True,
        help_text="Why the resource cannot move to another release now: the "
        "offering's rules, its integration, the resource's state or an "
        "unfinished change. Empty when it can move to one of the targets.",
    )


class ResourceSwitchReleaseSerializer(serializers.Serializer):
    release_version = serializers.CharField(
        max_length=100, help_text="Version of the release to move the resource to."
    )
    request_comment = serializers.CharField(
        required=False, allow_blank=True, write_only=True
    )


class ResourceSwitchPlanSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("plan",)

    plan = PublicPlanField(
        lookup_field="uuid",
        lookup_url_kwarg="plan_uuid",
        view_name="marketplace-public-offering-plan-detail",
        queryset=catalog_models.Plan.objects.all(),
        required=True,
    )

    def validate(self, attrs):
        plan: catalog_models.Plan = attrs["plan"]
        resource: resources_models.Resource = self.context["view"].get_object()

        if plan.offering != resource.offering:
            raise rf_exceptions.ValidationError(
                {"plan": _("Plan is not available for this offering.")}
            )

        validate_plan(plan)

        if plan.unit != resource.plan.unit:
            raise rf_exceptions.ValidationError(
                {"plan": _("Billing period of new plan must match the old one.")}
            )

        self._validate_limits_for_target_plan(resource, plan)

        return attrs

    @staticmethod
    def _validate_limits_for_target_plan(resource, plan):
        """A limit plan bills the resource's current limits from the switch.

        A resource created under a usage plan may carry no limits at all,
        so the switch is refused until the provider has set quotas.
        """
        target = billing_mode.resolve_plan(plan)
        current = billing_mode.resolve_for_resource(resource)
        newly_limited = target.limit_types - current.limit_types
        if not newly_limited:
            return
        limit_plan_validator = plugins.manager.get_limit_plan_validator(
            plan.offering.type
        )
        if limit_plan_validator is None:
            return
        try:
            limit_plan_validator(resource.limits or {})
        except rf_exceptions.ValidationError as e:
            raise rf_exceptions.ValidationError(
                {
                    "plan": _(
                        "The selected plan bills the resource limits, but the "
                        "current limits are incomplete (%s). Ask the service "
                        "provider to set quotas before switching."
                    )
                    % "; ".join(str(m) for m in e.detail)
                }
            )


class ResourceUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = (
            "name",
            "description",
            "end_date",
        )

    def validate_end_date(self, end_date):
        """
        Comprehensive validation for the end_date field.

        This method layers validation checks:
        1. It first enforces the strict rule that prepaid resources cannot have their
           end_date modified directly via this serializer.
        2. If that passes, it calls the generic utility function to validate against
           offering-specific rules defined in plugin_options.
        """
        # We need the resource instance to perform validation.
        # If it's not available (e.g., on create, though this is an update serializer),
        # we can't perform these checks.
        if not self.instance:
            return end_date

        # Editing a resource does not reach its end date: that takes the
        # permission set_end_date checks, on either side, and everyone else
        # asks through an end date change request.
        if end_date != self.instance.end_date and not has_permission_on_any_source(
            self.context["request"],
            PermissionEnum.SET_RESOURCE_END_DATE,
            self.instance,
            ["project.customer", "project", "offering.customer", "offering"],
        ):
            raise PermissionDenied(
                _("You do not have permission to change the end date of this resource.")
            )

        if not end_date:
            return end_date  # Allowing end_date to be cleared is valid

        if end_date < timezone.localdate():
            raise serializers.ValidationError(
                _("End date cannot be earlier than the current date.")
            )

        resource: resources_models.Resource = self.instance

        if resource and resource.offering.components.filter(is_prepaid=True).exists():
            # Check if the end_date is actually being changed.
            # No error if the user submits the same end_date.
            if resource.end_date != end_date:
                raise serializers.ValidationError(
                    _(
                        "Direct modification of the end date is not allowed for prepaid resources. "
                        "Please use the 'renew' action to extend the subscription."
                    )
                )

        # The utility function handles all other cases (max offset, required date, etc.)
        # Termination offsets are measured from the creation order's start_date
        # when provisioning was delayed, same as at order creation time.
        creation_order = resource.creation_order
        end_date = validate_end_date(
            offering=resource.offering,
            created_date=timezone.localdate(resource.created),
            end_date=end_date,
            start_date=creation_order.start_date if creation_order else None,
            project_end_date=resource.project.end_date if resource.project else None,
        )
        return end_date

    def save(self, **kwargs):
        """
        Custom save method to handle setting the 'end_date_requested_by' field
        and logging correctly.

        This method relies on the `validate_end_date` to have already performed
        all necessary checks. It only handles the database update.
        """
        resource = cast(resources_models.Resource, self.instance)
        user = self.context["request"].user

        # Get values from validated_data, which has passed all checks.
        new_name = self.validated_data.get("name", resource.name)
        new_description = self.validated_data.get("description", resource.description)
        new_end_date = self.validated_data.get("end_date")

        updated_fields = []
        if resource.name != new_name:
            resource.name = new_name
            updated_fields.append("name")

        if resource.description != new_description:
            resource.description = new_description
            updated_fields.append("description")

        if resource.end_date != new_end_date:
            resource.end_date = new_end_date
            resource.end_date_requested_by = user
            updated_fields.extend(["end_date", "end_date_requested_by"])
            # Log the event only if the date actually changed.
            resources_log.log_resource_end_date_has_been_updated(resource, user)

        if updated_fields:
            resource.save(update_fields=updated_fields)

        return resource


class ResourceRenewSerializer(serializers.Serializer):
    """
    Serializer for validating the payload of a prepaid resource renewal action.
    """

    extension_months = serializers.IntegerField(
        min_value=1,
        max_value=MAX_RENEWAL_MONTHS,
        help_text=_("Number of months to extend the subscription by."),
    )
    limits = LimitsField(
        required=False,
        help_text=_(
            "Optional new limits for the resource; components left out keep "
            "their current limits. A raised prepaid limit is also charged for "
            "the rest of the current term. A renewal that only lowers limits "
            "gets no credit; if the offering's renewal_limit_decrease_policy is "
            "stretch_paid_term, the value already paid for the rest of the term "
            "is spread over the lower limits and the extension starts when it "
            "runs out."
        ),
    )
    request_comment = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_("Optional comment for the renewal request."),
    )
    attachment = serializers.FileField(
        required=False,
        help_text=_("Optional PDF attachment for the renewal request."),
    )

    def validate(self, attrs):
        """
        Ensure the resource is a renewable prepaid resource and validate renewal
        duration constraints from the offering component.
        """
        resource: resources_models.Resource = self.context["resource"]
        prepaid_components = resource.offering.components.filter(is_prepaid=True)
        if not prepaid_components.exists():
            raise serializers.ValidationError(
                _("This action is only available for prepaid resources.")
            )
        extension_months = attrs.get("extension_months")
        if extension_months is not None:
            for component in prepaid_components:
                _validate_renewal_duration_against_component(
                    extension_months, component, "extension_months"
                )
        return attrs


class ResourceEndDateUpdateMixin:
    """Write the end date and who set it, and nothing else.

    A full save would write back every field of the resource as the view loaded
    it, undoing whatever a concurrent request, such as the agent reporting the
    resource OK, changed in between.
    """

    def update(self, instance, validated_data):
        update_fields = ["end_date_requested_by"]
        if "end_date" in validated_data:
            instance.end_date = validated_data["end_date"]
            update_fields.append("end_date")
        instance.end_date_requested_by = self.context["request"].user
        instance.save(update_fields=update_fields)
        return instance


class ResourceEndDateByProviderSerializer(
    ResourceEndDateUpdateMixin, serializers.ModelSerializer
):
    """Deprecated: Use ResourceEndDateSerializer instead."""

    class Meta:
        model = resources_models.Resource
        fields = ("end_date",)

    def validate_end_date(self, end_date):
        if not end_date:
            return
        invoice_threshold = timezone.localdate() - datetime.timedelta(days=90)
        if hooks.has_recent_invoice_items(self.instance, invoice_threshold):
            raise serializers.ValidationError(
                _(
                    "Service provider can not set end date of the resource which has been used for the last 90 days."
                )
            )

        min_end_date = timezone.localdate() + datetime.timedelta(days=7)
        if end_date < min_end_date:
            raise serializers.ValidationError(
                _("Please set at least 7 days in advance.")
            )
        return end_date


class ResourceEndDateSerializer(
    ResourceEndDateUpdateMixin, serializers.ModelSerializer
):
    """Direct end-date write for holders of SET_RESOURCE_END_DATE.

    A set date uses the same bounds as resource PATCH and end-date change
    request approval (not before today, not after the project end date, within
    the offering termination limits). Clearing the date stays allowed. There is
    no minimum lead time: the 7-day rule belongs only to the deprecated
    provider serializer.
    """

    class Meta:
        model = resources_models.Resource
        fields = ("end_date",)

    def validate(self, attrs):
        end_date = attrs.get("end_date")
        if end_date and self.instance:
            resources_utils.validate_end_date_for_resource(self.instance, end_date)
        return attrs


class ResourceBackendMetadataSerializer(serializers.ModelSerializer):
    backend_metadata = serializers.JSONField(required=True)

    class Meta:
        model = resources_models.Resource
        fields = ("backend_metadata",)


class ResourceEndpointSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Name of the access endpoint")
    url = serializers.CharField(
        max_length=200,
        validators=[BackendURLValidator()],
        help_text="URL of the access endpoint",
    )


class ResourceEndpointsSerializer(serializers.Serializer):
    endpoints = ResourceEndpointSerializer(
        many=True, help_text="Access endpoints to set on the resource"
    )


class ResourceUpdateLimitsSerializer(serializers.ModelSerializer):
    class Meta:
        model = orders_models.Order
        fields = ("limits", "request_comment", "attachment")

    limits = LimitsField(required=True)
    attachment = serializers.FileField(
        required=False,
        help_text=_("Optional PDF attachment for the limit update request."),
    )


# Who ResourceLimitChangeRequestCreateSerializer.validate_resource lets ask.
# Change the two together.
REQUESTS_LIMIT_CHANGE = access.custom(
    "A caller other than staff and support, for a resource their roles reach, "
    f"who holds {PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE.value} on its "
    "project or organization. A personal access token needs that permission "
    "among its scopes and a binding that reaches the resource. Refused with "
    "400 to who may change the limits directly: who holds both "
    f"{PermissionEnum.UPDATE_RESOURCE_LIMITS.value} and "
    f"{PermissionEnum.CREATE_ORDER.value} on the resource's project or its "
    "organization."
)


class ResourceLimitChangeRequestCreateSerializer(serializers.ModelSerializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=resources_models.Resource.objects.all(),
    )
    state = serializers.CharField(source="get_state_display", read_only=True)
    uuid = serializers.UUIDField(read_only=True)
    # The model field is a bare JSONField, so without this any JSON value at all
    # reached approve() and on into validate_limits. Typed like every other
    # limit payload; precision is settled per component in validate_limits.
    requested_limits = serializers.DictField(
        child=LimitValueField(min_value=0), required=True
    )

    class Meta:
        model = resources_models.ResourceLimitChangeRequest
        fields = ("resource", "requested_limits", "uuid", "state")

    def validate_resource(self, resource):
        user = self.context["request"].user
        if user.is_staff or user.is_support:
            raise serializers.ValidationError(
                _(
                    "Staff and support users should use resource edit "
                    "instead of creating a request."
                )
            )
        # Checked first, so nothing below reveals anything about a resource the
        # user cannot see.
        accessible = filter_queryset_for_user(
            resources_models.Resource.objects.filter(pk=resource.pk),
            user,
        )
        # A personal access token reaches only the resources its bindings do.
        accessible = PATScopeListFilter().filter_queryset(
            self.context["request"], accessible, self.context.get("view")
        )
        if not accessible.exists():
            raise serializers.ValidationError(
                _("You don't have access to this resource.")
            )
        if not resources_utils.offering_allows_limit_change_requests(resource.offering):
            raise serializers.ValidationError(
                _("This offering does not accept limit change requests.")
            )
        # Changing limits directly also submits an order, so a user is only
        # redirected to that route when they can do both. Holding the limits
        # permission alone leaves the request flow as their way forward,
        # otherwise they would have no route at all.
        # The user's roles, not the request, deliberately: a True answer only
        # refuses the request, so a token's limits cannot be widened here, and
        # the direct route applies them on its own.
        can_update_directly = (
            has_permission(
                user, PermissionEnum.UPDATE_RESOURCE_LIMITS, resource.project
            )
            or has_permission(
                user, PermissionEnum.UPDATE_RESOURCE_LIMITS, resource.project.customer
            )
        ) and (
            has_permission(user, PermissionEnum.CREATE_ORDER, resource.project)
            or has_permission(
                user, PermissionEnum.CREATE_ORDER, resource.project.customer
            )
        )
        if can_update_directly:
            raise serializers.ValidationError(
                _(
                    "You have permission to change resource limits directly. "
                    "Use update limits instead of creating a request."
                )
            )
        # Asking is a permission of its own, so a role left without the direct
        # one -- an awarded project's, whose limits the call decides -- is not
        # handed a second way in. Checked on the request, so a token's scopes
        # and bindings apply.
        if not any(
            has_permission(
                self.context["request"],
                PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE,
                scope,
            )
            for scope in (resource.project, resource.project.customer)
        ):
            raise PermissionDenied(
                _("You do not have permission to request a limit change.")
            )
        return resource

    def validate_requested_limits(self, value):
        if not value:
            raise serializers.ValidationError(_("Requested limits must not be empty."))
        return value

    def validate(self, attrs):
        resource = attrs.get("resource")
        user = self.context["request"].user
        if (
            resource
            and resources_models.ResourceLimitChangeRequest.objects.filter(
                resource=resource,
                created_by=user,
                state=ReviewStates.PENDING,
            ).exists()
        ):
            raise serializers.ValidationError(
                _("You already have a pending limit change request for this resource.")
            )
        if (
            resource
            and "requested_limits" in attrs
            and not orders_permissions.may_lower_increase_only_limits(
                self.context["request"], resource
            )
        ):
            # Checked again on approval, against the limits held by then.
            resources_utils.validate_requested_limit_increase_only(
                resource, attrs["requested_limits"]
            )
        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        validated_data["state"] = ReviewStates.PENDING
        return super().create(validated_data)


# Who ResourceEndDateChangeRequestCreateSerializer.validate_resource lets ask.
# Change the two together.
REQUESTS_END_DATE_CHANGE = access.custom(
    "A caller other than staff and support, for a resource their roles reach, "
    f"who holds {PermissionEnum.REQUEST_RESOURCE_END_DATE_CHANGE.value} on its "
    "project or organization. A personal access token needs that permission "
    "among its scopes and a binding that reaches the resource. Refused with "
    "400 to who may set the end date directly: who holds "
    f"{PermissionEnum.SET_RESOURCE_END_DATE.value} on the resource's project or "
    "its organization."
)


class ResourceEndDateChangeRequestCreateSerializer(serializers.ModelSerializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=resources_models.Resource.objects.all(),
    )
    state = serializers.CharField(source="get_state_display", read_only=True)
    uuid = serializers.UUIDField(read_only=True)

    class Meta:
        model = resources_models.ResourceEndDateChangeRequest
        fields = ("resource", "requested_end_date", "comment", "uuid", "state")

    def validate_resource(self, resource):
        user = self.context["request"].user
        if user.is_staff or user.is_support:
            raise serializers.ValidationError(
                _(
                    "Staff and support users should use resource edit "
                    "instead of creating a request."
                )
            )
        # Checked first, so nothing below reveals anything about a resource the
        # user cannot see.
        accessible = filter_queryset_for_user(
            resources_models.Resource.objects.filter(pk=resource.pk),
            user,
        )
        # A personal access token reaches only the resources its bindings do.
        accessible = PATScopeListFilter().filter_queryset(
            self.context["request"], accessible, self.context.get("view")
        )
        if not accessible.exists():
            raise serializers.ValidationError(
                _("You don't have access to this resource.")
            )
        if not resources_utils.offering_allows_end_date_change_requests(
            resource.offering
        ):
            raise serializers.ValidationError(
                _("This offering does not accept end date change requests.")
            )
        # Mirrors permissions.user_can_set_end_date_as_consumer: this permission
        # writes the date directly, so a request would be an approval the user
        # could grant themselves. Everyone else asks. The user's roles, not the
        # request, deliberately: a True answer only refuses the request, so a
        # token's limits cannot be widened here.
        if any(
            has_permission(user, PermissionEnum.SET_RESOURCE_END_DATE, scope)
            for scope in (resource.project, resource.project.customer)
        ):
            raise serializers.ValidationError(
                _(
                    "You have permission to change the resource end date directly. "
                    "Use set end date instead of creating a request."
                )
            )
        # Asking is a permission of its own, as for limit change requests.
        # Checked on the request, so a token's scopes and bindings apply.
        if not any(
            has_permission(
                self.context["request"],
                PermissionEnum.REQUEST_RESOURCE_END_DATE_CHANGE,
                scope,
            )
            for scope in (resource.project, resource.project.customer)
        ):
            raise PermissionDenied(
                _("You do not have permission to request an end date change.")
            )
        return resource

    def validate(self, attrs):
        resource = attrs.get("resource")
        requested_end_date = attrs.get("requested_end_date")
        user = self.context["request"].user

        if resource and requested_end_date:
            if resource.end_date == requested_end_date:
                raise serializers.ValidationError(
                    _("Requested end date is identical to the current end date.")
                )
            resources_utils.validate_end_date_for_resource(resource, requested_end_date)

        if (
            resource
            and resources_models.ResourceEndDateChangeRequest.objects.filter(
                resource=resource,
                created_by=user,
                state=ReviewStates.PENDING,
            ).exists()
        ):
            raise serializers.ValidationError(
                _(
                    "You already have a pending end date change request "
                    "for this resource."
                )
            )
        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        validated_data["state"] = ReviewStates.PENDING
        return super().create(validated_data)


class ResourceEndDateChangeRequestSerializer(serializers.HyperlinkedModelSerializer):
    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "resource__project__customer",
            "resource__offering",
            "created_by",
            "reviewed_by",
        )

    state = serializers.CharField(source="get_state_display", read_only=True)
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )
    offering_name = serializers.CharField(
        read_only=True, source="resource.offering.name"
    )
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name", allow_null=True
    )
    created_by_uuid = serializers.UUIDField(
        read_only=True, source="created_by.uuid", allow_null=True
    )
    reviewed_by_full_name = serializers.CharField(
        read_only=True, source="reviewed_by.full_name", allow_null=True
    )
    reviewed_by_uuid = serializers.UUIDField(
        read_only=True, source="reviewed_by.uuid", allow_null=True
    )
    current_end_date = serializers.DateField(
        read_only=True, source="resource.end_date", allow_null=True
    )

    class Meta:
        model = resources_models.ResourceEndDateChangeRequest
        fields = (
            "url",
            "uuid",
            "state",
            "resource",
            "resource_uuid",
            "resource_name",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "requested_end_date",
            "current_end_date",
            "comment",
            "created",
            "created_by_uuid",
            "created_by_full_name",
            "reviewed_at",
            "reviewed_by_uuid",
            "reviewed_by_full_name",
            "review_comment",
            "backend_id",
        )
        read_only_fields = ("backend_id",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-end-date-change-request-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
        }


class ResourceEndDateChangeRequestBackendIDSerializer(serializers.ModelSerializer):
    """Lets an external approval system record its own identifier on a request."""

    class Meta:
        model = resources_models.ResourceEndDateChangeRequest
        fields = ("backend_id",)


class ResourceLimitChangeRequestSerializer(serializers.HyperlinkedModelSerializer):
    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "resource__project__customer",
            "resource__offering",
            "created_by",
            "reviewed_by",
        )

    state = serializers.CharField(source="get_state_display", read_only=True)
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )
    offering_name = serializers.CharField(
        read_only=True, source="resource.offering.name"
    )
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name", allow_null=True
    )
    created_by_uuid = serializers.UUIDField(
        read_only=True, source="created_by.uuid", allow_null=True
    )
    reviewed_by_full_name = serializers.CharField(
        read_only=True, source="reviewed_by.full_name", allow_null=True
    )
    reviewed_by_uuid = serializers.UUIDField(
        read_only=True, source="reviewed_by.uuid", allow_null=True
    )
    current_limits = serializers.DictField(read_only=True, source="resource.limits")

    class Meta:
        model = resources_models.ResourceLimitChangeRequest
        fields = (
            "url",
            "uuid",
            "state",
            "resource",
            "resource_uuid",
            "resource_name",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "requested_limits",
            "current_limits",
            "created",
            "created_by_uuid",
            "created_by_full_name",
            "reviewed_at",
            "reviewed_by_uuid",
            "reviewed_by_full_name",
            "review_comment",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-limit-change-request-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
        }


class ResourceReallocateTargetSerializer(serializers.Serializer):
    resource_uuid = serializers.UUIDField(required=True)
    allocated_limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=True,
    )


class ResourceReallocateLimitsSerializer(serializers.Serializer):
    limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=True,
    )

    targets = ResourceReallocateTargetSerializer(many=True, required=True)


class ResourceBackendIDSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("backend_id",)


class ResourceEffectiveIDSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("effective_id",)


class ResourceSlugSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("slug",)

    def validate_slug(self, value):
        core_serializers.validate_unique_slug(
            resources_models.Resource, value, self.instance
        )
        return value


class ResourceDownscaledSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("downscaled",)


class ResourcePausedSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("paused",)


class ResourceRestrictMemberAccessSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("restrict_member_access",)


class ResourceVersionSerializer(serializers.Serializer):
    """Serializer for reversion Version objects for Resource history."""

    id = serializers.IntegerField()
    revision_date = serializers.DateTimeField(source="revision.date_created")
    revision_user = serializers.SerializerMethodField()
    revision_comment = serializers.CharField(
        source="revision.comment", allow_blank=True
    )
    serialized_data = serializers.SerializerMethodField()

    def get_revision_user(self, obj) -> dict | None:
        user = obj.revision.user
        if user:
            return {
                "uuid": user.uuid,
                "username": user.username,
                "full_name": user.full_name,
            }
        return None

    def get_serialized_data(self, obj) -> dict:
        return json.loads(obj.serialized_data)[0]["fields"]


class ResourceOptionsSerializer(serializers.ModelSerializer):
    # Pre-shared keys sent with the option values, by option name; set when the
    # options are validated.
    option_secrets = None

    class Meta:
        model = resources_models.Resource
        fields = ("options",)

    @property
    def is_provider_update(self):
        """The provider's direct update, which may change an IPsec provider end."""
        view = self.context.get("view")
        return getattr(view, "action", None) == "update_options_direct"

    def validate_options(self, attrs):
        # The model field is a nullable JSONField, so DRF lets null and any
        # JSON value through to here; only an object of option values is an
        # update.
        if not isinstance(attrs, dict):
            raise serializers.ValidationError(
                _("Options must be an object of option values.")
            )
        resource: resources_models.Resource = self.instance
        attrs = catalog_releases.check_options_keep_release(resource.options, attrs)
        resource_options = resource.offering.resource_options
        if not resource_options or not resource_options.get("options"):
            raise serializers.ValidationError(
                "Metadata for resource options is not defined."
            )

        if (
            orders_models.Order.objects.filter(
                resource=resource,
                state__in=(
                    OrderStates.PENDING_CONSUMER,
                    OrderStates.PENDING_PROVIDER,
                    OrderStates.EXECUTING,
                ),
            )
            .filter(
                Q(attributes__new_options__isnull=False)
                | Q(attributes__old_options__isnull=False)
            )
            .exists()
        ):
            raise IncorrectStateException(
                _("There's a pending order for changing resource options.")
            )

        options = resource_options["options"]
        hidden = get_hidden_options(options, {**(self.instance.options or {}), **attrs})
        submitted = attrs
        # Store the values as validate_options returns them, transformed, and
        # check those for uniqueness, as they are what other resources hold.
        attrs = validate_options(
            model_lists.selection_options(resource.offering, options),
            attrs,
            optional=True,
            hidden=hidden,
            # An IPsec option keeps its provider end, and is checked against
            # the networks of the order options the resource was created with.
            stored={**(resource.attributes or {}), **(resource.options or {})},
            trust_provider_end=self.is_provider_update,
        )
        # A customer may send a new secret with the values; the view
        # stores it encrypted once the change is accepted.
        self.option_secrets = get_submitted_secrets(options, submitted, hidden)
        model_lists.validate_selection(resource.offering, attrs)
        attrs = option_references.check_resource_references(
            options,
            attrs,
            resource.project,
            provider=resource.offering.customer,
            # A customer refers only to resources it can see; the provider
            # to its own offerings' resources in the resource's scope.
            user=None
            if self.is_provider_update
            or getattr(self.context.get("view"), "acts_as_provider", False)
            else getattr(self.context.get("request"), "user", None),
            stored=resource.options,
        )
        self._validate_unique_options(attrs)
        return strip_hidden_options(
            options, {**(self.instance.options or {}), **attrs}, hidden
        )

    def _validate_unique_options(self, values):
        # Only values that change are checked, as at provider approval: a
        # client may send the whole option set, and a value the resource
        # already holds, even one it shares with another resource from before
        # the option was made unique, must not block the change.
        resource: resources_models.Resource = self.instance
        current = resource.options or {}
        orders_unique_options.validate_unique_options(
            resource.offering,
            resource.offering.resource_options.get("options"),
            {key: value for key, value in values.items() if current.get(key) != value},
            "options",
            exclude_resource=resource,
        )

    def lock_and_validate_unique_options(self):
        """Re-check the submitted values under the offering lock.

        Must run inside the transaction that writes them: the resource update
        below, or the update order that carries them when the offering changes
        options through orders.
        """
        resource: resources_models.Resource = self.instance
        orders_unique_options.lock_offering_for_unique_options(
            resource.offering, resource.offering.resource_options.get("options")
        )
        submitted = self.initial_data.get("options")
        if isinstance(submitted, dict):
            self._validate_unique_options(
                {
                    key: value
                    for key, value in self.validated_data.get("options", {}).items()
                    if key in submitted
                }
            )

    def update(self, instance, validated_data):
        with transaction.atomic():
            self.lock_and_validate_unique_options()
            # Saved over the row as it is under the lock: a change to the model
            # selection is told to the resource's keys by comparing it with the
            # stored one, which a concurrent update may have changed since the
            # instance was read.
            locked = resources_models.Resource.objects.select_for_update().get(
                pk=instance.pk
            )
            return super().update(locked, validated_data)


class ResourceOfferingSerializer(serializers.ModelSerializer):
    class Meta:
        model = catalog_models.Offering
        fields = ("name", "uuid")


class ResourcePlanPeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.ResourcePlanPeriod
        fields = ("uuid", "plan_name", "plan_uuid", "start", "end", "components")

    plan_name = serializers.ReadOnlyField(source="plan.name")
    plan_uuid = serializers.UUIDField(read_only=True, source="plan.uuid")
    components = BaseComponentUsageSerializer(source="current_components", many=True)


class ImportResourceSerializer(serializers.Serializer):
    backend_id = serializers.CharField(help_text="Backend identifier of the resource")
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        slug_field="uuid",
        help_text="Target project for the resource",
    )
    plan = serializers.SlugRelatedField(
        queryset=catalog_models.Plan.objects.all(), slug_field="uuid", required=False
    )
    # The field contains optional data required for importing resources in different plugins
    # For example, tenant_uuid is expected for successful linking cluster to an OpenStack tenant
    # A callable default stays out of the schema: the Python client cannot read
    # `default: {}` on a nullable object and drops ImportResourceRequest.
    additional_details = serializers.JSONField(
        required=False,
        allow_null=True,
        default=dict,
        write_only=True,
    )

    def validate_additional_details(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError(_("A JSON object is expected."))
        return value

    def get_fields(self):
        fields = super().get_fields()

        request = self.context["request"]
        user = request.user
        fields["project"].queryset = filter_queryset_for_user(
            fields["project"].queryset, user
        )
        return fields


class ResourceTeamMemberSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    """One row per user with their direct Resource roles plus a nested
    list of their per-ResourceProject grants under THIS resource. Mirrors
    structure.serializers.CustomerUserSerializer.

    ``roles`` carries every resource-scope grant; the scalar
    ``role_name``/``role_uuid``/``expiration_time`` reflect the first
    grant only and are kept for backward compatibility.
    """

    expiration_time = serializers.SerializerMethodField()
    resource_projects = serializers.SerializerMethodField()
    role_name = serializers.SerializerMethodField()
    role_uuid = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()

    class Meta:
        model = core_models.User
        fields = [
            "url",
            "uuid",
            "username",
            "full_name",
            "email",
            "image",
            "role_name",
            "role_uuid",
            "roles",
            "expiration_time",
            "resource_projects",
        ]
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def _get_resource_permissions(self, user):
        # Prefer the per-user grants the view bulk-loaded into context; fall
        # back to a per-user query for callers that did not prefetch.
        by_user = self.context.get("resource_roles_by_user")
        if by_user is not None:
            return by_user.get(user.id, [])
        resource = self.context["resource"]
        return list(
            permission_models.UserRole.objects.filter(
                content_type=ContentType.objects.get_for_model(
                    resources_models.Resource
                ),
                object_id=resource.id,
                user=user,
                is_active=True,
            )
            .select_related("role")
            .order_by("role__name")
        )

    def _get_resource_permission(self, user):
        permissions = self._get_resource_permissions(user)
        return permissions[0] if permissions else None

    def get_role_name(self, user) -> str | None:
        permission = self._get_resource_permission(user)
        return permission and permission.role.name

    def get_role_uuid(self, user) -> str | None:
        permission = self._get_resource_permission(user)
        return permission and permission.role.uuid.hex

    @extend_schema_field(NestedResourceRolePermissionSerializer(many=True))
    def get_roles(self, user):
        return NestedResourceRolePermissionSerializer(
            self._get_resource_permissions(user), many=True, context=self.context
        ).data

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_expiration_time(self, user):
        permission = self._get_resource_permission(user)
        return permission and permission.expiration_time

    @extend_schema_field(NestedResourceProjectPermissionSerializer(many=True))
    def get_resource_projects(self, user):
        # Prefer the per-user grants the view bulk-loaded (with their
        # generic-FK scope primed); fall back to a per-user query otherwise.
        by_user = self.context.get("rp_roles_by_user")
        if by_user is not None:
            grants = by_user.get(user.id, [])
        else:
            resource = self.context["resource"]
            rp_ids = resource_projects_models.ResourceProject.available_objects.filter(
                resource=resource
            ).values_list("id", flat=True)
            grants = permission_models.UserRole.objects.filter(
                content_type=ContentType.objects.get_for_model(
                    resource_projects_models.ResourceProject
                ),
                object_id__in=rp_ids,
                user=user,
                is_active=True,
            ).select_related("role")
        return NestedResourceProjectPermissionSerializer(
            grants, many=True, context=self.context
        ).data


class ResourceTerminateSerializer(serializers.Serializer):
    attributes = serializers.JSONField(
        label=_("Termination attributes"),
        required=False,
        help_text="Optional attributes/parameters to pass to the termination operation",
    )


class ResourceSetStateErredSerializer(serializers.ModelSerializer):
    class Meta:
        model = resources_models.Resource
        fields = ("error_message", "error_traceback")
        extra_kwargs = dict(
            error_message={"required": False},
            error_traceback={"required": False},
        )


class ResourceSetLimitsSerializer(serializers.Serializer):
    limits = serializers.JSONField(
        help_text="Dictionary mapping component types to their new limit values"
    )

    class Meta:
        model = resources_models.Resource
        fields = ("limits",)


class RuntimeStatesFilterSerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources within a specific project.",
    )
    category_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources belonging to a specific category.",
    )
    offering_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources of a specific offering.",
    )
    customer_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources within a specific customer.",
    )

    def validate(self, attrs):
        if not any(
            attrs.get(field)
            for field in (
                "project_uuid",
                "category_uuid",
                "offering_uuid",
                "customer_uuid",
            )
        ):
            raise serializers.ValidationError(
                "Provide at least one of project_uuid, category_uuid, "
                "offering_uuid or customer_uuid."
            )
        return attrs


class RuntimeStatesSerializer(serializers.Serializer):
    value = serializers.CharField(
        read_only=True, help_text="Value of the runtime state"
    )
    label = serializers.CharField(
        read_only=True, help_text="Human-readable label for the runtime state"
    )


class SubresourceOfferingSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the offering")
    type = serializers.CharField(read_only=True, help_text="Type of the offering")


class ImportableResourceSerializer(serializers.Serializer):
    backend_id = serializers.CharField(help_text="Backend identifier of the resource")
    name = serializers.CharField(help_text="Name of the resource")
    type = serializers.CharField(help_text="Type of the resource")
    description = serializers.CharField(
        allow_blank=True, help_text="Description of the resource"
    )


class UserHasResourceAccessSerializer(serializers.Serializer):
    has_access = serializers.BooleanField(read_only=True)


# Named in ENUM_NAME_OVERRIDES, which loads choices from a module attribute.
RESOURCE_ROLE_SCOPE_TYPES = (
    resource_projects_models.ResourceMemberSyncStatus.ScopeTypes.CHOICES
)


class UserResourceRoleSerializer(serializers.Serializer):
    """One active role a user holds on a resource of the offering, or on one of
    its resource projects. Keyed by backend ids too, so an identity provider can
    turn it into a group name without a second lookup."""

    scope_type = serializers.ChoiceField(choices=RESOURCE_ROLE_SCOPE_TYPES)
    role_name = serializers.CharField()
    resource_uuid = serializers.CharField()
    resource_backend_id = serializers.CharField(allow_blank=True)
    resource_project_uuid = serializers.CharField(allow_null=True)
    resource_project_backend_id = serializers.CharField(
        allow_null=True, allow_blank=True
    )


class ProjectUserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    expiration_time = serializers.SerializerMethodField()
    offering_user_username = serializers.SerializerMethodField()
    offering_user_state = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "url",
            "uuid",
            "username",
            "full_name",
            "email",
            "role",
            "expiration_time",
            "offering_user_username",
            "offering_user_state",
        ]
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def _get_offering_user(self, user):
        offering_users_map = self.context.get("offering_users_map")
        if offering_users_map is not None:
            return offering_users_map.get(user.id)
        offering = self.context["offering"]
        return accounts_models.OfferingUser.objects.filter(
            user=user, offering=offering
        ).first()

    def _get_permission(self, user):
        permissions_map = self.context.get("permissions_map")
        if permissions_map is not None:
            return permissions_map.get(user.id)
        project = self.context["project"]
        return get_permissions(project, user).select_related("role").first()

    def get_offering_user_username(self, user) -> str | None:
        offering_user = self._get_offering_user(user)
        return offering_user.username if offering_user else None

    def get_role(self, user: User) -> str:
        permission = self._get_permission(user)
        return permission and permission.role.name

    def get_expiration_time(self, user: User) -> datetime.datetime | None:
        permission = self._get_permission(user)
        return permission and permission.expiration_time

    @extend_schema_field(
        serializers.ChoiceField(choices=OfferingUserStates.VALUES, allow_null=True)
    )
    def get_offering_user_state(self, user: User) -> OfferingUserStatesType | None:
        offering_user = self._get_offering_user(user)
        return offering_user.get_state_display() if offering_user else None


def get_marketplace_resource_count(
    serializer, project: structure_models.Project
) -> dict[str, int]:
    # Check for bulk optimization data in context
    bulk_data = serializer.context.get("bulk_data", {})
    if "marketplace_resource_counts" in bulk_data:
        return bulk_data["marketplace_resource_counts"].get(project.id, {})

    # Fallback to per-project query for single object serialization (e.g. retrieve)
    counts = (
        resources_models.Resource.objects.order_by()
        .exclude(state__in=(ResourceStates.TERMINATED,))
        .filter(
            project=project,
        )
        .values("offering__category__uuid")
        .annotate(count=Count("*"))
    )
    return {str(c["offering__category__uuid"]): c["count"] for c in list(counts)}


def add_marketplace_resource_count(sender, fields, **kwargs):
    """Add a marketplace resource count field to the serializer."""
    fields["marketplace_resource_count"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_resource_count", get_marketplace_resource_count)


core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.ProjectSerializer,
    receiver=add_marketplace_resource_count,
)
