"""CIDR network option type: policy, serializer, and value field."""

import ipaddress
import logging
import re
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

logger = logging.getLogger(__name__)

_DOMAIN_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
# The last label must hold a letter, so an IP address is not taken for a name.
_DOMAIN_TOP_LABEL = r"(?!-)(?=[a-z0-9-]*[a-z])[a-z0-9-]{1,63}(?<!-)"
# A hostname of two or more labels, optionally led by a "*." wildcard.
DOMAIN_PATTERN = re.compile(
    rf"^(\*\.)?(?:{_DOMAIN_LABEL}\.)+{_DOMAIN_TOP_LABEL}$", re.IGNORECASE
)
# An address with an explicit prefix length: no netmask form, no zone id.
_CIDR_SHAPE = re.compile(r"^[0-9a-f.:]+/\d{1,3}$", re.IGNORECASE)
MAX_DOMAIN_LENGTH = 253

CIDR_FIELD_TYPE = "cidr"

IP_VERSION_IPV4 = "ipv4"
IP_VERSION_IPV6 = "ipv6"
IP_VERSION_ANY = "any"
IP_VERSIONS = (
    (IP_VERSION_IPV4, "IPv4 only"),
    (IP_VERSION_IPV6, "IPv6 only"),
    (IP_VERSION_ANY, "IPv4 or IPv6"),
)
_IP_VERSION_NUMBERS = {IP_VERSION_IPV4: 4, IP_VERSION_IPV6: 6}
_MAX_PREFIX_LENGTH = {4: 32, 6: 128}
# A list longer than this is refused even without max_items: entries are
# compared with each other for overlaps.
MAX_CIDR_ITEMS = 256

# The keys of a cidr option's default_configs.
CIDR_POLICY_KEYS = (
    "ip_version",
    "prefix_length_min",
    "prefix_length_max",
    "allowed_ranges",
    "excluded_ranges",
    "multiple",
    "max_items",
)

CIDR_FORMAT_ERROR = _("Enter a network in CIDR notation, such as 10.0.0.0/16.")


def parse_network(value, strict=True):
    """The IPv4 or IPv6 network ``value`` writes, with an explicit prefix length.

    A bare address, a netmask or a zone id is refused. With ``strict`` the
    address must be the network's own, without host bits. Raises ValueError.
    """
    if not isinstance(value, str):
        raise ValueError(value)
    value = value.strip()
    if not _CIDR_SHAPE.match(value):
        raise ValueError(value)
    return ipaddress.ip_network(value, strict=strict)


def _overlaps(first, second):
    return first.version == second.version and first.overlaps(second)


def _subnet_of(network, other):
    return network.version == other.version and network.subnet_of(other)


def clean_network(value):
    """The network ``value`` writes, without host bits, or a ValidationError.

    A network with host bits set is refused with the network it lies in, so
    the user sees what they probably meant.
    """
    try:
        return parse_network(value)
    except ValueError:
        pass
    try:
        loose = parse_network(value, strict=False)
    except ValueError:
        raise serializers.ValidationError(CIDR_FORMAT_ERROR)
    raise serializers.ValidationError(
        _("%(value)s has host bits set. Did you mean %(network)s?")
        % {"value": value.strip(), "network": loose}
    )


def _policy_networks(ranges):
    """Networks of a stored policy; one written around its check is skipped."""
    networks = []
    for item in ranges or []:
        try:
            networks.append(parse_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid network %r in an option policy.", item)
    return networks


class CidrPolicy:
    """The rules a cidr option's value, or an IPsec option's remote subnets, obey.

    Built from the option's default_configs; every key is optional. An empty
    policy accepts any IPv4 or IPv6 network.
    """

    def __init__(self, configs=None):
        configs = configs or {}
        self.ip_version = configs.get("ip_version") or IP_VERSION_ANY
        self.prefix_length_min = configs.get("prefix_length_min")
        self.prefix_length_max = configs.get("prefix_length_max")
        self.allowed_ranges = _policy_networks(configs.get("allowed_ranges"))
        self.excluded_ranges = _policy_networks(configs.get("excluded_ranges"))
        self.multiple = bool(configs.get("multiple"))
        self.max_items = configs.get("max_items")

    def clean_network(self, value):
        """One network checked against the policy, as an ipaddress network."""
        if not isinstance(value, str):
            raise serializers.ValidationError(CIDR_FORMAT_ERROR)
        network = clean_network(value)
        version = _IP_VERSION_NUMBERS.get(self.ip_version)
        if version and network.version != version:
            raise serializers.ValidationError(
                _("Enter an IPv%(version)s network.") % {"version": version}
            )
        if (
            self.prefix_length_min is not None
            and network.prefixlen < self.prefix_length_min
        ):
            raise serializers.ValidationError(
                _("The network is too large: the prefix length must be at least /%s.")
                % self.prefix_length_min
            )
        if (
            self.prefix_length_max is not None
            and network.prefixlen > self.prefix_length_max
        ):
            raise serializers.ValidationError(
                _("The network is too small: the prefix length must be at most /%s.")
                % self.prefix_length_max
            )
        if self.allowed_ranges and not any(
            _subnet_of(network, allowed) for allowed in self.allowed_ranges
        ):
            raise serializers.ValidationError(
                _("%(network)s is not inside the allowed ranges: %(ranges)s.")
                % {
                    "network": network,
                    "ranges": ", ".join(str(item) for item in self.allowed_ranges),
                }
            )
        for excluded in self.excluded_ranges:
            if _overlaps(network, excluded):
                raise serializers.ValidationError(
                    _("%(network)s overlaps the excluded range %(range)s.")
                    % {"network": network, "range": excluded}
                )
        return network

    def clean_networks(self, values, allow_empty=True):
        """A list of networks: each checked, none overlapping another."""
        if not isinstance(values, list):
            raise serializers.ValidationError(_("Enter a list of networks."))
        if not values and not allow_empty:
            raise serializers.ValidationError(_("Enter at least one network."))
        limit = min(self.max_items or MAX_CIDR_ITEMS, MAX_CIDR_ITEMS)
        if len(values) > limit:
            raise serializers.ValidationError(_("Enter at most %s networks.") % limit)
        networks = []
        errors = {}
        for index, value in enumerate(values):
            try:
                networks.append(self.clean_network(value))
            except serializers.ValidationError as e:
                errors[index] = e.detail
        if errors:
            raise serializers.ValidationError(errors)
        for index, network in enumerate(networks):
            for other in networks[:index]:
                if _overlaps(network, other):
                    raise serializers.ValidationError(
                        _("%(network)s overlaps %(other)s.")
                        % {"network": network, "other": other}
                    )
        return [str(network) for network in networks]

    def clean_value(self, value, required=False):
        """A cidr option's value: one network, or a list when ``multiple``.

        With ``multiple``, a single network sent as a string is taken as a
        list of one.
        """
        if self.multiple:
            if isinstance(value, str):
                value = [value]
            return self.clean_networks(value, allow_empty=not required)
        if isinstance(value, list):
            raise serializers.ValidationError(_("Enter a single network."))
        return str(self.clean_network(value))


def validate_cidr_policy(attrs, ip_version_key="ip_version"):
    """Check a cidr policy as an offering saves it, and normalize its ranges.

    Returns the policy; raises a ValidationError keyed by the policy's keys.
    """
    errors: dict[str, Any] = {}
    version = _IP_VERSION_NUMBERS.get(attrs.get(ip_version_key) or IP_VERSION_ANY)
    highest = _MAX_PREFIX_LENGTH[version] if version else _MAX_PREFIX_LENGTH[6]
    for key in ("prefix_length_min", "prefix_length_max"):
        length = attrs.get(key)
        if length is not None and not 0 <= length <= highest:
            errors[key] = _("Enter a prefix length from 0 to %s.") % highest
    low = attrs.get("prefix_length_min")
    high = attrs.get("prefix_length_max")
    if not errors and low is not None and high is not None and low > high:
        errors["prefix_length_max"] = _(
            "The largest prefix length must not be lower than the smallest."
        )
    for key in ("allowed_ranges", "excluded_ranges"):
        if key not in attrs:
            continue
        ranges = []
        for item in attrs[key]:
            try:
                network = clean_network(item)
            except serializers.ValidationError as e:
                errors[key] = e.detail
                break
            if version and network.version != version:
                errors[key] = _("%(network)s is not an IPv%(version)s network.") % {
                    "network": network,
                    "version": version,
                }
                break
            ranges.append(str(network))
        else:
            attrs[key] = ranges
    max_items = attrs.get("max_items")
    if max_items is not None and max_items > MAX_CIDR_ITEMS:
        errors["max_items"] = _("Enter at most %s.") % MAX_CIDR_ITEMS
    if errors:
        raise serializers.ValidationError(errors)
    return attrs


class CidrPolicySerializer(serializers.Serializer):
    """The rules of networks entered as CIDR (a cidr option's default_configs)."""

    ip_version = serializers.ChoiceField(
        choices=IP_VERSIONS,
        required=False,
        help_text=_("Which IP version the network may be. Any when omitted."),
    )
    prefix_length_min = serializers.IntegerField(
        min_value=0,
        max_value=128,
        required=False,
        help_text=_("The smallest prefix length allowed, that is the largest network."),
    )
    prefix_length_max = serializers.IntegerField(
        min_value=0,
        max_value=128,
        required=False,
        help_text=_("The largest prefix length allowed, that is the smallest network."),
    )
    allowed_ranges = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "Networks the value must lie inside one of, such as the private "
            "ranges 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 and fc00::/7. "
            "Any network when empty."
        ),
    )
    excluded_ranges = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("Networks the value must not overlap."),
    )
    max_items = serializers.IntegerField(
        min_value=1,
        required=False,
        help_text=_("For a list: the most networks it may hold."),
    )

    def validate(self, attrs):
        return validate_cidr_policy(attrs)


class CidrOptionPolicySerializer(CidrPolicySerializer):
    multiple = serializers.BooleanField(
        required=False,
        help_text=_("Whether the value is a list of networks. Off when omitted."),
    )


class CidrField(serializers.Field):
    """A network in CIDR notation, or a list of them, under the option's policy.

    Stored normalized: without surrounding whitespace, IPv6 compressed and in
    lower case.
    """

    def __init__(self, *args, **kwargs):
        self.policy = CidrPolicy(kwargs.pop("default_configs", None))
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        return self.policy.clean_value(data, required=self.required)

    def to_representation(self, value):
        return value


def cidr_value_networks(value):
    """The networks of a stored cidr value, a string or a list; bad ones skipped."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return _policy_networks(value)
