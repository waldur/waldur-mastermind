"""The option types Waldur ships with, and the order of the type enum.

``option_types.autodiscover()`` imports this module before any app's
``option_types``. Types whose rules live in an app are declared there (the
marketplace's Kubernetes types); ``API_TYPE_ORDER`` keeps every type where the
API has always listed it, wherever it is declared.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.cidr import (
    CIDR_FIELD_TYPE,
    CIDR_POLICY_KEYS,
    CidrField,
    CidrOptionPolicySerializer,
    validate_cidr_policy,
)
from waldur_mastermind.common.ipsec import (
    IPSEC_POLICY_KEYS,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    IpsecPolicySerializer,
    IpsecVpnConfigField,
    check_ipsec_overlaps,
    validate_ipsec_option_references,
    validate_ipsec_policy,
)
from waldur_mastermind.common.option_types import (
    OptionType,
    pin_order,
    pin_policy_order,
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
    ResourceReferenceField,
    StorageFolderManagerField,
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

# -- Shared behaviour ---------------------------------------------------------


class _Number(OptionType, abstract=True):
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


class WithPolicy(OptionType, abstract=True):
    """A field that takes the option's policy from its default_configs."""

    stores_cleaned = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {"default_configs": option.get("default_configs")}


# -- The types, in the API's order --------------------------------------------


class Boolean(OptionType, name="boolean"):
    value_field = serializers.BooleanField
    controls_visibility = True


class Integer(_Number, name="integer"):
    can_be_unique = True


class Money(_Number, name="money"):
    pass


class String(_Text, name="string"):
    pass


class Text(_Text, name="text"):
    pass


class HtmlText(OptionType, name="html_text"):
    pass


class SelectString(_Choice, name="select_string"):
    value_field = serializers.ChoiceField
    can_be_unique = True


class SelectStringMulti(_Choice, name="select_string_multi"):
    value_field = serializers.MultipleChoiceField


class ResourceReference(OptionType, name=RESOURCE_REFERENCE_FIELD_TYPE):
    value_field = ResourceReferenceField
    stores_cleaned = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {"config": option.get("resource_reference_config")}

    def can_seed_from(self, resource_option, order_option):
        # A reference to existing resources takes the ordered value only from
        # an order option that checked it by the same rules; anything else in
        # the order's attributes was never looked up.
        return order_option.get("type") == self.name and (
            order_option.get("resource_reference_config")
            == resource_option.get("resource_reference_config")
        )


class Date(OptionType, name="date"):
    value_field = serializers.DateField


class Time(OptionType, name="time"):
    value_field = serializers.TimeField


class ConditionalCascade(OptionType, name="conditional_cascade"):
    value_field = ConditionalCascadeField


class ComponentMultiplier(_Number, name="component_multiplier"):
    pass


class ComponentFormula(_Number, name="component_formula"):
    pass


class ComponentSum(OptionType, name="component_sum"):
    """Calculated from the order's limits; the customer never fills it in."""

    takes_input = False
    stored_with_values = False


class StorageFolderManager(OptionType, name="storage_folder_manager"):
    value_field = StorageFolderManagerField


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

    def check_definition(self, option):
        if option.get("default"):
            # It would be stored in plain text in the offering.
            raise serializers.ValidationError(
                {"default": _("A secret option has no default value.")}
            )
        return option

    def validate_policy(self, configs):
        return validate_secret_policy(configs)


class Release(OptionType, name=RELEASE_FIELD_TYPE):
    """The order form's pick of an offering release. Its value is a version,
    which the offering's release rules check (marketplace.catalog.releases);
    here it is only a string, never required."""

    def build_field(self, name, option, *, optional, stored, trust_provider_end):
        # Null, like empty, names no release.
        return serializers.CharField(required=False, allow_blank=True, allow_null=True)


# -- Legacy -------------------------------------------------------------------


class SelectMultipleEmails(OptionType, name="select_multiple_emails"):
    """Still checked for the offerings that have it; not offered for new ones."""

    value_field = EmailListSerializer
    declarable = False
