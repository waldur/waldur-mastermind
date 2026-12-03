"""Network and secret options of an offering: cidr, ipsec_vpn_config, secret.

All three are generic option types, valid as order and as resource options of
any offering. Their values are checked by the fields in ``common.serializers``.
This module holds what needs the offering or the resource:

- the references an ipsec_vpn_config option makes to cidr options
  (``no_overlap_with``), checked when the offering is saved;
- which ordered values may seed a new resource's options;
- which options hold secrets (a VPN pre-shared key, an API token, a
  kubeconfig) and their policy, and taking their values out of what is stored
  with an order. The secret values themselves are stored against the resource
  by ``resources.option_secrets``.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import (
    CIDR_FIELD_TYPE,
    NETWORK_FIELD_TYPES,
    RESOURCE_REFERENCE_FIELD_TYPE,
    SecretPolicy,
    is_ipsec_option,
    is_secret_option,
    strip_secret_options,
)


def _options(options_set):
    return (options_set or {}).get("options") or {}


def secret_options(offering):
    """The offering's secret options by name.

    An option defined both for orders and for resources takes its resource
    definition, the one a later change is checked against.
    """
    return {
        name: option
        for options in (
            _options(offering.options),
            _options(offering.resource_options),
        )
        for name, option in options.items()
        if is_secret_option(option)
    }


def secret_policy(offering, option_name):
    """The policy of the offering's secret option, or None when there is none."""
    option = secret_options(offering).get(option_name)
    if option is None:
        return None
    return SecretPolicy(option.get("default_configs"))


def strip_secrets(offering, attributes):
    """Order attributes without the value of any secret option.

    Validated values never hold one. This covers what is stored as sent: the
    attributes of an offering without order options, a value named like a
    resource option only, and the option changes of an update order.
    """
    names = set(secret_options(offering))
    attributes = strip_secret_options(attributes, names)
    if isinstance(attributes, dict):
        for key in ("new_options", "old_options"):
            nested = attributes.get(key)
            stripped = strip_secret_options(nested, names)
            if stripped is not nested:
                attributes = {**attributes, key: stripped}
    return attributes


def can_seed_resource_option(offering, name):
    """Whether a new resource's option ``name`` may take the ordered value.

    A network resource option takes it only from an order option of the same
    name and type, the only value that was checked when ordered.
    """
    option = _options(offering.resource_options).get(name) or {}
    ordered = _options(offering.options).get(name) or {}
    # A reference to existing resources takes the ordered value only from an
    # order option that checked it by the same rules; anything else in the
    # order's attributes was never looked up.
    if option.get("type") == RESOURCE_REFERENCE_FIELD_TYPE:
        return ordered.get("type") == RESOURCE_REFERENCE_FIELD_TYPE and (
            ordered.get("resource_reference_config")
            == option.get("resource_reference_config")
        )
    if option.get("type") not in NETWORK_FIELD_TYPES:
        return True
    return ordered.get("type") == option.get("type")


def validate_option_references(options, order_options=None, field="options"):
    """Refuse a no_overlap_with that names no cidr option.

    Order options name order options. Resource options name resource options,
    or order options, whose value the resource's attributes hold.
    """
    for name, option in (options or {}).items():
        if not is_ipsec_option(option):
            continue
        for reference in (option.get("default_configs") or {}).get(
            "no_overlap_with"
        ) or []:
            target = (options or {}).get(reference) or (order_options or {}).get(
                reference
            )
            if (target or {}).get("type") != CIDR_FIELD_TYPE:
                raise serializers.ValidationError(
                    {
                        field: _(
                            "Option %(name)s: no_overlap_with names %(reference)s, "
                            "which is not a cidr option of this offering."
                        )
                        % {"name": name, "reference": reference}
                    }
                )
