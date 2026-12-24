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
