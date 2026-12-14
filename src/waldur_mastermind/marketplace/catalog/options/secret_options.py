"""Secret options of an offering.

A secret option holds a sensitive value (a VPN pre-shared key, an API token,
a kubeconfig) whose value is never stored in plain text with an order or
offering. This module answers which of an offering's options are secrets,
what policy each declares, and strips secret values out of order attributes.
The secret values themselves are stored against the resource by
``resources.option_secrets``.
"""

from waldur_mastermind.common.secrets import (
    SecretPolicy,
    strip_secret_options,
)
from waldur_mastermind.marketplace import option_registry
from waldur_mastermind.marketplace.option_registry import OptionSchema


def _is_sensitive(option):
    return option_registry.of(option).sensitive


def secret_options(offering):
    """The offering's secret options by name.

    An option defined both for orders and for resources takes its resource
    definition, the one a later change is checked against.
    """
    return {
        **OptionSchema.of_order(offering).matching(_is_sensitive),
        **OptionSchema.of_resource(offering).matching(_is_sensitive),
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
