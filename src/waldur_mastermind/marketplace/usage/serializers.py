import datetime
import logging
from decimal import Decimal

from django.db.models import (
    Sum,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.mixins import GetValueMixin
from waldur_core.core.models import (
    User,
)
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    has_permission_on_any_source,
)
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import (
    billing_mode,
    hooks,
    models,
)
from waldur_mastermind.marketplace.api_keys import spending_limits
from waldur_mastermind.marketplace.billing_utils import convert_slurm_usage
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    MissingUsagePolicies,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.shared.fields import (
    MAX_DAILY_USAGE_ITEMS,
    ComponentDailyUsageItemSerializer,
    LimitValueField,
)
from waldur_mastermind.marketplace.usage import daily_usage
from waldur_mastermind.marketplace.usage import utils as usage_utils

logger = logging.getLogger(__name__)


class PlanUsageRequestSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        required=False, help_text="UUID of the offering"
    )
    customer_provider_uuid = serializers.UUIDField(
        required=False, help_text="UUID of the customer provider"
    )
    o = serializers.ChoiceField(
        choices=(
            "usage",
            "limit",
            "remaining",
            "-usage",
            "-limit",
            "-remaining",
        ),
        required=False,
        help_text="Order by field",
    )


class PlanUsageResponseSerializer(serializers.Serializer):
    plan_uuid = serializers.UUIDField(
        read_only=True, source="uuid", help_text="UUID of the plan"
    )
    plan_name = serializers.CharField(
        read_only=True, source="name", help_text="Name of the plan"
    )

    limit = serializers.IntegerField(read_only=True, help_text="Usage limit")
    usage = serializers.IntegerField(read_only=True, help_text="Current usage count")
    remaining = serializers.IntegerField(read_only=True, help_text="Remaining usage")

    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.CharField(read_only=True, source="offering.name")

    customer_provider_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    customer_provider_name = serializers.CharField(
        read_only=True, source="offering.customer.name"
    )


class ComponentQuotaSerializer(serializers.ModelSerializer):
    type = serializers.ReadOnlyField(source="component.type")

    class Meta:
        model = models.ComponentQuota
        fields = ("type", "limit", "usage")


class BaseComponentSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.Serializer
):
    type = serializers.ReadOnlyField(source="component.type")
    name = serializers.ReadOnlyField(source="component.name")
    measured_unit = serializers.ReadOnlyField(source="component.measured_unit")


class CategoryComponentUsageSerializer(
    BaseComponentSerializer,
    serializers.ModelSerializer,
):
    category_title = serializers.ReadOnlyField(source="component.category.title")
    category_uuid = serializers.UUIDField(
        read_only=True, source="component.category.uuid"
    )
    scope = core_serializers.GenericRelatedField(
        related_models=(structure_models.Project, structure_models.Customer)
    )

    class Meta:
        model = models.CategoryComponentUsage
        fields = (
            "name",
            "type",
            "measured_unit",
            "category_title",
            "category_uuid",
            "date",
            "reported_usage",
            "fixed_usage",
            "scope",
        )


class BaseComponentUsageSerializer(
    BaseComponentSerializer, serializers.ModelSerializer
):
    # Deprecated alias for missing_usage_policy == REUSE, kept so that existing
    # API consumers (including older remote Waldur deployments) keep working.
    recurring = serializers.SerializerMethodField(
        help_text="Deprecated, use missing_usage_policy instead. "
        "True when the reported value is reused every month until changed."
    )

    class Meta:
        model = models.ComponentUsage
        fields = (
            "uuid",
            "created",
            "description",
            "type",
            "name",
            "measured_unit",
            "usage",
            "date",
            "missing_usage_policy",
            "recurring",
        )

    def get_recurring(self, instance) -> bool:
        return instance.missing_usage_policy == MissingUsagePolicies.REUSE


class ComponentUsageSerializer(BaseComponentUsageSerializer):
    resource_name = serializers.ReadOnlyField(source="resource.name")
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")

    offering_name = serializers.ReadOnlyField(source="resource.offering.name")
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )

    project_uuid = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()

    customer_name = serializers.SerializerMethodField()
    customer_uuid = serializers.SerializerMethodField()

    # TODO: temporary functionality, remove after full migration to the new SLURM plugin
    usage = serializers.SerializerMethodField()

    class Meta(BaseComponentUsageSerializer.Meta):
        fields = BaseComponentUsageSerializer.Meta.fields + (
            "resource_name",
            "resource_uuid",
            "offering_name",
            "offering_uuid",
            "project_name",
            "project_uuid",
            "customer_name",
            "customer_uuid",
            "billing_period",
            "modified_by",
        )

    def get_project_uuid(self, instance) -> str:
        return instance.resource.project.uuid

    def get_project_name(self, instance) -> str:
        return instance.resource.project.name

    def get_customer_uuid(self, instance) -> str:
        return instance.resource.project.customer.uuid

    def get_customer_name(self, instance) -> str:
        return instance.resource.project.customer.name

    def get_usage(self, instance) -> int:
        # TODO: temporary functionality, remove after full migration to the new SLURM plugin
        from waldur_mastermind.marketplace.enums import (
            SLURM_OFFERING as SLURM_PLUGIN_NAME,
        )

        if (
            instance.plan_period is None
            or instance.plan_period.plan.offering.type != SLURM_PLUGIN_NAME
        ):
            return instance.usage

        converted_usage = convert_slurm_usage(instance.usage, instance.component.type)
        return converted_usage

    def get_fields(self):
        fields = super().get_fields()

        query_fields = self.context["request"].query_params.getlist("field")

        if self.instance and query_fields:
            selected_field = {}

            for f in fields.keys():
                if f in query_fields:
                    selected_field[f] = fields[f]

            return selected_field

        return fields


class ComponentUserUsageSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    user = serializers.HyperlinkedRelatedField(
        queryset=models.OfferingUser.objects.all(),
        view_name="marketplace-offering-user-detail",
        lookup_field="uuid",
    )
    component_usage = serializers.HyperlinkedRelatedField(
        queryset=models.ComponentUsage.objects.all(),
        view_name="marketplace-component-usage-detail",
        lookup_field="uuid",
    )
    measured_unit = serializers.ReadOnlyField(
        source="component_usage.component.measured_unit"
    )
    component_type = serializers.ReadOnlyField(source="component_usage.component.type")
    date = serializers.ReadOnlyField(source="component_usage.date")
    billing_period = serializers.ReadOnlyField(source="component_usage.billing_period")

    resource_name = serializers.ReadOnlyField(source="component_usage.resource.name")
    resource_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.uuid"
    )

    offering_name = serializers.ReadOnlyField(
        source="component_usage.resource.offering.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.offering.uuid"
    )

    project_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.project.uuid"
    )
    project_name = serializers.ReadOnlyField(
        source="component_usage.resource.project.name"
    )

    customer_name = serializers.ReadOnlyField(
        source="component_usage.resource.project.customer.name"
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.project.customer.uuid"
    )
    # TODO: temporary functionality, remove after full migration to the new SLURM plugin
    usage = serializers.SerializerMethodField()

    class Meta:
        fields = (
            "uuid",
            "user",
            "username",
            "component_usage",
            "usage",
            "measured_unit",
            "description",
            "created",
            "modified",
            "backend_id",
            "resource_name",
            "resource_uuid",
            "offering_name",
            "offering_uuid",
            "project_name",
            "project_uuid",
            "customer_name",
            "customer_uuid",
            "component_type",
            "date",
            "billing_period",
        )
        model = models.ComponentUserUsage

    def get_usage(self, instance) -> int:
        # TODO: temporary functionality, remove after full migration to the new SLURM plugin
        from waldur_mastermind.marketplace.enums import (
            SLURM_OFFERING as SLURM_PLUGIN_NAME,
        )

        # The first check ensures that the second one doesn't fail is the plan period is None
        if (
            instance.component_usage.plan_period is None
            or instance.component_usage.plan_period.plan.offering.type
            != SLURM_PLUGIN_NAME
        ):
            return instance.usage

        converted_usage = convert_slurm_usage(
            instance.usage, instance.component_usage.component.type
        )
        return converted_usage


# Billing types whose ComponentUsage records never feed usage-based invoicing
# (only USAGE components are billed from usage). Reporting them is display-only
# — it updates resource.current_usages and the usage history shown in Homeport —
# so it is safe to accept, including when backfilling a past billing period.
DISPLAY_ONLY_BILLING_TYPES = (BillingTypes.LIMIT, BillingTypes.ONE_TIME)


# Who counts as the service provider when a usage report carries a date: an
# offering manager holds the permission on the offering, the owner on its
# organization, a service provider manager on its ServiceProvider record. The
# same people may report usage at all (USAGE_REPORTER_SOURCES in views.py); a
# site agent's user is often an offering manager and always dates its reports.
PROVIDER_USAGE_SOURCES = ["*", "customer", "customer.serviceprovider"]


PAST_PERIOD_BACKFILL_ERROR = _(
    "Service providers can only specify date for limit-based or prepaid billing components when backfilling past billing periods."
)


def has_mutable_invoice_for_period(resource, date_value):
    """Whether the resource's customer already has an invoice for the billing
    period of ``date_value`` that still accepts modifications.

    Mirrors the gate applied when usage is actually written into an invoice
    item, see invoices.billing_usage.BillingUsageProcessor._create_or_update_usage_invoice_item.
    """
    if not date_value:
        return False

    billing_period = core_utils.month_start(date_value)
    return hooks.has_mutable_invoice_for_period(
        resource.project.customer,
        billing_period.year,
        billing_period.month,
    )


def provider_may_report_past_period(resource, component, plan, date_value):
    """Whether a service provider may report a component's usage for the past
    billing period of ``date_value``.

    Limit-based and prepaid usage is display-only, so it may always be
    backfilled. Usage-based usage creates invoice items, so it may be
    backfilled only while the customer's invoice for that period can still
    change (the finalization grace period). Totals and per-user usage follow
    this one rule.
    """
    billing_type = billing_mode.resolve_component(component, plan).billing_type
    if billing_type in DISPLAY_ONLY_BILLING_TYPES:
        return True
    return billing_type == BillingTypes.USAGE and has_mutable_invoice_for_period(
        resource, date_value
    )


class ComponentUserUsageCreateSerializer(serializers.ModelSerializer):
    user = serializers.HyperlinkedRelatedField(
        queryset=models.OfferingUser.objects.all(),
        view_name="marketplace-offering-user-detail",
        lookup_field="uuid",
        required=False,
    )
    date = serializers.DateTimeField(
        required=False,
        help_text="Date for usage reporting (staff and service providers for limit-based components). If not provided, current date is used.",
    )

    def validate_date(self, value):
        if not value:
            return value

        if has_staff_access(self.context["request"]):
            return value

        # Get the component usage to check if user is service provider
        component_usage = self.context["view"].get_object()
        resource = component_usage.resource

        # Only a service provider may date a report; which periods it may
        # reach is checked in validate, for dated and undated reports alike.
        if has_permission_on_any_source(
            self.context["request"],
            PermissionEnum.SET_RESOURCE_USAGE,
            resource.offering,
            PROVIDER_USAGE_SOURCES,
            binding_on_path=True,
        ):
            return value

        raise serializers.ValidationError(
            _(
                "Only staff users and service providers can specify date for backfilling."
            )
        )

    def _validate_billing_period(self, component_usage, date_value):
        """Apply set_usage's past-period rule to the period actually written.

        A dated item goes to the date's billing period; an undated one to the
        component usage the URL names, which may itself be in a past period.
        """
        # The same local month the view writes a dated item to.
        billing_period = core_utils.month_start(
            timezone.localtime(date_value)
            if date_value
            else component_usage.billing_period
        )
        if billing_period >= core_utils.month_start(timezone.now()):
            return
        if has_staff_access(self.context["request"]):
            return
        resource = component_usage.resource
        plan = (
            component_usage.plan_period.plan
            if component_usage.plan_period
            else resource.plan
        )
        if not provider_may_report_past_period(
            resource, component_usage.component, plan, billing_period
        ):
            raise serializers.ValidationError({"date": PAST_PERIOD_BACKFILL_ERROR})

    def validate(self, attrs):
        user = attrs.get("user")
        component_usage = self.context["view"].get_object()
        new_usage = attrs.get("usage", 0)
        self._validate_billing_period(component_usage, attrs.get("date"))

        usage_limit = models.ComponentUserUsageLimit.objects.filter(
            resource=component_usage.resource,
            component=component_usage.component,
            user=user,
        ).first()

        if usage_limit:
            total_usage = (
                models.ComponentUserUsage.objects.filter(
                    user=user, component_usage=component_usage
                ).aggregate(total=Sum("usage"))["total"]
                or 0
            )

            if total_usage + new_usage > usage_limit.limit:
                raise serializers.ValidationError(
                    f"Usage limit exceeded. Maximum allowed: {usage_limit.limit}, "
                    f"current usage: {total_usage}, additional: {new_usage}."
                )

        return attrs

    class Meta:
        model = models.ComponentUserUsage
        fields = (
            "usage",
            "username",
            "user",
            "date",
        )


class ComponentUserUsageBulkCreateSerializer(serializers.Serializer):
    usages = ComponentUserUsageCreateSerializer(many=True)

    def validate_usages(self, value):
        if not value:
            raise serializers.ValidationError(_("At least one usage item is required."))
        return value


class ComponentUsageMonthlySerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    offering_uuid = serializers.UUIDField(
        source="component.offering.uuid", read_only=True
    )
    offering_name = serializers.CharField(
        source="component.offering.name", read_only=True
    )
    offering_type = serializers.CharField(
        source="component.offering.type", read_only=True
    )
    service_provider_uuid = serializers.UUIDField(
        source="component.offering.customer.uuid", read_only=True
    )
    service_provider_name = serializers.CharField(
        source="component.offering.customer.name", read_only=True
    )
    category_uuid = serializers.UUIDField(
        source="component.offering.category.uuid", read_only=True
    )
    category_title = serializers.CharField(
        source="component.offering.category.title", read_only=True
    )
    component_type = serializers.CharField(source="component.type", read_only=True)
    component_name = serializers.CharField(source="component.name", read_only=True)
    measured_unit = serializers.CharField(
        source="component.measured_unit", read_only=True
    )
    billing_type = serializers.CharField(
        source="component.billing_type", read_only=True
    )
    limit_period = serializers.CharField(
        source="component.limit_period", read_only=True
    )
    limit_amount = serializers.IntegerField(
        source="component.limit_amount", read_only=True
    )
    billing_period = serializers.DateField()

    class Meta:
        model = models.ComponentUsageMonthly
        fields = (
            "offering_uuid",
            "offering_name",
            "offering_type",
            "service_provider_uuid",
            "service_provider_name",
            "category_uuid",
            "category_title",
            "component_type",
            "component_name",
            "measured_unit",
            "billing_type",
            "limit_amount",
            "limit_period",
            "billing_period",
            "total_consumed",
            "total_allocated",
            "usage_percent",
        )


class ComponentUsageItemSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Type of the component")
    amount = serializers.DecimalField(
        decimal_places=2, max_digits=20, help_text="Usage amount"
    )
    description = serializers.CharField(
        required=False, allow_blank=True, help_text="Optional description of usage"
    )
    missing_usage_policy = serializers.ChoiceField(
        choices=MissingUsagePolicies.CHOICES,
        required=False,
        help_text="What to record for this component when the following billing "
        "period passes with no usage report.",
    )
    recurring = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Deprecated, use missing_usage_policy instead. "
        "True is equivalent to missing_usage_policy='reuse'.",
    )

    def validate(self, attrs):
        policy = attrs.get("missing_usage_policy")
        recurring = attrs.pop("recurring", None)

        if policy is None:
            attrs["missing_usage_policy"] = (
                MissingUsagePolicies.REUSE if recurring else MissingUsagePolicies.NONE
            )
        elif recurring is not None and recurring != (
            policy == MissingUsagePolicies.REUSE
        ):
            raise rf_exceptions.ValidationError(
                {
                    "recurring": _(
                        "Conflicting values of recurring and missing_usage_policy. "
                        "Use missing_usage_policy alone."
                    )
                }
            )

        return attrs


class ComponentUsageCreateSerializer(serializers.Serializer):
    usages = ComponentUsageItemSerializer(
        many=True,
        help_text="List of component usage items to report, each the total of "
        "the billing month so far. May be empty when daily_usages is given.",
    )
    daily_usages = ComponentDailyUsageItemSerializer(
        many=True,
        required=False,
        max_length=MAX_DAILY_USAGE_ITEMS,
        help_text="Usage of usage-based components per UTC date. The month's "
        "usage is then the sum of its days, and a month total for a month that "
        "has daily amounts is rejected. Needed for day and week spending limits. "
        f"At most {MAX_DAILY_USAGE_ITEMS} items.",
    )
    plan_period = serializers.SlugRelatedField(
        queryset=models.ResourcePlanPeriod.objects.all(),
        slug_field="uuid",
        required=False,
        help_text="UUID of the specific resource plan period for usage reporting",
    )
    resource = serializers.SlugRelatedField(
        queryset=models.Resource.objects.all(),
        slug_field="uuid",
        required=False,
        help_text="UUID of the resource for usage reporting (required if plan_period not provided)",
    )
    date = serializers.DateTimeField(
        required=False,
        help_text="Date for usage reporting (staff and service providers for limit-based components). If not provided, current date is used.",
    )

    def _is_backfillable_component_usage(self, attrs):
        """Check that every reported component is safe to backfill.

        Backfilling a past period is only forbidden for USAGE components,
        because those directly create retroactive invoice items. Limit-based
        and prepaid (one-time) usage is display-only, so it is safe to backfill.

        USAGE components are allowed too when the resource's customer already
        has a mutable (not yet frozen) invoice for the backfilled billing
        period.
        """
        plan_period = attrs.get("plan_period")
        resource = plan_period and plan_period.resource or attrs.get("resource")
        if not resource:
            return False

        components_map = self.get_components_map(resource.plan.offering)
        return all(
            provider_may_report_past_period(
                resource, component, resource.plan, attrs.get("date")
            )
            for component in (
                components_map.get(usage.get("type"))
                for usage in attrs.get("usages", [])
            )
            if component
        )

    def validate_date(self, value):
        if not value:
            return value

        if has_staff_access(self.context["request"]):
            return value

        # Defer validation for service providers until we have access to the resource
        # in the main validate method
        return value

    def validate_plan_period(self, plan_period):
        date = datetime.date.today()
        if plan_period.end and plan_period.end < core_utils.month_start(date):
            raise serializers.ValidationError(_("Billing period is closed."))
        return plan_period

    @classmethod
    def get_components_map(cls, offering) -> dict[str, models.OfferingComponent]:
        # Allow reporting usage for usage-based, limit-based and prepaid
        # (one-time) components. Only USAGE components feed usage-based
        # invoicing; limit and prepaid usage is display-only (updates
        # resource.current_usages and the usage history shown in Homeport),
        # so accepting it does not affect billing.
        components = offering.components.filter(
            billing_type__in=[
                BillingTypes.USAGE,
                BillingTypes.LIMIT,
                BillingTypes.ONE_TIME,
            ]
        )
        return {component.type: component for component in components}

    def validate(self, attrs):
        attrs = super().validate(attrs)
        plan_period = attrs.get("plan_period")
        resource = plan_period and plan_period.resource or attrs.get("resource")
        if not resource:
            raise rf_exceptions.ValidationError(
                _("Either plan_period or resource should be provided.")
            )

        if not resource.plan:
            raise rf_exceptions.ValidationError(
                {"resource": _("Resource must have a plan to report usage.")}
            )

        offering = resource.offering

        States = ResourceStates
        if resource.state not in (States.OK, States.UPDATING, States.TERMINATING):
            raise rf_exceptions.ValidationError(
                {"resource": _("Resource is not in valid state.")}
            )

        # save() records usage against the plan's offering, and a child
        # offering's resources take their plan from the parent: a type has to
        # exist on both, or save() would fail on it.
        valid_components = set(self.get_components_map(offering)) & set(
            self.get_components_map(resource.plan.offering)
        )
        daily_usages = attrs.get("daily_usages") or []
        actual_components = {usage["type"] for usage in attrs["usages"]} | {
            usage["type"] for usage in daily_usages
        }

        invalid_components = ", ".join(sorted(actual_components - valid_components))

        if invalid_components:
            raise rf_exceptions.ValidationError(
                _("These components are invalid: %s.") % invalid_components
            )

        # Validate date field for service providers
        date_value = attrs.get("date")
        if date_value:
            # Prevent submitting usage for future dates
            now = timezone.now()
            if date_value > now:
                raise rf_exceptions.ValidationError(
                    {
                        "date": _(
                            "Cannot submit usage for future dates. Date must be current date or earlier."
                        )
                    }
                )

        if date_value and not has_staff_access(self.context["request"]):
            # Check if user is service provider for the resource's offering
            if has_permission_on_any_source(
                self.context["request"],
                PermissionEnum.SET_RESOURCE_USAGE,
                resource.offering,
                PROVIDER_USAGE_SOURCES,
                binding_on_path=True,
            ):
                # Check if date is in the current billing period
                current_billing_period = core_utils.month_start(timezone.now())
                date_billing_period = core_utils.month_start(date_value)

                # If date is in a past billing period (historical backfilling),
                # only allow for display-only components (limit-based and prepaid)
                if date_billing_period < current_billing_period:
                    if not self._is_backfillable_component_usage(attrs):
                        raise rf_exceptions.ValidationError(
                            {"date": PAST_PERIOD_BACKFILL_ERROR}
                        )
                # If date is in current billing period, allow for all component types
                # (service provider is just specifying the measurement timestamp)
            else:
                raise rf_exceptions.ValidationError(
                    {
                        "date": _(
                            "Only staff users and service providers can specify date for backfilling."
                        )
                    }
                )

        if daily_usages:
            self._validate_daily_usages(resource, daily_usages)
        self._validate_monthly_usages_have_no_days(attrs, resource, daily_usages)

        return attrs

    def _validate_daily_usages(self, resource, daily_usages):
        components_map = self.get_components_map(resource.plan.offering)
        today = spending_limits.utc_today()
        current_month = today.replace(day=1)
        seen = set()
        for usage in daily_usages:
            component = components_map[usage["type"]]
            if (
                billing_mode.resolve_component(component, resource.plan).billing_type
                != BillingTypes.USAGE
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _(
                            "Daily usage is only accepted for usage-based "
                            "components; %s is not one."
                        )
                        % usage["type"]
                    }
                )
            key = (usage["type"], usage["date"])
            if key in seen:
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _("%(type)s is reported twice for %(date)s.")
                        % {"type": usage["type"], "date": usage["date"]}
                    }
                )
            seen.add(key)
            if usage["date"] > today:
                raise rf_exceptions.ValidationError(
                    {"daily_usages": _("Cannot submit usage for future dates.")}
                )
            if usage["date"] < current_month and not self._can_backfill_day(
                resource, usage["date"]
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _(
                            "Usage of a past month can only be reported by staff, "
                            "or by the service provider while that month's invoice "
                            "can still change."
                        )
                    }
                )

    def _can_backfill_day(self, resource, day):
        # The same rule as for a dated monthly report of a usage-based component.
        request = self.context["request"]
        if has_staff_access(request):
            return True
        return has_permission_on_any_source(
            request,
            PermissionEnum.SET_RESOURCE_USAGE,
            resource.offering,
            PROVIDER_USAGE_SOURCES,
            binding_on_path=True,
        ) and has_mutable_invoice_for_period(resource, day)

    def _validate_monthly_usages_have_no_days(self, attrs, resource, daily_usages):
        """A month total would be overwritten by the next report of its days."""
        if not attrs["usages"]:
            return
        components_map = self.get_components_map(resource.plan.offering)
        date_value = attrs.get("date") or timezone.now()
        billing_period = core_utils.month_start(timezone.localtime(date_value)).date()
        reported_days = {
            usage["type"]
            for usage in daily_usages
            if usage["date"].replace(day=1) == billing_period
        }
        for usage in attrs["usages"]:
            component = components_map[usage["type"]]
            if usage["type"] in reported_days or daily_usage.has_daily_usage(
                resource, component, billing_period
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "usages": _(
                            "Usage of %(type)s for %(month)s is reported per day; "
                            "report it in daily_usages instead."
                        )
                        % {
                            "type": usage["type"],
                            "month": billing_period.strftime("%Y-%m"),
                        }
                    }
                )

    def save(self):
        plan_period = self.validated_data.get("plan_period")
        resource = (
            plan_period and plan_period.resource or self.validated_data.get("resource")
        )

        components_map = self.get_components_map(resource.plan.offering)
        now = self.validated_data.get("date", timezone.now())
        local_now = timezone.localtime(now)
        billing_period = core_utils.month_start(local_now)
        user: User = self.context["request"].user
        if user.is_anonymous:
            user = None

        for usage in self.validated_data["usages"]:
            amount = usage["amount"]
            description = usage.get("description", "")
            component = components_map[usage["type"]]
            missing_usage_policy = usage["missing_usage_policy"]
            if not plan_period:
                plan_period = resources_utils.get_plan_period_for_billing(resource, now)
            effective = billing_mode.resolve_component(
                component, plan_period.plan if plan_period else resource.plan
            )
            if effective.billing_type == BillingTypes.USAGE:
                component.validate_amount(resource, amount, now)
            month_rows = models.ComponentUsage.objects.filter(
                resource=resource,
                component=component,
                billing_period=billing_period,
            )
            month_rows.update(missing_usage_policy=MissingUsagePolicies.NONE)

            # One row per plan; a legacy row without a period is adopted,
            # rows of other plans are never touched.
            existing = usage_utils._get_current_usage_row(
                resource, component, billing_period, plan_period
            )
            row_amount = amount
            if effective.billing_type == BillingTypes.USAGE:
                # The report is the month's total. Rows of other plans stay
                # frozen at their value (they are invoiced at that plan's
                # prices), so this plan's row holds the remainder.
                others = month_rows.exclude(plan_period__isnull=True)
                if existing is not None:
                    others = others.exclude(pk=existing.pk)
                if plan_period is not None:
                    others = others.exclude(plan_period__plan=plan_period.plan)
                total = others.aggregate(total=Sum("usage"))["total"] or 0
                row_amount = max(Decimal(0), Decimal(amount) - total)
            if existing:
                existing.plan_period = plan_period
                existing.usage = row_amount
                existing.date = now
                existing.description = description
                existing.missing_usage_policy = missing_usage_policy
                existing.modified_by = user
                existing.save()
                usage = existing
                created = False
            else:
                usage = models.ComponentUsage.objects.create(
                    resource=resource,
                    component=component,
                    plan_period=plan_period,
                    billing_period=billing_period,
                    usage=row_amount,
                    date=now,
                    description=description,
                    missing_usage_policy=missing_usage_policy,
                    modified_by=user,
                )
                created = True
            if created:
                logger.info(
                    f"Usage has been created for {resource}, component: {component.type}, value: {amount}"
                )
            else:
                logger.info(
                    f"Usage has been updated for {resource}, component: {component.type}, value: {amount}"
                )

        daily_amounts = {}
        for usage in self.validated_data.get("daily_usages") or []:
            daily_amounts.setdefault(usage["type"], {})[usage["date"]] = usage["amount"]
        for component_type, amounts in daily_amounts.items():
            daily_usage.record(
                resource, components_map[component_type], amounts, user, timezone.now()
            )
            logger.info(
                f"Daily usage has been recorded for {resource}, component: "
                f"{component_type}, days: {len(amounts)}"
            )


class ComponentUsagesStatsSerializer(serializers.Serializer):
    usage = serializers.DecimalField(
        decimal_places=2, max_digits=20, help_text="Total usage amount"
    )
    offering_uuid = serializers.UUIDField(
        source="resource__offering__uuid", help_text="UUID of the offering"
    )
    component_type = serializers.CharField(
        source="component__type", help_text="Type of the component"
    )
    offering_country = serializers.CharField(
        read_only=True, help_text="Country of the offering"
    )
    organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the organization group"
    )
    organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the organization group"
    )


class ComponentUsagesPerMonthStatsSerializer(ComponentUsagesStatsSerializer):
    month = serializers.IntegerField(
        source="billing_period__month", help_text="Month of the billing period"
    )
    year = serializers.IntegerField(
        source="billing_period__year", help_text="Year of the billing period"
    )


class ComponentUsagesPerProjectSerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(help_text="UUID of the project")
    component_type = serializers.CharField(help_text="Type of the component")
    usage = serializers.IntegerField(
        read_only=True, help_text="Total usage for the component"
    )


class BaseNestedUsagesSerializer(serializers.Serializer):
    usages = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of usage values by category and component type",
    )


class ProjectsUsagesGroupedByOecdSerializer(BaseNestedUsagesSerializer):
    pass


class ProjectsUsagesGroupedByIndustryFlagSerializer(BaseNestedUsagesSerializer):
    pass


# Who ComponentUserUsageLimitSerializer.validate lets set a limit: the
# permission held on the project, or its organization, of the resource the
# request names. Change the two together.
CREATES_COMPONENT_USER_USAGE_LIMIT = access.permission(
    PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
    ["resource.project", "resource.project.customer"],
)


class ComponentUserUsageLimitSerializer(
    core_serializers.ProtectedFieldsMixin,
    serializers.HyperlinkedModelSerializer,
    GetValueMixin,
):
    component = serializers.SlugRelatedField(
        queryset=models.OfferingComponent.objects.all(),
        slug_field="uuid",
    )
    component_type = serializers.ReadOnlyField(source="component.type")

    class Meta:
        model = models.ComponentUserUsageLimit
        fields = (
            "url",
            "uuid",
            "resource",
            "component",
            "component_type",
            "user",
            "limit",
        )

        protected_fields = ("resource",)

        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "component-user-usage-limit-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
            "user": {
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-user-detail",
            },
        }

    def validate_limit(self, limit):
        if limit < 0:
            raise serializers.ValidationError("Limit must be a positive number.")
        return limit

    def validate(self, attrs):
        component = self.get_from_attrs_or_instance(attrs, "component")
        resource = self.get_from_attrs_or_instance(attrs, "resource")
        offering_user = self.get_from_attrs_or_instance(attrs, "user")

        if not resource.project.has_user(offering_user.user):
            raise serializers.ValidationError(
                {"user": "The specified user is not part of the resource's project."}
            )

        if not self.instance:
            if not has_permission(
                self.context["request"],
                PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
                resource.project,
            ) and not has_permission(
                self.context["request"],
                PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
                resource.project.customer,
            ):
                raise PermissionDenied()

        if not resource.offering.components.filter(uuid=component.uuid).exists():
            raise serializers.ValidationError({"component": "Component is wrong."})

        return attrs


class ResourceMissingUsageSerializer(serializers.ModelSerializer):
    """Serializer for resources with missing usage reports."""

    state = serializers.CharField(read_only=True, source="get_state_display")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid")
    provider_name = serializers.ReadOnlyField(source="offering.customer.name")
    provider_uuid = serializers.ReadOnlyField(source="offering.customer.uuid")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.ReadOnlyField(source="project.customer.uuid")
    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.ReadOnlyField(source="project.uuid")
    last_usage_date = serializers.DateTimeField(
        allow_null=True, help_text="Date of the last usage report"
    )
    days_since_last_report = serializers.SerializerMethodField(
        help_text="Number of days since last usage report"
    )

    class Meta:
        model = models.Resource
        fields = (
            "uuid",
            "name",
            "state",
            "created",
            "offering_name",
            "offering_uuid",
            "provider_name",
            "provider_uuid",
            "customer_name",
            "customer_uuid",
            "project_name",
            "project_uuid",
            "last_usage_date",
            "days_since_last_report",
        )

    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "offering",
            "offering__customer",
            "project",
            "project__customer",
        )

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_days_since_last_report(self, resource):
        if resource.last_usage_date:
            return (timezone.now() - resource.last_usage_date).days
        return None

    def get_name(self, resource):
        return resource.name or "Unnamed Resource"


class ResourceUsageByOrgTypeSerializer(serializers.Serializer):
    """Resource usage grouped by creator's organization type."""

    organization_type = serializers.CharField(
        allow_null=True, help_text="SCHAC organization type URN"
    )
    component_type = serializers.CharField(help_text="Component type (e.g., cpu, gpu)")
    usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage for this component"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class ResourceUsageByCustomerSerializer(serializers.Serializer):
    """Full resource breakdown per customer."""

    customer_uuid = serializers.UUIDField(help_text="UUID of the customer")
    customer_name = serializers.CharField(help_text="Name of the customer")
    customer_abbreviation = serializers.CharField(
        allow_null=True, help_text="Abbreviation of the customer"
    )
    resources_ok = serializers.IntegerField(help_text="Number of OK resources")
    resources_erred = serializers.IntegerField(help_text="Number of erred resources")
    resources_total = serializers.IntegerField(
        help_text="Total number of active resources"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost of resources"
    )
    usages = serializers.DictField(
        child=serializers.DecimalField(max_digits=20, decimal_places=2),
        help_text="Component usages keyed by component type",
    )
    limits = serializers.DictField(
        child=LimitValueField(),
        help_text="Resource limits keyed by limit name",
    )


class ResourceUsageByAffiliationSerializer(serializers.Serializer):
    """Resource usage grouped by creator's affiliation."""

    affiliation = serializers.CharField(help_text="User affiliation value")
    component_type = serializers.CharField(help_text="Component type")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class AggregatedUsageTrendSerializer(serializers.Serializer):
    """Aggregated usage data per month for trends reporting."""

    period = serializers.CharField(help_text="Period in YYYY-MM format")
    year = serializers.IntegerField(help_text="Year")
    month = serializers.IntegerField(help_text="Month (1-12)")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage across all components"
    )
    resource_count = serializers.IntegerField(
        help_text="Number of distinct resources with usage"
    )
    component_count = serializers.IntegerField(
        help_text="Number of component usage records"
    )


class ComponentStatsPerOfferingSerializer(serializers.Serializer):
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    description = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    limit_usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )
    limit_usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of limit_usage that came from terminated resources.",
    )
    limit = serializers.FloatField(read_only=True, allow_null=True)
    offering_name = serializers.CharField(read_only=True)
    offering_uuid = serializers.UUIDField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)


class ComponentsUsageStatsPerOfferingSerializer(serializers.Serializer):
    components = ComponentStatsPerOfferingSerializer(many=True, read_only=True)


class UsageTimeseriesBucketSerializer(serializers.Serializer):
    billing_period = serializers.DateField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )


class OfferingUsageTimeseriesSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    limit = serializers.FloatField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)
    today = serializers.DateField(read_only=True)
    buckets = UsageTimeseriesBucketSerializer(many=True, read_only=True)


class ProjectUsageEntrySerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(read_only=True)
    project_name = serializers.CharField(read_only=True)
    is_removed = serializers.BooleanField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )
    buckets = UsageTimeseriesBucketSerializer(many=True, read_only=True)


class OfferingUsageByProjectSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    limit = serializers.FloatField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)
    today = serializers.DateField(read_only=True)
    total_usage = serializers.FloatField(read_only=True)
    projects = ProjectUsageEntrySerializer(many=True, read_only=True)
