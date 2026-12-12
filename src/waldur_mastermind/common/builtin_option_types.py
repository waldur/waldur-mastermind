"""The option types Waldur ships with.

Declared in the order the API lists them (the type enum of an offering's
option definitions); ``option_types.autodiscover()`` imports this module
before any app's ``option_types``, so app types come after these.
"""

from rest_framework import serializers

from waldur_mastermind.common.option_types import OptionType
from waldur_mastermind.common.serializers import (
    CIDR_FIELD_TYPE,
    CIDR_POLICY_KEYS,
    IPSEC_POLICY_KEYS,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    K8S_CLUSTER_CONFIG_FIELD_TYPE,
    K8S_EGRESS_RULES_FIELD_TYPE,
    RELEASE_FIELD_TYPE,
    RESOURCE_REFERENCE_FIELD_TYPE,
    SECRET_FIELD_TYPE,
    SECRET_POLICY_KEYS,
    CidrField,
    ConditionalCascadeField,
    EmailListSerializer,
    IpsecVpnConfigField,
    K8sConfigField,
    K8sEgressRulesField,
    OptionPatternValidator,
    ResourceReferenceField,
    SecretField,
    SecretPolicy,
    StorageFolderManagerField,
    StringListSerializer,
    validate_cidr_policy,
    validate_ipsec_policy,
    validate_secret_policy,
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


class _WithPolicy(OptionType, abstract=True):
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


class SelectOpenStackTenant(OptionType, name="select_openstack_tenant"):
    pass


class SelectMultipleOpenStackTenants(
    OptionType, name="select_multiple_openstack_tenants"
):
    value_field = StringListSerializer


class SelectOpenStackInstance(OptionType, name="select_openstack_instance"):
    pass


class SelectMultipleOpenStackInstances(
    OptionType, name="select_multiple_openstack_instances"
):
    value_field = StringListSerializer


class ResourceReference(OptionType, name=RESOURCE_REFERENCE_FIELD_TYPE):
    value_field = ResourceReferenceField
    stores_cleaned = True

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {"config": option.get("resource_reference_config")}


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


class K8sClusterConfig(_WithPolicy, name=K8S_CLUSTER_CONFIG_FIELD_TYPE):
    value_field = K8sConfigField
    # load_balancer is left out: clusters ordered before it existed lack it
    # and had one, which a rule on a flag would read as unticked.
    visible_if_keys = ("install_longhorn", "topology")


class K8sEgressRules(_WithPolicy, name=K8S_EGRESS_RULES_FIELD_TYPE):
    value_field = K8sEgressRulesField


class StorageFolderManager(OptionType, name="storage_folder_manager"):
    value_field = StorageFolderManagerField


class Cidr(_WithPolicy, name=CIDR_FIELD_TYPE):
    value_field = CidrField
    policy_keys = CIDR_POLICY_KEYS

    def validate_policy(self, configs):
        return validate_cidr_policy(configs)


class IpsecVpnConfig(_WithPolicy, name=IPSEC_VPN_CONFIG_FIELD_TYPE):
    value_field = IpsecVpnConfigField
    policy_keys = IPSEC_POLICY_KEYS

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


class Secret(OptionType, name=SECRET_FIELD_TYPE):
    """Never stored with the other values: the caller stores it encrypted."""

    value_field = SecretField
    stored_with_values = False
    policy_keys = SECRET_POLICY_KEYS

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
