from collections.abc import Mapping
from decimal import Decimal

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core import encryption
from waldur_core.core import utils as core_utils
from waldur_core.core.chart_spec import ChartSpecSerializer
from waldur_core.core.models import User
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.serializers import SECRET_SOURCES
from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace.catalog.options import network_options
from waldur_mastermind.marketplace.enums import (
    ResourceApiKeyActions,
    SpendingLimitPeriods,
)
from waldur_mastermind.marketplace.shared.fields import (
    MAX_DAILY_USAGE_ITEMS,
    ComponentDailyUsageItemSerializer,
    LazyModelSlugRelatedField,
    LimitValueField,
)
from waldur_mastermind.marketplace.usage import spending_limits

from . import key_spending_limits, models

# Options that only mean something with enable_api_key_provisioning, with the
# value an offering that does not set them has.
API_KEY_MANAGEMENT_OPTIONS = {
    "api_key_limits": True,
    "api_key_daily_usage": False,
}


def validate_api_key_options(instance, plugin_options):
    """Per-key limits and per-key daily usage are part of key management.

    Turning either on needs ``enable_api_key_provisioning``. One already on is
    left as it is, so key management can be switched off on its own and back on
    with the same settings: nothing reads them while it is off.
    """
    if not plugin_options:
        return
    stored = dict((instance.plugin_options or {}) if instance else {})
    if {**stored, **plugin_options}.get("enable_api_key_provisioning"):
        return
    turned_on = [
        name
        for name, default in API_KEY_MANAGEMENT_OPTIONS.items()
        if plugin_options.get(name) is True and stored.get(name, default) is not True
    ]
    if turned_on:
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _("%s needs enable_api_key_provisioning.")
                % ", ".join(turned_on)
            }
        )


class ResourceOptionSecretStatusSerializer(serializers.Serializer):
    """Whether an option's secret is set. Never the secret itself."""

    is_set = serializers.BooleanField()
    source = serializers.ChoiceField(
        choices=SECRET_SOURCES,
        allow_null=True,
        help_text=_("Who set it: the customer or the provider. Null when not set."),
    )
    modified = serializers.DateTimeField(
        allow_null=True, help_text=_("When it was last set. Null when not set.")
    )


OPTION_SECRETS_HELP_TEXT = _(
    "Whether each secret option of the offering is set, by option name. Never "
    "the value; the reveal_option_secret action returns it to whom may read it."
)


def serialize_secret_statuses(statuses) -> dict:
    return {
        name: ResourceOptionSecretStatusSerializer(status).data
        for name, status in statuses.items()
    }


class ResourceOptionSecretNameSerializer(serializers.Serializer):
    option_name = serializers.CharField(
        max_length=255, help_text=_("Name of a secret option of the offering.")
    )

    def validate_option_name(self, value):
        resource = self.context["resource"]
        policy = network_options.secret_policy(resource.offering, value)
        if policy is None:
            raise serializers.ValidationError(
                _("The offering has no secret option of this name.")
            )
        self.policy = policy
        return value


class ResourceOptionSecretSetSerializer(ResourceOptionSecretNameSerializer):
    value = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        help_text=_(
            "The secret, checked against the option's length limits; on a "
            "single line unless the option is multiline. Never returned."
        ),
    )

    def validate(self, attrs):
        try:
            self.policy.clean(attrs["value"])
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"value": e.detail})
        return attrs


class ResourceOptionSecretValueSerializer(serializers.Serializer):
    option_name = serializers.CharField()
    value = serializers.CharField(help_text=_("The secret in plain text."))


class SpendingLimitsField(serializers.DictField):
    """``{component_type: {period: amount}}``; a null amount clears that period's limit."""

    child = serializers.DictField(
        child=serializers.FloatField(allow_null=True, min_value=0), allow_null=True
    )


class SpendingLimitBoundsSerializer(serializers.Serializer):
    default = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Amount the order form starts from; the customer may change or clear it.",
    )
    maximum = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Highest limit a customer may set for this period.",
    )

    def to_internal_value(self, data):
        # A misspelt bound would otherwise be dropped, and the period saved
        # without the maximum the provider meant to set.
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    _("Unknown keys: %s.") % ", ".join(unknown)
                )
        return super().to_internal_value(data)


class SpendingLimitUsageSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    period = serializers.ChoiceField(choices=SpendingLimitPeriods.CHOICES)
    limit = serializers.FloatField()
    used = serializers.FloatField(help_text="Usage reported in the current period.")
    resets_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the current period ends and its usage starts from zero. "
        "Null for total, which never resets.",
    )
    reached = serializers.BooleanField()


class SpendingLimitStatusSerializer(SpendingLimitUsageSerializer):
    last_reported_at = serializers.DateTimeField(
        allow_null=True, help_text="When usage of the component was last reported."
    )


def format_estimated_cost(cost: Decimal) -> str:
    """A key's estimated cost, formatted as the totals' estimated_cost is."""
    return serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
    ).to_representation(cost)


class ResourceApiKeyStatusSerializer(serializers.ModelSerializer):
    """Non-secret view of a resource API key — safe for listing/polling."""

    # Per-key governance fields. On an offering whose backend does not support it
    # they are always null, so the portal offers neither the fields nor the
    # actions that set them. The assignee is not among them: reveal still honours
    # an assignee set while governance was on, so the portal has to see whose
    # key it is.
    MANAGED_FIELDS = (
        "limits",
        "spending_limits",
        "spending_limit_status",
        "allowed_models",
        "effective_models",
        "current_usages",
        "usage_period",
        "estimated_cost",
        "paused_by_limit",
        "limit_resumes_at",
    )

    resource_uuid = serializers.ReadOnlyField(source="resource.uuid")
    # Context for a list that spans resources, such as a provider's keys
    # across its offerings.
    resource_name = serializers.ReadOnlyField(source="resource.name")
    offering_uuid = serializers.ReadOnlyField(source="resource.offering.uuid")
    offering_name = serializers.ReadOnlyField(source="resource.offering.name")
    customer_uuid = serializers.ReadOnlyField(
        source="resource.project.customer.uuid",
        help_text="The consuming organization.",
    )
    customer_name = serializers.ReadOnlyField(
        source="resource.project.customer.name",
        help_text="The consuming organization.",
    )
    project_uuid = serializers.ReadOnlyField(source="resource.project.uuid")
    project_name = serializers.ReadOnlyField(source="resource.project.name")
    # What a list across resources needs to show a key's usage against its
    # limits as the resource's own API keys tab does: the plan picks the
    # components, and the resource's limits cap every key of it.
    resource_plan_uuid = serializers.ReadOnlyField(
        source="resource.plan.uuid", allow_null=True
    )
    resource_spending_limits = SpendingLimitsField(
        source="resource.spending_limits",
        read_only=True,
        help_text="The resource's spending limits, per component and period, "
        "which cap every key of the resource.",
    )
    # The agent's reconciliation pass finds keys by listing, so unlike a command
    # it has nothing carrying the resource's backend id — and it needs one to talk
    # to the backend.
    resource_backend_id = serializers.ReadOnlyField(source="resource.backend_id")
    user_uuid = serializers.ReadOnlyField(source="user.uuid", allow_null=True)
    user_full_name = serializers.ReadOnlyField(source="user.full_name", allow_null=True)
    pending_action = serializers.ChoiceField(
        choices=ResourceApiKeyActions.CHOICES,
        allow_blank=True,
        read_only=True,
    )
    limits = serializers.DictField(
        child=LimitValueField(),
        source="monthly_limits",
        allow_null=True,
        read_only=True,
        help_text="The month limits of spending_limits, per component type, for "
        "clients that know only monthly limits.",
    )
    spending_limits = SpendingLimitsField(
        allow_null=True,
        read_only=True,
        help_text="Limits per component type and period.",
    )
    spending_limit_status = serializers.SerializerMethodField()
    allowed_models = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        read_only=True,
        help_text="The key's own model list, as chosen.",
    )
    # What a command carries, so the agent's sweep replays the list a command
    # would have sent.
    effective_models = serializers.SerializerMethodField(
        help_text="The models the key can call: the resource's selection, then "
        "the key's list. The site agent applies this one."
    )
    current_usages = serializers.DictField(
        child=LimitValueField(), allow_null=True, read_only=True
    )
    usage_period = serializers.DateField(allow_null=True, read_only=True)
    estimated_cost = serializers.SerializerMethodField(
        help_text="What the key's usage this month costs at the unit prices of "
        "the resource's plan, without discounts or credits. Zero until the "
        "first usage report of the month; recomputed on every report."
    )
    paused_by_limit = serializers.BooleanField(
        allow_null=True,
        read_only=True,
        help_text=models.ResourceApiKey._meta.get_field("paused_by_limit").help_text,
    )
    limit_resumes_at = serializers.DateTimeField(
        allow_null=True,
        read_only=True,
        help_text=models.ResourceApiKey._meta.get_field("limit_resumes_at").help_text,
    )

    class Meta:
        model = models.ResourceApiKey
        fields = (
            "uuid",
            "resource_uuid",
            "resource_name",
            "resource_backend_id",
            "offering_uuid",
            "offering_name",
            "customer_uuid",
            "customer_name",
            "project_uuid",
            "project_name",
            "resource_plan_uuid",
            "resource_spending_limits",
            "client_id",
            "description",
            "state",
            "pending_action",
            "modified",
            "issued_at",
            "error_message",
            "user_uuid",
            "user_full_name",
            "limits",
            "spending_limits",
            "spending_limit_status",
            "allowed_models",
            "effective_models",
            "current_usages",
            "usage_period",
            "estimated_cost",
            "paused_by_limit",
            "limit_resumes_at",
        )

    @extend_schema_field(
        serializers.DecimalField(
            max_digits=common_mixins.PRICE_MAX_DIGITS,
            decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
            allow_null=True,
        )
    )
    def get_estimated_cost(self, api_key: models.ResourceApiKey):
        # The list annotates the figure for the current month; an instance
        # loaded otherwise (an action's response) works it out the same way.
        cost = getattr(api_key, "current_estimated_cost", None)
        if cost is None:
            cost = (
                api_key.estimated_cost
                if api_key.usage_period == models.ResourceApiKey.current_period()
                else Decimal(0)
            )
        return format_estimated_cost(cost)

    @extend_schema_field(SpendingLimitUsageSerializer(many=True, allow_null=True))
    def get_spending_limit_status(self, api_key: models.ResourceApiKey):
        """Each limit of the key with its usage so far, reset time and whether it is reached."""
        if not api_key.is_managed:
            return None
        return SpendingLimitUsageSerializer(
            key_spending_limits.get_status(api_key), many=True
        ).data

    @extend_schema_field(
        serializers.ListField(child=serializers.CharField(), allow_null=True)
    )
    def get_effective_models(self, instance) -> list[str] | None:
        return model_lists.effective_models(instance)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.is_managed:
            for field in self.MANAGED_FIELDS:
                data[field] = None
        return data


class ResourceApiKeySettingsSerializer(serializers.Serializer):
    """The per-key settings shared by requesting and editing a key.

    Every setting is optional. An empty limit map is stored as null: the key then
    has no limit of its own. ``spending_limits`` sets the limits of every period;
    ``limits`` is the flat monthly shape key limits had before they had periods,
    and replaces only the month limits. A model list is stored as sent: ``["*"]``
    is every model and an empty list is none. The assignee is chosen only by a
    request. The description is a note, not a setting the agent applies.
    """

    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=models.ResourceApiKey._meta.get_field("description").max_length,
        help_text="A note telling the key apart from the resource's other keys, "
        "such as the environment that uses it. No command to the site agent "
        "carries it, so changing it alone issues none and needs no "
        "enable_api_key_provisioning. Everyone who can list the key reads it, "
        "the provider included.",
    )

    limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=False,
        allow_null=True,
        help_text="Month limits per component type; zero or absent means no "
        "month limit. Replaces the month limits of spending_limits and keeps the "
        "other periods. Not together with spending_limits.",
    )
    spending_limits = SpendingLimitsField(
        required=False,
        allow_null=True,
        help_text="Limits per component type and period, replacing the key's "
        "limits; a null amount clears that period's limit. Only where the "
        "offering's api_key_limits is not off. A period other than month must "
        "be offered on the component and needs the offering's "
        "api_key_daily_usage. A limit may not exceed the resource's spending "
        "limit for the same period.",
    )
    allowed_models = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text='Models the key may call: ["*"] for every model, an empty list '
        "for none. Absent, a new key gets none and an edited one keeps its list.",
    )

    def get_resource(self, attrs):
        raise NotImplementedError

    def _validate_limits(self, attrs, resource, errors):
        """Turn ``limits`` or ``spending_limits`` into the key's new spending limits.

        The request's own value is kept beside them: the command checks it
        again with the key and the resource locked, as either may change
        meanwhile.
        """
        current = self.instance.spending_limits if self.instance else None
        if "limits" in attrs:
            field = "limits"
            if "spending_limits" in attrs:
                errors[field] = _("Set limits or spending_limits, not both.")
                return
            requested = (field, attrs.pop("limits"))
        elif "spending_limits" in attrs:
            field = "spending_limits"
            requested = (field, attrs["spending_limits"])
        else:
            return
        try:
            attrs["spending_limits"] = key_spending_limits.clean_requested_limits(
                requested, resource, current
            )
        except serializers.ValidationError as error:
            errors[field] = error.detail
        else:
            attrs[key_spending_limits.REQUESTED] = requested

    def get_kept_models(self) -> list[str]:
        """Models the key holds already, which it may keep."""
        return []

    def get_assignee_errors(self, resource, attrs) -> dict:
        """Errors in the assignee, keyed by field, gathered with the others."""
        return {}

    def validate(self, attrs):
        resource = self.get_resource(attrs)
        errors = self.get_assignee_errors(resource, attrs)
        self._validate_limits(attrs, resource, errors)
        if "allowed_models" in attrs:
            allowed_models = attrs["allowed_models"]
            all_models = models.ResourceApiKey.ALL_MODELS
            if len(set(allowed_models)) != len(allowed_models):
                errors["allowed_models"] = _("Models must not repeat.")
            elif all_models in allowed_models:
                # Every model the resource allows, so exempt from its selection,
                # and not a pattern that combines with names: it means every
                # model only on its own.
                if len(allowed_models) > 1:
                    errors["allowed_models"] = (
                        _("%s stands for every model and must be the only entry.")
                        % all_models
                    )
            else:
                # A key may only narrow what its resource allows.
                disallowed = model_lists.disallowed_models(
                    resource, allowed_models, self.get_kept_models()
                )
                if disallowed:
                    errors["allowed_models"] = _(
                        "The resource does not allow these models: %s."
                    ) % ", ".join(disallowed)
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class ResourceApiKeyCreateSerializer(ResourceApiKeySettingsSerializer):
    """Consumer request for a new key. Waldur mints nothing: the agent does."""

    resource = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Resource",
        slug_field="uuid",
    )
    user = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=User.objects.all(),
        required=False,
        allow_null=True,
        help_text="Assignee. When set, only this user can reveal the key. It is "
        "held until the key is deleted.",
    )

    def get_resource(self, attrs):
        return attrs["resource"]

    def get_assignee_errors(self, resource, attrs):
        user = attrs.get("user")
        # A key is handed to someone working in the resource's project; an
        # organization role alone does not make someone a user of the resource.
        if user is not None and not resource.project.has_user(user):
            return {
                "user": _("The assignee must be a member of the resource's project.")
            }
        return {}


class ResourceApiKeyUpdateSerializer(ResourceApiKeySettingsSerializer):
    """Edit a key's limits, model allowlist or description."""

    def to_internal_value(self, data):
        # Refused rather than dropped: an assignee could once be edited, and a
        # dropped field would answer 200 to a change that never happened.
        if isinstance(data, Mapping) and "user" in data:
            raise serializers.ValidationError(
                {
                    "user": _(
                        "A key's assignee is set when the key is requested and "
                        "cannot be changed. Request a key for the new holder and "
                        "delete this one."
                    )
                }
            )
        return super().to_internal_value(data)

    def get_resource(self, attrs):
        return self.instance.resource

    def get_kept_models(self):
        return self.instance.allowed_models


class ResourceApiKeyUsageSerializer(serializers.Serializer):
    """Agent push: a key's usage per component type in one month, per day, or both."""

    usages = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=False,
        help_text="The key's usage so far in billing_period, per component type. "
        "A figure never drops: one lower than the key holds for the month "
        "leaves the higher one. "
        "Rejected for a component that has daily amounts in that month.",
    )
    daily_usages = ComponentDailyUsageItemSerializer(
        many=True,
        required=False,
        max_length=MAX_DAILY_USAGE_ITEMS,
        help_text="The key's usage per UTC date and component type; a date "
        "reported again replaces its amount. The month's usage of a component "
        "with daily amounts is their sum. Needed for limits other than month and "
        "total. Days of a month before the one the key holds raise that month's "
        "figure for a total. "
        f"At most {MAX_DAILY_USAGE_ITEMS} items, dated from the start of the "
        "current year, or of the previous month when that is earlier.",
    )
    billing_period = serializers.DateField(
        required=False,
        help_text="Any day of the month usages belongs to; the current month "
        "when omitted. A later month than the key holds starts afresh. An "
        "earlier one, from the start of the current year or of the previous "
        "month when that is earlier, raises that month's figure for a total "
        "limit; older ones are refused.",
    )

    def validate_billing_period(self, value):
        period = core_utils.month_start(value).date()
        if period > models.ResourceApiKey.current_period():
            raise serializers.ValidationError(_("Usage cannot be reported ahead."))
        return period

    def _component_types(self):
        return set(
            self.context["api_key"].resource.offering.components.values_list(
                "type", flat=True
            )
        )

    def validate_usages(self, usages):
        unknown = sorted(set(usages) - self._component_types())
        if unknown:
            raise serializers.ValidationError(
                _("Unknown components: %s.") % ", ".join(unknown)
            )
        return usages

    def validate_daily_usages(self, daily_usages):
        unknown = sorted(
            {item["type"] for item in daily_usages} - self._component_types()
        )
        if unknown:
            raise serializers.ValidationError(
                _("Unknown components: %s.") % ", ".join(unknown)
            )
        today = spending_limits.utc_today()
        earliest = key_spending_limits.earliest_reportable_day(today)
        seen = set()
        for item in daily_usages:
            if item["date"] > today:
                raise serializers.ValidationError(
                    _("Usage cannot be reported ahead: %s.") % item["date"]
                )
            if item["date"] < earliest:
                raise serializers.ValidationError(
                    _(
                        "Usage before %(earliest)s counts for no limit and "
                        "cannot be reported: %(date)s."
                    )
                    % {"earliest": earliest, "date": item["date"]}
                )
            key = (item["type"], item["date"])
            if key in seen:
                raise serializers.ValidationError(
                    _("%(type)s is reported twice for %(date)s.")
                    % {"type": item["type"], "date": item["date"]}
                )
            seen.add(key)
        return daily_usages

    def validate(self, attrs):
        if "usages" not in attrs and not attrs.get("daily_usages"):
            raise serializers.ValidationError(_("Report usages, daily_usages or both."))
        return attrs


class ResourceApiKeyUsageTotalsSerializer(serializers.Serializer):
    usages = serializers.DictField(
        child=LimitValueField(),
        help_text="Usage per component type in the current month, summed over "
        "the keys, deleted ones included. Only comparable within one offering.",
    )
    estimated_cost = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="The keys' estimated cost this month, summed. Unlike the "
        "usages it adds up across offerings.",
    )


class ResourceApiKeyInsightsQuerySerializer(serializers.Serializer):
    days = serializers.IntegerField(
        min_value=1,
        max_value=92,
        default=30,
        help_text="How many days, up to today, the per-day charts cover.",
    )


class ResourceApiKeyInsightsSerializer(serializers.Serializer):
    days = serializers.IntegerField()
    spent_this_month = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
    )
    daily_pace = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="Average spend per day over the last 7 days.",
    )
    forecast_this_month = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="This month's spend if the recent pace holds to its end.",
    )
    month_limit = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        allow_null=True,
        help_text="The resource's own month limit as money; with resource_uuid only.",
    )
    runs_out = serializers.DateField(
        allow_null=True,
        help_text="When the month limit is reached at the recent pace, if this month.",
    )
    active_keys = serializers.IntegerField()
    paused_keys = serializers.IntegerField()
    charts = ChartSpecSerializer(many=True)


class ResourceApiKeySerializer(ResourceApiKeyStatusSerializer):
    """Reveal view — includes the decrypted key value."""

    api_key = serializers.SerializerMethodField()

    class Meta(ResourceApiKeyStatusSerializer.Meta):
        fields = ResourceApiKeyStatusSerializer.Meta.fields + ("api_key",)

    @extend_schema_field(serializers.CharField())
    def get_api_key(self, api_key: models.ResourceApiKey) -> str:
        return encryption.decrypt_value(api_key.key_ciphertext)


class ResourceApiKeyReportCreatedSerializer(serializers.Serializer):
    """Agent push: a freshly-applied key value (provision / add fulfilment)."""

    resource = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Resource",
        slug_field="uuid",
    )
    client_id = serializers.CharField()
    api_key = serializers.CharField()


class ResourceApiKeySetKeySerializer(serializers.Serializer):
    """Agent push: a rotated key value for an existing key."""

    api_key = serializers.CharField()
    # Backends whose public identifier rotates together with the secret (an S3
    # access key) report the new one here. Backends with a stable client_id
    # (Envoy's "<backend_id>-<n>" slot) omit it and keep the one they were given.
    client_id = serializers.CharField(required=False, allow_blank=True)


class ResourceApiKeySetErredSerializer(serializers.Serializer):
    error_message = serializers.CharField()


class SetResourceSpendingLimitsSerializer(serializers.Serializer):
    """Body of ``set_spending_limits``.

    The component must not be named ``ResourceSpendingLimits``. The Python
    client names the inline ``spending_limits`` object on ``Resource`` that,
    and a clash makes it drop the ``Resource`` model.
    """

    spending_limits = SpendingLimitsField(
        help_text="The resource's spending limits, replacing the current ones: "
        "{component_type: {period: amount}}. A missing or null period clears "
        "that limit; an empty object clears them all.",
    )
