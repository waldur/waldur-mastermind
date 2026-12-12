"""Secret option type: policy, serializer, value field, and stripping helpers."""

import re

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.logging.sentry import register_secret_value

SECRET_FIELD_TYPE = "secret"

SECRET_SOURCE_CUSTOMER = "customer"
SECRET_SOURCE_PROVIDER = "provider"
SECRET_SOURCES = (
    (SECRET_SOURCE_CUSTOMER, "The customer enters it"),
    (SECRET_SOURCE_PROVIDER, "The provider or its site agent sets it"),
)
SECRET_DEFAULT_MIN_LENGTH = 1
SECRET_DEFAULT_MAX_LENGTH = 4096
SECRET_MAX_LENGTH_CAP = 65536

# The keys of a secret option's default_configs.
SECRET_POLICY_KEYS = (
    "secret_source",
    "customer_can_reveal",
    "min_length",
    "max_length",
    "multiline",
)

# Control characters a single-line secret may not hold; with multiline, a
# line break (CR, LF) and a tab are allowed too.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_MULTILINE_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class SecretPolicy:
    """The rules of a secret option, from its default_configs.

    Every key is optional. A customer-sourced secret is shown to customers
    only as set, unless customer_can_reveal says otherwise; a provider-sourced
    one may be revealed by default.
    """

    def __init__(self, configs=None):
        configs = configs or {}
        self.source = configs.get("secret_source") or SECRET_SOURCE_CUSTOMER
        reveal = configs.get("customer_can_reveal")
        self.customer_can_reveal = (
            bool(reveal)
            if reveal is not None
            else self.source == SECRET_SOURCE_PROVIDER
        )
        self.min_length = configs.get("min_length") or SECRET_DEFAULT_MIN_LENGTH
        self.max_length = min(
            configs.get("max_length") or SECRET_DEFAULT_MAX_LENGTH,
            SECRET_MAX_LENGTH_CAP,
        )
        self.multiline = bool(configs.get("multiline"))

    @property
    def customer_sets(self):
        return self.source == SECRET_SOURCE_CUSTOMER

    def clean(self, value):
        """Check a secret value without ever echoing it; returns it unchanged."""
        if not isinstance(value, str):
            raise serializers.ValidationError(_("Enter the secret as text."))
        if not self.min_length <= len(value) <= self.max_length:
            raise serializers.ValidationError(
                _("Enter %(min)s to %(max)s characters.")
                % {"min": self.min_length, "max": self.max_length}
            )
        if self.multiline:
            if _MULTILINE_CONTROL_CHARACTERS.search(value):
                raise serializers.ValidationError(
                    _("The secret may not hold control characters.")
                )
        elif _CONTROL_CHARACTERS.search(value):
            raise serializers.ValidationError(
                _("The secret must be a single line, without control characters.")
            )
        register_secret_value(value)
        return value


def validate_secret_policy(attrs):
    """Check a secret policy as an offering saves it."""
    errors = {}
    low = attrs.get("min_length", SECRET_DEFAULT_MIN_LENGTH)
    high = attrs.get("max_length", SECRET_DEFAULT_MAX_LENGTH)
    if high > SECRET_MAX_LENGTH_CAP:
        errors["max_length"] = _("Enter at most %s.") % SECRET_MAX_LENGTH_CAP
    elif low > high:
        errors["max_length"] = _(
            "The longest length must not be lower than the shortest."
        )
    if errors:
        raise serializers.ValidationError(errors)
    return attrs


class SecretPolicySerializer(serializers.Serializer):
    """The rules of a secret option (its default_configs)."""

    secret_source = serializers.ChoiceField(
        choices=SECRET_SOURCES,
        required=False,
        help_text=_(
            "Who sets the secret: the customer (when ordering, or later) or the "
            "provider and its site agent. customer when omitted."
        ),
    )
    customer_can_reveal = serializers.BooleanField(
        required=False,
        help_text=_(
            "Whether users holding RESOURCE.REVEAL_API_KEY on the resource's "
            "project or organization may read the secret back. When omitted: "
            "no for a customer-set secret, yes for a provider-set one."
        ),
    )
    min_length = serializers.IntegerField(
        min_value=1, required=False, help_text=_("1 when omitted.")
    )
    max_length = serializers.IntegerField(
        min_value=1,
        required=False,
        help_text=_("4096 when omitted; at most 65536."),
    )
    multiline = serializers.BooleanField(
        required=False,
        help_text=_(
            "Whether the secret may span lines, such as a PEM key or a "
            "kubeconfig. Off when omitted."
        ),
    )

    def validate(self, attrs):
        return validate_secret_policy(attrs)


class SecretField(serializers.Field):
    """A secret the customer enters, checked against the option's policy.

    Never stored with the other values: validate_options drops it, and the
    caller stores it encrypted (see get_submitted_secrets). An empty value
    sets nothing. A provider-sourced secret refuses any value from here.
    """

    def __init__(self, *args, **kwargs):
        self.policy = SecretPolicy(kwargs.pop("default_configs", None))
        self.trust_provider_end = kwargs.pop("trust_provider_end", False)
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        if data == "":
            if self.required:
                raise serializers.ValidationError(_("Enter a value."))
            return data
        if self.trust_provider_end:
            raise serializers.ValidationError(
                _("Set this secret with the set_option_secret action.")
            )
        if not self.policy.customer_sets:
            raise serializers.ValidationError(
                _("The provider sets this secret; leave it out.")
            )
        return self.policy.clean(data)

    def to_representation(self, value):
        # A stored secret is never shown; only whether it is set.
        return None


def is_secret_option(option):
    return isinstance(option, dict) and option.get("type") == SECRET_FIELD_TYPE


def strip_secret_options(values, names):
    """``values`` without the values of the secret options ``names``.

    A secret is never stored with the other values, even under an option
    nothing validated.
    """
    if not isinstance(values, dict) or not names or not set(names) & set(values):
        return values
    return {key: value for key, value in values.items() if key not in names}
