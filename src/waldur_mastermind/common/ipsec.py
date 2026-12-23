"""IPsec VPN option type: policy, serializers, value field, and overlap rules."""

import ipaddress
import re
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.cidr import (
    CIDR_FIELD_TYPE,
    DOMAIN_PATTERN,
    MAX_DOMAIN_LENGTH,
    CidrPolicy,
    CidrPolicySerializer,
    _overlaps,
    _policy_networks,
    cidr_value_networks,
)

IPSEC_VPN_CONFIG_FIELD_TYPE = "ipsec_vpn_config"

IPSEC_ENCRYPTION_ALGORITHMS = (
    ("aes128", "AES-128"),
    ("aes192", "AES-192"),
    ("aes256", "AES-256"),
    ("aes128gcm16", "AES-128-GCM"),
    ("aes256gcm16", "AES-256-GCM"),
    ("chacha20poly1305", "ChaCha20-Poly1305"),
)
IPSEC_INTEGRITY_ALGORITHMS = (
    ("sha1", "SHA-1"),
    ("sha256", "SHA-256"),
    ("sha384", "SHA-384"),
    ("sha512", "SHA-512"),
)
IPSEC_DH_GROUPS = (
    (2, "MODP 1024 (group 2)"),
    (5, "MODP 1536 (group 5)"),
    (14, "MODP 2048 (group 14)"),
    (15, "MODP 3072 (group 15)"),
    (16, "MODP 4096 (group 16)"),
    (19, "ECP 256 (group 19)"),
    (20, "ECP 384 (group 20)"),
    (21, "ECP 521 (group 21)"),
    (31, "Curve25519 (group 31)"),
)
# Left out of the allowed lists unless a provider names them.
IPSEC_WEAK_INTEGRITY_ALGORITHMS = ("sha1",)
IPSEC_WEAK_DH_GROUPS = (2, 5)

IKE_VERSION_IKEV1 = "ikev1"
IKE_VERSION_IKEV2 = "ikev2"
IKE_VERSIONS = ((IKE_VERSION_IKEV2, "IKEv2"), (IKE_VERSION_IKEV1, "IKEv1"))
IPSEC_DPD_ACTIONS = (
    ("restart", "Restart the tunnel"),
    ("clear", "Close the tunnel"),
    ("hold", "Hold traffic until the peer is back"),
)

# Built-in phase policies: what applies where the provider sets nothing.
IPSEC_PHASE_DEFAULTS: dict[str, dict[str, Any]] = {
    "phase1": {
        "group_key": "dh_group",
        "groups_key": "dh_groups",
        "lifetime_min": 3600,
        "lifetime_max": 86400,
        "defaults": {
            "encryption": "aes256",
            "integrity": "sha256",
            "dh_group": 14,
            "lifetime": 28800,
        },
    },
    "phase2": {
        "group_key": "pfs_group",
        "groups_key": "pfs_groups",
        "lifetime_min": 900,
        "lifetime_max": 28800,
        "defaults": {
            "encryption": "aes256",
            "integrity": "sha256",
            "pfs_group": 14,
            "lifetime": 3600,
        },
    },
}

# The keys of an ipsec_vpn_config option's default_configs.
IPSEC_POLICY_KEYS = (
    "ikev1_allowed",
    "allow_private_peer",
    "provider_gateway_ip",
    "provider_local_subnets",
    "remote_subnets",
    "no_overlap_with",
    "phase1",
    "phase2",
)

# Networks a VPN peer may not be in unless the offering allows private peers,
# besides what ipaddress calls loopback, link-local, multicast, reserved or
# unspecified. Documentation ranges (RFC 5737, RFC 3849) are accepted.
_NON_PUBLIC_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


def is_public_address(address):
    """Whether a VPN peer at ``address`` can be reached over the internet."""
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    if (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    return not any(
        address.version == network.version and address in network
        for network in _NON_PUBLIC_NETWORKS
    )


_IKE_ID_EMAIL = re.compile(r"^[^@\s]{1,64}@(?P<domain>[^@\s]+)$")


def is_ike_identity(value):
    """Whether ``value`` is an IKE identity: an IP address, an FQDN or user@FQDN."""
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    match = _IKE_ID_EMAIL.match(value)
    domain = match.group("domain") if match else value
    return (
        len(domain) <= MAX_DOMAIN_LENGTH
        and not domain.startswith("*.")
        and bool(DOMAIN_PATTERN.match(domain))
    )


class IpsecPhase1Serializer(serializers.Serializer):
    """IKE (phase 1) proposal of a tunnel."""

    encryption = serializers.ChoiceField(
        choices=IPSEC_ENCRYPTION_ALGORITHMS, required=False
    )
    integrity = serializers.ChoiceField(
        choices=IPSEC_INTEGRITY_ALGORITHMS, required=False
    )
    dh_group = serializers.ChoiceField(choices=IPSEC_DH_GROUPS, required=False)
    lifetime = serializers.IntegerField(
        min_value=1, required=False, help_text=_("In seconds.")
    )


class IpsecPhase2Serializer(serializers.Serializer):
    """ESP (phase 2) proposal of a tunnel."""

    encryption = serializers.ChoiceField(
        choices=IPSEC_ENCRYPTION_ALGORITHMS, required=False
    )
    integrity = serializers.ChoiceField(
        choices=IPSEC_INTEGRITY_ALGORITHMS, required=False
    )
    pfs_group = serializers.ChoiceField(
        choices=IPSEC_DH_GROUPS,
        required=False,
        allow_null=True,
        help_text=_("Null for no perfect forward secrecy."),
    )
    lifetime = serializers.IntegerField(
        min_value=1, required=False, help_text=_("In seconds.")
    )


class IpsecPhase1PolicySerializer(serializers.Serializer):
    encryption = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_ENCRYPTION_ALGORITHMS),
        required=False,
        allow_empty=False,
        help_text=_("Allowed. Every algorithm when omitted."),
    )
    integrity = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_INTEGRITY_ALGORITHMS),
        required=False,
        allow_empty=False,
        help_text=_("Allowed. Every algorithm but sha1 when omitted."),
    )
    dh_groups = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_DH_GROUPS),
        required=False,
        allow_empty=False,
        help_text=_("Allowed. Every group but 2 and 5 when omitted."),
    )
    lifetime_min = serializers.IntegerField(min_value=1, required=False)
    lifetime_max = serializers.IntegerField(min_value=1, required=False)
    defaults = IpsecPhase1Serializer(required=False)


class IpsecPhase2PolicySerializer(serializers.Serializer):
    encryption = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_ENCRYPTION_ALGORITHMS),
        required=False,
        allow_empty=False,
        help_text=_("Allowed. Every algorithm when omitted."),
    )
    integrity = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_INTEGRITY_ALGORITHMS),
        required=False,
        allow_empty=False,
        help_text=_("Allowed. Every algorithm but sha1 when omitted."),
    )
    pfs_groups = serializers.ListField(
        child=serializers.ChoiceField(choices=IPSEC_DH_GROUPS, allow_null=True),
        required=False,
        allow_empty=False,
        help_text=_(
            "Allowed. Every group but 2 and 5 when omitted. Null allows "
            "no perfect forward secrecy."
        ),
    )
    lifetime_min = serializers.IntegerField(min_value=1, required=False)
    lifetime_max = serializers.IntegerField(min_value=1, required=False)
    defaults = IpsecPhase2Serializer(required=False)


class IpsecPolicySerializer(serializers.Serializer):
    """The rules of an ipsec_vpn_config option (its default_configs)."""

    ikev1_allowed = serializers.BooleanField(
        required=False, help_text=_("Whether IKEv1 is accepted. Off when omitted.")
    )
    allow_private_peer = serializers.BooleanField(
        required=False,
        help_text=_(
            "Whether the customer's gateway may have a private, loopback, "
            "link-local, multicast, reserved or CGNAT address. Off when omitted."
        ),
    )
    provider_gateway_ip = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_("The provider's end of new tunnels: its gateway's IP address."),
    )
    provider_local_subnets = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("The provider's end of new tunnels: the networks behind it."),
    )
    remote_subnets = CidrPolicySerializer(
        required=False,
        help_text=_("Rules for the networks behind the customer's gateway."),
    )
    no_overlap_with = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "Names of cidr options whose networks the remote subnets must not "
            "overlap. A resource option may name order options too."
        ),
    )
    phase1 = IpsecPhase1PolicySerializer(
        required=False, help_text=_("Allowed IKE (phase 1) proposals and defaults.")
    )
    phase2 = IpsecPhase2PolicySerializer(
        required=False, help_text=_("Allowed ESP (phase 2) proposals and defaults.")
    )


class IpsecProviderEndSerializer(serializers.Serializer):
    """The provider's end of a tunnel."""

    gateway_ip = serializers.IPAddressField(required=False, allow_null=True)
    local_subnets = serializers.ListField(child=serializers.CharField(), required=False)

    def validate_local_subnets(self, value):
        return CidrPolicy({"multiple": True}).clean_networks(value)


class IpsecDpdSerializer(serializers.Serializer):
    """Dead peer detection."""

    action = serializers.ChoiceField(choices=IPSEC_DPD_ACTIONS)
    interval = serializers.IntegerField(min_value=1, help_text=_("In seconds."))
    timeout = serializers.IntegerField(min_value=1, help_text=_("In seconds."))

    def validate(self, attrs):
        if attrs["timeout"] < attrs["interval"]:
            raise serializers.ValidationError(
                {"timeout": _("The timeout must not be shorter than the interval.")}
            )
        return attrs


class IpsecVpnConfigSerializer(serializers.Serializer):
    """The shape of an ipsec_vpn_config value as a customer sends it."""

    peer_gateway_ip = serializers.CharField(
        max_length=64, help_text=_("Public IP address of the customer's gateway.")
    )
    peer_id = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_("IKE identity of the gateway: an IP address, FQDN or user@FQDN."),
    )
    remote_subnets = serializers.ListField(
        child=serializers.CharField(allow_blank=True),
        help_text=_("Networks behind the customer's gateway."),
    )
    ike_version = serializers.ChoiceField(choices=IKE_VERSIONS, required=False)
    phase1 = IpsecPhase1Serializer(required=False)
    phase2 = IpsecPhase2Serializer(required=False)
    dpd = IpsecDpdSerializer(required=False, allow_null=True)
    provider = IpsecProviderEndSerializer(
        required=False,
        help_text=_("Set by the server; only the provider can change it."),
    )


def _phase_policy(configs, phase):
    """A phase's allowed lists, lifetime limits and defaults, filled in."""
    builtin = IPSEC_PHASE_DEFAULTS[phase]
    configs = configs or {}
    group_key = builtin["group_key"]
    allowed = {
        "encryption": list(
            configs.get("encryption")
            or [key for key, _label in IPSEC_ENCRYPTION_ALGORITHMS]
        ),
        "integrity": list(
            configs.get("integrity")
            or [
                key
                for key, _label in IPSEC_INTEGRITY_ALGORITHMS
                if key not in IPSEC_WEAK_INTEGRITY_ALGORITHMS
            ]
        ),
        group_key: list(
            configs.get(builtin["groups_key"])
            or [
                key
                for key, _label in IPSEC_DH_GROUPS
                if key not in IPSEC_WEAK_DH_GROUPS
            ]
        ),
    }
    lifetime_min = configs.get("lifetime_min") or builtin["lifetime_min"]
    lifetime_max = configs.get("lifetime_max") or builtin["lifetime_max"]
    given = configs.get("defaults") or {}
    defaults = {}
    for key, choices in allowed.items():
        if key in given:
            defaults[key] = given[key]
        elif builtin["defaults"][key] in choices:
            defaults[key] = builtin["defaults"][key]
        else:
            defaults[key] = choices[0]
    lifetime = given.get("lifetime", builtin["defaults"]["lifetime"])
    defaults["lifetime"] = min(max(lifetime, lifetime_min), lifetime_max)
    return {
        "allowed": allowed,
        "lifetime_min": lifetime_min,
        "lifetime_max": lifetime_max,
        "defaults": defaults,
    }


class IpsecPolicy:
    """The rules of an ipsec_vpn_config option, from its default_configs.

    Every key is optional; what is missing takes the built-in defaults.
    """

    def __init__(self, configs=None):
        configs = configs or {}
        self.ikev1_allowed = bool(configs.get("ikev1_allowed"))
        self.allow_private_peer = bool(configs.get("allow_private_peer"))
        self.provider_gateway_ip = configs.get("provider_gateway_ip") or None
        self.provider_local_subnets = list(configs.get("provider_local_subnets") or [])
        self.remote_subnets = CidrPolicy(
            {**(configs.get("remote_subnets") or {}), "multiple": True}
        )
        self.no_overlap_with = list(configs.get("no_overlap_with") or [])
        self.phases = {
            phase: _phase_policy(configs.get(phase), phase)
            for phase in IPSEC_PHASE_DEFAULTS
        }

    def default_provider_end(self):
        return {
            "gateway_ip": self.provider_gateway_ip,
            "local_subnets": list(self.provider_local_subnets),
        }

    def clean_phase(self, phase, given):
        """A phase of the value, filled from the defaults, or a dict of errors."""
        policy = self.phases[phase]
        value = {**policy["defaults"], **(given or {})}
        errors = {}
        for key, allowed in policy["allowed"].items():
            if value[key] not in allowed:
                errors[key] = _(
                    "%(value)s is not allowed. Choose one of: %(allowed)s."
                ) % {
                    "value": "none" if value[key] is None else value[key],
                    "allowed": ", ".join(
                        "none" if item is None else str(item) for item in allowed
                    ),
                }
        if not policy["lifetime_min"] <= value["lifetime"] <= policy["lifetime_max"]:
            errors["lifetime"] = _(
                "Enter a lifetime from %(min)s to %(max)s seconds."
            ) % {"min": policy["lifetime_min"], "max": policy["lifetime_max"]}
        return value, errors


def validate_ipsec_policy(attrs):
    """Check an ipsec_vpn_config policy as an offering saves it.

    References to other options (no_overlap_with) are checked by the offering,
    which holds both option lists.
    """
    errors = {}
    if attrs.get("provider_gateway_ip"):
        try:
            attrs["provider_gateway_ip"] = str(
                ipaddress.ip_address(attrs["provider_gateway_ip"].strip())
            )
        except ValueError:
            errors["provider_gateway_ip"] = _("Enter a valid IPv4 or IPv6 address.")
    if "provider_local_subnets" in attrs:
        try:
            attrs["provider_local_subnets"] = CidrPolicy(
                {"multiple": True}
            ).clean_networks(attrs["provider_local_subnets"])
        except serializers.ValidationError as e:
            errors["provider_local_subnets"] = e.detail
    for phase, builtin in IPSEC_PHASE_DEFAULTS.items():
        configs = attrs.get(phase)
        if not configs:
            continue
        phase_errors = {}
        low = configs.get("lifetime_min") or builtin["lifetime_min"]
        high = configs.get("lifetime_max") or builtin["lifetime_max"]
        if low > high:
            phase_errors["lifetime_max"] = _(
                "The longest lifetime must not be shorter than the shortest."
            )
        defaults = configs.get("defaults") or {}
        policy = _phase_policy(configs, phase)
        default_errors = {
            key: _("The default must be one of the allowed values.")
            for key, allowed in policy["allowed"].items()
            if key in defaults and defaults[key] not in allowed
        }
        if "lifetime" in defaults and not low <= defaults["lifetime"] <= high:
            default_errors["lifetime"] = _(
                "The default lifetime must be within the lifetime limits."
            )
        if default_errors:
            phase_errors["defaults"] = default_errors
        if phase_errors:
            errors[phase] = phase_errors
    if errors:
        raise serializers.ValidationError(errors)
    return attrs


class IpsecVpnConfigField(serializers.Field):
    """A site-to-site IPsec VPN configuration, checked against the option's policy.

    The cleaned value is stored: phase settings the customer left out are
    filled from the policy, and the provider's end (``provider``) is set by the
    server, from the value already stored or the policy's defaults. Only the
    provider, with ``trust_provider_end``, changes it.

    A pre-shared key is not part of it: an offering asks for one with a
    secret option next to it.
    """

    def __init__(self, *args, **kwargs):
        self.policy = IpsecPolicy(kwargs.pop("default_configs", None))
        self.stored_value = kwargs.pop("stored_value", None)
        self.trust_provider_end = kwargs.pop("trust_provider_end", False)
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                _("Expected an object with the VPN settings.")
            )
        serializer = IpsecVpnConfigSerializer(data=data)
        if not serializer.is_valid():
            raise serializers.ValidationError(serializer.errors)
        submitted = serializer.validated_data
        policy = self.policy
        errors = {}

        peer = None
        try:
            peer = ipaddress.ip_address(submitted["peer_gateway_ip"].strip())
        except ValueError:
            errors["peer_gateway_ip"] = _(
                "Enter the IP address of your VPN gateway, such as 198.51.100.10."
            )
        if (
            peer is not None
            and not policy.allow_private_peer
            and not is_public_address(peer)
        ):
            errors["peer_gateway_ip"] = (
                _(
                    "%s is not a public address. Enter the public IP address of "
                    "your VPN gateway."
                )
                % peer
            )

        peer_id = (submitted.get("peer_id") or "").strip()
        if peer_id and not is_ike_identity(peer_id):
            errors["peer_id"] = _(
                "Enter an IP address, a domain name or an identity such as "
                "vpn@example.com."
            )

        ike_version = submitted.get("ike_version") or IKE_VERSION_IKEV2
        if ike_version == IKE_VERSION_IKEV1 and not policy.ikev1_allowed:
            errors["ike_version"] = _("This offering accepts IKEv2 only.")

        phases = {}
        for phase in IPSEC_PHASE_DEFAULTS:
            phases[phase], phase_errors = policy.clean_phase(
                phase, submitted.get(phase)
            )
            if phase_errors:
                errors[phase] = phase_errors

        remote_subnets = []
        try:
            remote_subnets = policy.remote_subnets.clean_networks(
                submitted["remote_subnets"], allow_empty=False
            )
        except serializers.ValidationError as e:
            errors["remote_subnets"] = e.detail

        provider = self._provider_end(submitted)
        if "remote_subnets" not in errors:
            self._check_provider_overlap(remote_subnets, provider, submitted, errors)

        if errors:
            raise serializers.ValidationError(errors)
        dpd = submitted.get("dpd")
        return {
            "peer_gateway_ip": str(peer),
            "peer_id": peer_id,
            "remote_subnets": remote_subnets,
            "ike_version": ike_version,
            "phase1": phases["phase1"],
            "phase2": phases["phase2"],
            "dpd": dict(dpd) if dpd else None,
            "provider": provider,
        }

    def _check_provider_overlap(self, remote_subnets, provider, submitted, errors):
        """Refuse remote subnets overlapping the provider end's local subnets.

        Both ends of a site-to-site tunnel route the other's networks through
        it, so a network on both sides breaks routing. The provider end is the
        one the value will be stored with. When the provider changes it
        (update_options_direct), the error is reported on its subnets.
        """
        local_subnets = _policy_networks(provider.get("local_subnets"))
        provider_changed = self.trust_provider_end and "local_subnets" in (
            submitted.get("provider") or {}
        )
        for subnet in _policy_networks(remote_subnets):
            for local in local_subnets:
                if not _overlaps(subnet, local):
                    continue
                if provider_changed:
                    errors["provider"] = {
                        "local_subnets": [
                            _(
                                "%(provider_subnet)s overlaps the remote subnet "
                                "%(subnet)s."
                            )
                            % {"provider_subnet": local, "subnet": subnet}
                        ]
                    }
                else:
                    errors["remote_subnets"] = [
                        _(
                            "%(subnet)s overlaps the provider's subnet %(provider_subnet)s."
                        )
                        % {"subnet": subnet, "provider_subnet": local}
                    ]
                return

    def _provider_end(self, submitted):
        if self.trust_provider_end and "provider" in submitted:
            stored = self._stored_provider_end() or self.policy.default_provider_end()
            return {**stored, **submitted["provider"]}
        return self._stored_provider_end() or self.policy.default_provider_end()

    def _stored_provider_end(self):
        stored = self.stored_value
        if isinstance(stored, dict) and isinstance(stored.get("provider"), dict):
            return dict(stored["provider"])
        return None

    def to_representation(self, value):
        return value


def is_ipsec_option(option):
    return (
        isinstance(option, dict) and option.get("type") == IPSEC_VPN_CONFIG_FIELD_TYPE
    )


def validate_ipsec_option_references(options, order_options=None, field="options"):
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


def check_ipsec_overlaps(options, validated, stored):
    """Refuse remote subnets overlapping the cidr options their option names.

    ``options`` are the visible option definitions by name, ``validated`` the
    submitted values cleaned, and ``stored`` the values already stored for the
    order or resource, which stand in for options not submitted. A pair is
    checked only when one side of it was submitted, so a change elsewhere is
    not blocked.
    """
    stored = stored if isinstance(stored, dict) else {}
    for name, option in options.items():
        if not is_ipsec_option(option):
            continue
        vpn = validated[name] if name in validated else stored.get(name)
        if not isinstance(vpn, dict):
            continue
        remote = _policy_networks(vpn.get("remote_subnets"))
        policy = IpsecPolicy(option.get("default_configs"))
        for other in policy.no_overlap_with:
            if name not in validated and other not in validated:
                continue
            networks = cidr_value_networks(
                validated[other] if other in validated else stored.get(other)
            )
            for subnet in remote:
                for network in networks:
                    if not _overlaps(subnet, network):
                        continue
                    message = _("%(subnet)s overlaps %(network)s of %(option)s.") % {
                        "subnet": subnet,
                        "network": network,
                        "option": other,
                    }
                    if name in validated:
                        raise serializers.ValidationError(
                            {name: {"remote_subnets": [message]}}
                        )
                    raise serializers.ValidationError({other: [message]})
