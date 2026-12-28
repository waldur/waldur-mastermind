"""The option types Waldur ships with, and the order of the type enum.

``option_registry.autodiscover()`` imports this module before any app's
``option_types``. Types whose rules live in an app are declared there
(marketplace's own types, Kubernetes cluster types, OpenStack pickers);
``API_TYPE_ORDER`` keeps every type where the API has always listed it,
wherever it is declared.
"""

import re

from django.utils import formats
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.html import strip_tags
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.cidr import (
    CIDR_FIELD_TYPE,
    CIDR_POLICY_KEYS,
    CidrField,
    CidrOptionPolicySerializer,
    validate_cidr_policy,
)
from waldur_mastermind.common.enums import VisibleIfOperators
from waldur_mastermind.common.ipsec import (
    IPSEC_POLICY_KEYS,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    IpsecPolicySerializer,
    IpsecVpnConfigField,
    check_ipsec_overlaps,
    validate_ipsec_option_references,
    validate_ipsec_policy,
)
from waldur_mastermind.common.secrets import (
    SECRET_FIELD_TYPE,
    SECRET_POLICY_KEYS,
    SecretField,
    SecretPolicy,
    SecretPolicySerializer,
    validate_secret_policy,
)
from waldur_mastermind.common.serializers import (
    RELEASE_FIELD_TYPE,
    RESOURCE_REFERENCE_FIELD_TYPE,
    ConditionalCascadeField,
    EmailListSerializer,
    OptionPatternValidator,
    StorageFolderManagerField,
)
from waldur_mastermind.marketplace.option_registry.registry import (
    OptionType,
    pin_order,
    pin_policy_order,
)

# The type enum's order, as the API has always listed it. A type declared in an
# app keeps its place here; a new one goes after these.
API_TYPE_ORDER = (
    "boolean",
    "integer",
    "money",
    "string",
    "text",
    "html_text",
    "select_string",
    "select_string_multi",
    "select_openstack_tenant",
    "select_multiple_openstack_tenants",
    "select_openstack_instance",
    "select_multiple_openstack_instances",
    RESOURCE_REFERENCE_FIELD_TYPE,
    "date",
    "time",
    "conditional_cascade",
    "component_multiplier",
    "component_formula",
    "component_sum",
    "k8s_cluster_config",
    "k8s_egress_rules",
    "storage_folder_manager",
    CIDR_FIELD_TYPE,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    SECRET_FIELD_TYPE,
    RELEASE_FIELD_TYPE,
)
pin_order(API_TYPE_ORDER)
pin_policy_order(
    (
        "k8s_cluster_config",
        CIDR_FIELD_TYPE,
        SECRET_FIELD_TYPE,
        IPSEC_VPN_CONFIG_FIELD_TYPE,
    )
)

# -- Shared behavior ----------------------------------------------------------


class NumberOption(OptionType, abstract=True):
    """An integer the provider may bound with min and max."""

    value_field = serializers.IntegerField

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        params = {}
        if "min" in option:
            params["min_value"] = option.get("min")
        if "max" in option:
            params["max_value"] = option.get("max")
        return params


class _Text(OptionType, abstract=True):
    """Typed text: a pattern checks what the user typed, before a transform."""

    accepts_pattern = True
    accepts_transform = True
    can_be_unique = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        if not option.get("pattern"):
            return {}
        return {
            "validators": [
                OptionPatternValidator(
                    name, option["pattern"], option.get("pattern_error")
                )
            ],
            # The submitted value is stored as is, so check it untrimmed.
            "trim_whitespace": False,
        }


class _Choice(OptionType, abstract=True):
    """A pick among the provider's choices."""

    controls_visibility = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        if "choices" in option:
            return {"choices": option["choices"]}
        return {}

    def visible_if_values_valid(self, option, values):
        choices = option.get("choices") or []
        return all(isinstance(value, str) and value in choices for value in values)


class WithPolicy(OptionType, abstract=True):
    """A field that takes the option's policy from its default_configs."""

    stores_cleaned = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {"default_configs": option.get("default_configs")}


# -- The types, in the API's order --------------------------------------------


class Boolean(OptionType, name="boolean"):
    value_field = serializers.BooleanField
    controls_visibility = True
    # An unticked checkbox is not submitted at all.
    value_when_missing = False

    def visible_if_error(self, option, operator, keys, values):
        if operator == VisibleIfOperators.NOT_EMPTY and not keys:
            # A switch the customer never touched sends nothing, one ticked
            # and unticked sends false: the same "off" would hide the option
            # in one case and show it in the other.
            return _(
                "Option %(field)s referenced by option %(name)s is a "
                "switch: list the values that show the option instead."
            )
        return super().visible_if_error(option, operator, keys, values)

    def visible_if_values_valid(self, option, values):
        return all(isinstance(value, bool) for value in values)

    def visible_if_matches(self, option, value, values):
        # A missing value is unticked; otherwise a "show when unchecked" rule
        # never matches.
        if value is None:
            value = self.value_when_missing
        try:
            value = serializers.BooleanField().to_internal_value(value)
        except serializers.ValidationError:
            return False
        return any(isinstance(item, bool) and item is value for item in values)


class Integer(NumberOption, name="integer"):
    can_be_unique = True
    comparable = True
    is_quantity = True

    def stored_forms(self, value):
        # Stored as submitted, an integer option may hold 5 or "5".
        try:
            number = int(value)
        except (TypeError, ValueError):
            return [value]
        return [number, str(number)]


class Money(NumberOption, name="money"):
    comparable = True


class String(_Text, name="string"):
    pass


class Text(_Text, name="text"):
    pass


# Ends of blocks and lines become spaces before the tags go, so
# "<p>Line one</p><p>Line two</p>" reads "Line one Line two".
_BLOCK_BOUNDARY = re.compile(r"</(p|div|li|h[1-6])\s*>|<br\s*/?>", re.IGNORECASE)


class HtmlText(OptionType, name="html_text"):
    def value_as_text(self, value):
        spaced = _BLOCK_BOUNDARY.sub(lambda match: match.group(0) + " ", str(value))
        return " ".join(strip_tags(spaced).split())


class SelectString(_Choice, name="select_string"):
    value_field = serializers.ChoiceField
    can_be_unique = True

    def visible_if_matches(self, option, value, values):
        return isinstance(value, str) and value in values


class SelectStringMulti(_Choice, name="select_string_multi"):
    value_field = serializers.MultipleChoiceField

    def visible_if_matches(self, option, value, values):
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list | tuple | set):
            return False
        return any(isinstance(item, str) and item in values for item in value)


class Date(OptionType, name="date"):
    value_field = serializers.DateField

    def value_as_text(self, value):
        # A date that does not parse is shown as it is.
        if not value:
            return None
        if isinstance(value, str):
            parsed = parse_datetime(value)
            value = parsed.date() if parsed else parse_date(value)
            if value is None:
                return None
        return formats.date_format(value, "DATE_FORMAT")


class Time(OptionType, name="time"):
    value_field = serializers.TimeField


class ConditionalCascade(OptionType, name="conditional_cascade"):
    value_field = ConditionalCascadeField

    def check_definition(self, attrs):
        if not attrs.get("cascade_config"):
            raise serializers.ValidationError(
                "cascade_config is required for conditional_cascade type"
            )
        return attrs


class ComponentMultiplier(NumberOption, name="component_multiplier"):
    def check_definition(self, attrs):
        if not attrs.get("component_multiplier_config"):
            raise serializers.ValidationError(
                "component_multiplier_config is required for component_multiplier type"
            )
        return attrs


class StorageFolderManager(OptionType, name="storage_folder_manager"):
    value_field = StorageFolderManagerField

    def check_definition(self, attrs):
        if not attrs.get("storage_folder_config"):
            raise serializers.ValidationError(
                "storage_folder_config is required for storage_folder_manager type"
            )
        return attrs


class Cidr(WithPolicy, name=CIDR_FIELD_TYPE):
    value_field = CidrField
    policy_keys = CIDR_POLICY_KEYS
    Policy = CidrOptionPolicySerializer

    def validate_policy(self, configs):
        return validate_cidr_policy(configs)

    def can_seed_from(self, resource_option, order_option):
        return order_option.get("type") == self.name


class IpsecVpnConfig(WithPolicy, name=IPSEC_VPN_CONFIG_FIELD_TYPE):
    value_field = IpsecVpnConfigField
    policy_keys = IPSEC_POLICY_KEYS
    Policy = IpsecPolicySerializer

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {
            **super().field_kwargs(
                name, option, stored=stored, trust_provider_end=trust_provider_end
            ),
            # The provider end of a stored tunnel is kept unless the provider
            # itself changes it.
            "stored_value": stored.get(name),
            "trust_provider_end": trust_provider_end,
        }

    def validate_policy(self, configs):
        return validate_ipsec_policy(configs)

    def can_seed_from(self, resource_option, order_option):
        return order_option.get("type") == self.name

    def check_option_references(self, options, order_options=None, *, field="options"):
        validate_ipsec_option_references(options, order_options, field=field)

    def check_values(self, options, validated_data, stored):
        check_ipsec_overlaps(options, validated_data, stored)


class Secret(OptionType, name=SECRET_FIELD_TYPE):
    """Never stored with the other values: the caller stores it encrypted."""

    value_field = SecretField
    stored_with_values = False
    sensitive = True
    policy_keys = SECRET_POLICY_KEYS
    Policy = SecretPolicySerializer

    def build_field(self, name, option, *, optional, stored, trust_provider_end):
        # Never a default value; and a secret the provider sets is not the
        # customer's to give, required or not.
        default_configs = option.get("default_configs")
        return SecretField(
            default_configs=default_configs,
            trust_provider_end=trust_provider_end,
            required=(
                bool(option.get("required"))
                and not optional
                and SecretPolicy(default_configs).customer_sets
            ),
        )

    def check_definition(self, attrs):
        if attrs.get("default"):
            # It would be stored in plain text in the offering.
            raise serializers.ValidationError(
                {"default": _("A secret option has no default value.")}
            )
        return attrs

    def validate_policy(self, configs):
        return validate_secret_policy(configs)


class Release(OptionType, name=RELEASE_FIELD_TYPE):
    """Picked from the offering's published releases; catalog checks it."""

    def build_field(self, name, option, *, optional, stored, trust_provider_end):
        # Checked by catalog.releases once the offering is known; the field
        # only accepts a string and lets a cleared value through.
        return serializers.CharField(required=False, allow_blank=True, allow_null=True)


# -- Legacy: still checked on existing offerings, not offered to new ones -----


class SelectMultipleEmails(OptionType, name="select_multiple_emails"):
    value_field = EmailListSerializer
    declarable = False
