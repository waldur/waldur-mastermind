"""The fields that check a Kubernetes cluster option's value."""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import (
    DOMAIN_PATTERN,
    MAX_DOMAIN_LENGTH,
    parse_network,
)

from .constants import (
    K8S_EGRESS_DESTINATION_CIDR,
    K8S_EGRESS_DESTINATION_DOMAIN,
    K8S_EGRESS_DESTINATION_TYPES,
    K8S_INGRESS_RULE_KEYS,
    K8S_NODE_CONFIGURATION_NODE_GROUPS,
    K8S_NODE_CONFIGURATION_WORKERS_PER_SITE,
    K8S_RULE_PROTOCOLS,
    K8S_TOPOLOGY_CUSTOMER_CHOICE,
    K8S_TOPOLOGY_DATACENTER_COUNTS,
)


def validate_egress_destination(destination_type, destination):
    """Raise a ValidationError unless ``destination`` is a valid value of its type."""
    if destination_type == K8S_EGRESS_DESTINATION_CIDR:
        try:
            # Host bits are tolerated: a rule may name a single host's network.
            parse_network(destination, strict=False)
        except ValueError:
            raise serializers.ValidationError(
                {
                    "destination": _(
                        "Enter an IPv4 or IPv6 network, such as 10.0.0.0/8 or 2001:db8::/32."
                    )
                }
            )
    elif len(destination) > MAX_DOMAIN_LENGTH or not DOMAIN_PATTERN.match(destination):
        raise serializers.ValidationError(
            {
                "destination": _(
                    "Enter a domain name, such as registry.example.com, or a "
                    "wildcard covering its subdomains, such as *.example.com."
                )
            }
        )


class K8sEgressRuleSerializer(serializers.Serializer):
    """One outbound destination a Kubernetes cluster may reach.

    Protocol and ports are optional: a rule without them allows any traffic
    to the destination.
    """

    uuid = serializers.CharField(
        max_length=64,
        required=False,
        help_text=_("A client-side row id, kept as given. Ignored by the server."),
    )
    name = serializers.CharField(max_length=255)
    destination_type = serializers.ChoiceField(choices=K8S_EGRESS_DESTINATION_TYPES)
    destination = serializers.CharField(
        max_length=MAX_DOMAIN_LENGTH,
        help_text=_(
            "An IPv4 or IPv6 network for a cidr rule; a domain name, optionally "
            "led by a *. wildcard, for a domain rule."
        ),
    )
    protocol = serializers.ChoiceField(
        choices=K8S_RULE_PROTOCOLS,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text=_("Empty for any protocol."),
    )
    port_range_min = serializers.IntegerField(
        min_value=1,
        max_value=65535,
        required=False,
        allow_null=True,
        help_text=_("Empty for any port."),
    )
    port_range_max = serializers.IntegerField(
        min_value=1,
        max_value=65535,
        required=False,
        allow_null=True,
        help_text=_("Empty for a single port, port_range_min."),
    )
    description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )

    def validate(self, attrs):
        validate_egress_destination(attrs["destination_type"], attrs["destination"])
        port_min = attrs.get("port_range_min")
        port_max = attrs.get("port_range_max")
        if port_max is not None and port_min is None:
            raise serializers.ValidationError(
                {"port_range_min": _("Set the first port of the range too.")}
            )
        if port_min is not None and port_max is not None and port_min > port_max:
            raise serializers.ValidationError(
                {
                    "port_range_max": _(
                        "The last port must not be lower than the first one."
                    )
                }
            )
        if attrs.get("protocol") == "ICMP" and port_min is not None:
            raise serializers.ValidationError(
                {"port_range_min": _("ICMP has no ports.")}
            )
        if port_min is not None and port_max is None:
            attrs["port_range_max"] = port_min
        return attrs


class K8sEgressRulesField(serializers.ListField):
    """The outbound destinations a Kubernetes cluster may reach.

    An empty list leaves outbound traffic unrestricted. Any rule makes
    outbound traffic deny by default, with these destinations and the
    offering's baseline rules allowed. The offering's policy,
    the k8s option's default_configs, decides whether rules may be given at
    all and whether they may name domains.
    """

    child = K8sEgressRuleSerializer()

    def __init__(self, *args, **kwargs):
        default_configs = kwargs.pop("default_configs", None) or {}
        self.egress_rules_enabled = bool(default_configs.get("egress_rules_enabled"))
        self.egress_domain_rules_allowed = bool(
            default_configs.get("egress_domain_rules_allowed")
        )
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        rules = super().to_internal_value(data)
        if rules and not self.egress_rules_enabled:
            raise serializers.ValidationError(
                _("This offering does not accept egress rules.")
            )
        if not self.egress_domain_rules_allowed and any(
            rule["destination_type"] == K8S_EGRESS_DESTINATION_DOMAIN for rule in rules
        ):
            raise serializers.ValidationError(
                _("This offering accepts network (CIDR) egress destinations only.")
            )
        # Stored as cleaned: trimmed, ports as numbers, unknown keys dropped.
        return [dict(rule) for rule in rules]


# The default_configs switch that lets a provider turn off a kind of ingress
# rules, and what an order carrying such rules is told. A missing switch
# leaves the kind on, as before the switches existed.
K8S_INGRESS_RULE_SWITCHES = {
    "public_access_rules": (
        "public_access_rules_enabled",
        _("This offering does not accept public access rules."),
    ),
    "administrative_access_rules": (
        "administrative_access_rules_enabled",
        _("This offering does not accept administrative access rules."),
    ),
}


def validate_k8s_ingress_rules(value, default_configs=None):
    """Check a cluster configuration's ingress rule lists.

    Only the shape: these lists were stored unchecked before, and orders
    placed then must keep validating. Outbound rules go to egress_rules. A
    kind the offering turned off may hold no rules; an empty list passes.
    """
    default_configs = default_configs or {}
    for key in K8S_INGRESS_RULE_KEYS:
        rules = value.get(key)
        if rules is None:
            continue
        if not isinstance(rules, list) or not all(
            isinstance(rule, dict) for rule in rules
        ):
            raise serializers.ValidationError(
                {key: _("Expected a list of rule objects.")}
            )
        if any(rule.get("direction") == "egress" for rule in rules):
            raise serializers.ValidationError(
                {key: _("Outbound rules belong in egress_rules.")}
            )
        switch, refusal = K8S_INGRESS_RULE_SWITCHES[key]
        if rules and default_configs.get(switch) is False:
            raise serializers.ValidationError({key: refusal})


class K8sConfigField(serializers.DictField):
    """
    Kubernetes cluster configuration chosen in the order form.

    The offering's topology_mode decides which topology the value may carry;
    when the option does not set it, the customer chooses. Values that lack
    the topology or datacenters keys are left alone, so orders placed before
    these checks existed still validate.

    The egress_rules list is checked against the offering's egress policy
    (see K8sEgressRulesField).
    """

    def __init__(self, *args, **kwargs):
        self.default_configs = kwargs.pop("default_configs", None) or {}
        self.topology_mode = (
            self.default_configs.get("topology_mode") or K8S_TOPOLOGY_CUSTOMER_CHOICE
        )
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        self._validate_kubernetes_version(value)
        validate_k8s_ingress_rules(value, self.default_configs)
        egress_rules = value.get("egress_rules")
        if egress_rules is not None:
            try:
                value["egress_rules"] = K8sEgressRulesField(
                    default_configs=self.default_configs
                ).run_validation(egress_rules)
            except serializers.ValidationError as e:
                raise serializers.ValidationError({"egress_rules": e.detail})
        self._validate_topology(value)
        self._validate_node_roles(value)
        self._validate_node_configuration(value)
        return value

    def _validate_kubernetes_version(self, value):
        """An offering that leaves the version to something else, such as the
        release its order names, takes none from the customer. A version sent
        anyway is dropped rather than refused: an order placed before the
        provider turned the choice off still carries one, and editing or
        approving that order resubmits it."""
        if self.default_configs.get("kubernetes_version_enabled") is not False:
            return
        value.pop("kubernetes_version", None)

    # Node roles a cluster may include, by the key of the order value, the
    # offering's mode for it, and the mode when the offering sets none: a
    # load balancer was always included, a firewall never offered.
    NODE_ROLES = (
        ("load_balancer", "load_balancer_mode", "required", _("load balancer")),
        ("firewall", "firewall_mode", "disabled", _("firewall")),
    )

    def _validate_node_roles(self, value):
        """A node role is a boolean; one the offering does not offer may not
        be asked for, and one it always includes is on."""
        for key, mode_key, missing_mode, name in self.NODE_ROLES:
            mode = self.default_configs.get(mode_key) or missing_mode
            if key in value:
                try:
                    value[key] = serializers.BooleanField().to_internal_value(
                        value[key]
                    )
                except serializers.ValidationError as e:
                    raise serializers.ValidationError({key: e.detail})
            if value.get(key) is True and mode == "disabled":
                raise serializers.ValidationError(
                    {key: _("This offering does not offer %s nodes.") % name}
                )
            # A cluster value, as the order form sends it, gets a role the
            # offering always includes.
            if mode == "required" and "datacenters" in value:
                value[key] = True

    def _validate_node_configuration(self, value):
        """A cluster ordered as workers per site: one worker group on each
        site, the same count within the offering's bounds, one flavor name,
        no Longhorn. Values without datacenters are left alone."""
        mode = (
            self.default_configs.get("node_configuration_mode")
            or K8S_NODE_CONFIGURATION_NODE_GROUPS
        )
        marker = value.get("node_configuration")
        if mode != K8S_NODE_CONFIGURATION_WORKERS_PER_SITE:
            if marker == K8S_NODE_CONFIGURATION_WORKERS_PER_SITE:
                raise serializers.ValidationError(
                    {"node_configuration": _("This offering takes node groups.")}
                )
            return
        # Every value is checked: without datacenters a value would name no
        # sites to check the workers against.
        if marker != K8S_NODE_CONFIGURATION_WORKERS_PER_SITE:
            raise serializers.ValidationError(
                {
                    "node_configuration": _(
                        "This offering takes a number of workers per site."
                    )
                }
            )
        try:
            install_longhorn = serializers.BooleanField().to_internal_value(
                value.get("install_longhorn", False)
            )
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"install_longhorn": e.detail})
        if install_longhorn:
            raise serializers.ValidationError(
                {
                    "install_longhorn": _(
                        "Longhorn is not offered with workers per site."
                    )
                }
            )
        datacenters = value.get("datacenters")
        if not isinstance(datacenters, list) or not datacenters:
            raise serializers.ValidationError(
                {"datacenters": _("A cluster must list its datacenters.")}
            )
        counts = set()
        flavors = set()
        for datacenter in datacenters:
            groups = (
                datacenter.get("node_groups") if isinstance(datacenter, dict) else None
            )
            group = groups[0] if isinstance(groups, list) and len(groups) == 1 else None
            if not isinstance(group, dict) or group.get("type") != "worker":
                raise serializers.ValidationError(
                    {
                        "datacenters": _(
                            "Each site has one group of worker nodes when the "
                            "cluster is ordered as workers per site."
                        )
                    }
                )
            count = group.get("node_count")
            if not isinstance(count, int) or isinstance(count, bool):
                raise serializers.ValidationError(
                    {"datacenters": _("The number of workers must be a whole number.")}
                )
            flavor = group.get("openstack_flavor")
            if not isinstance(flavor, dict) or not isinstance(flavor.get("name"), str):
                raise serializers.ValidationError(
                    {"datacenters": _("The workers need a flavor.")}
                )
            counts.add(count)
            flavors.add(flavor["name"])
        if len(counts) > 1:
            raise serializers.ValidationError(
                {"datacenters": _("Every site must have the same number of workers.")}
            )
        if len(flavors) > 1:
            raise serializers.ValidationError(
                {"datacenters": _("The workers must use one flavor on every site.")}
            )
        [count] = counts
        minimum = self.default_configs.get("min_workers_per_site") or 1
        maximum = self.default_configs.get("max_workers_per_site")
        if count < minimum or (maximum and count > maximum):
            raise serializers.ValidationError(
                {
                    "datacenters": _(
                        "The number of workers per site must be between "
                        "%(minimum)s and %(maximum)s."
                    )
                    % {"minimum": minimum, "maximum": maximum or "any"}
                }
            )

    def _validate_topology(self, value):
        topology = value.get("topology")

        if topology is not None:
            if (
                not isinstance(topology, str)
                or topology not in K8S_TOPOLOGY_DATACENTER_COUNTS
            ):
                raise serializers.ValidationError(
                    "Cluster topology must be one of: "
                    + ", ".join(K8S_TOPOLOGY_DATACENTER_COUNTS)
                    + "."
                )
            if self.topology_mode not in (K8S_TOPOLOGY_CUSTOMER_CHOICE, topology):
                raise serializers.ValidationError(
                    f'This offering does not allow the "{topology}" cluster topology.'
                )
        elif self.topology_mode != K8S_TOPOLOGY_CUSTOMER_CHOICE:
            topology = self.topology_mode

        datacenters = value.get("datacenters")
        if not isinstance(datacenters, list):
            return

        if topology is None:
            # The customer's pick was not recorded: any supported site count.
            if len(datacenters) not in K8S_TOPOLOGY_DATACENTER_COUNTS.values():
                raise serializers.ValidationError(
                    "A cluster needs 1 or 3 datacenters, "
                    f"but {len(datacenters)} were given."
                )
            return

        expected = K8S_TOPOLOGY_DATACENTER_COUNTS[topology]
        if len(datacenters) != expected:
            raise serializers.ValidationError(
                f'The "{topology}" cluster topology requires {expected} '
                f"datacenter(s), but {len(datacenters)} were given."
            )
