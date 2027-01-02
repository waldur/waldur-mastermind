from django.db import models

# Neutron's device_owner values for a port that is a router's interface on a
# subnet. Kept here so that both the backend and the serializers can name them
# without one importing the other.
VALID_ROUTER_INTERFACE_OWNERS = (
    "network:router_interface",
    "network:router_interface_distributed",
    "network:ha_router_replicated_interface",
)


class Ipv6Modes(models.TextChoices):
    """Neutron's IPv6 address modes, for a subnet's ``ipv6_ra_mode`` and
    ``ipv6_address_mode``.

    Kept out of models.py so the OpenAPI settings can name the choice set
    without importing models.
    """

    SLAAC = "slaac", "SLAAC"
    DHCPV6_STATEFUL = "dhcpv6-stateful", "DHCPv6 stateful"
    DHCPV6_STATELESS = "dhcpv6-stateless", "DHCPv6 stateless"


# The instance builds its address from the prefix itself, which Neutron only
# allows on a /64.
PREFIX_BASED_IPV6_MODES = frozenset({Ipv6Modes.SLAAC, Ipv6Modes.DHCPV6_STATELESS})


class RbacPolicyDirections(models.TextChoices):
    """A network RBAC policy as the requesting user sees it: shared by them or
    with them."""

    OUTBOUND = "outbound", "Outbound"
    INBOUND = "inbound", "Inbound"


class DnsZoneTypes(models.TextChoices):
    """A Designate zone's type: Designate serves a PRIMARY zone itself and
    transfers a SECONDARY one from its masters."""

    PRIMARY = "PRIMARY", "Primary"
    SECONDARY = "SECONDARY", "Secondary"


class DnsRecordTypes(models.TextChoices):
    """The record types Designate accepts in a recordset."""

    A = "A", "A"
    AAAA = "AAAA", "AAAA"
    CAA = "CAA", "CAA"
    CERT = "CERT", "CERT"
    CNAME = "CNAME", "CNAME"
    HTTPS = "HTTPS", "HTTPS"
    MX = "MX", "MX"
    NAPTR = "NAPTR", "NAPTR"
    NS = "NS", "NS"
    PTR = "PTR", "PTR"
    SOA = "SOA", "SOA"
    SPF = "SPF", "SPF"
    SRV = "SRV", "SRV"
    SSHFP = "SSHFP", "SSHFP"
    SVCB = "SVCB", "SVCB"
    TLSA = "TLSA", "TLSA"
    TXT = "TXT", "TXT"


class LoadBalancerProtocols(models.TextChoices):
    """The listener and pool protocols of Octavia with the OVN provider."""

    TCP = "TCP", "TCP"
    UDP = "UDP", "UDP"


class LoadBalancerAlgorithms(models.TextChoices):
    ROUND_ROBIN = "ROUND_ROBIN", "Round Robin"
    LEAST_CONNECTIONS = "LEAST_CONNECTIONS", "Least Connections"
    SOURCE_IP = "SOURCE_IP", "Source IP"
    SOURCE_IP_PORT = "SOURCE_IP_PORT", "Source IP port"


class HealthMonitorTypes(models.TextChoices):
    """The health monitors of Octavia with the OVN provider."""

    TCP = "TCP", "TCP"
    UDP = "UDP", "UDP"


class FederatedUserFields(models.TextChoices):
    """Waldur user fields that can identify a user in the federated Keystone
    domain. preferred_username is not a User field: it is the identity
    provider's claim, persisted to User.details when listed in the provider's
    extra_fields."""

    USERNAME = "username"
    EMAIL = "email"
    CIVIL_NUMBER = "civil_number"
    PREFERRED_USERNAME = "preferred_username"


class FederatedUserMatches(models.TextChoices):
    """What of a Keystone user is compared with the federated identifier."""

    ID = "id"
    NAME = "name"
    FEDERATION = "federation"


class ServerGroupPolicies(models.TextChoices):
    AFFINITY = "affinity", "Affinity"
    ANTI_AFFINITY = "anti-affinity", "Anti-affinity"
    SOFT_AFFINITY = "soft-affinity", "Soft affinity"
    SOFT_ANTI_AFFINITY = "soft-anti-affinity", "Soft anti-affinity"


class SecurityGroupRuleDirections(models.TextChoices):
    INGRESS = "ingress", "ingress"
    EGRESS = "egress", "egress"


class EtherTypes(models.TextChoices):
    IPV4 = "IPv4", "IPv4"
    IPV6 = "IPv6", "IPv6"
