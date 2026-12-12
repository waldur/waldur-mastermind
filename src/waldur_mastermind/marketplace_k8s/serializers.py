"""What a provider configures for a Kubernetes cluster option, and the sites route."""

from rest_framework import serializers

from waldur_mastermind.marketplace_k8s.constants import (
    K8S_INFRASTRUCTURE_MODES,
    K8S_NODE_CONFIGURATION_MODES,
    K8S_TOPOLOGY_DATACENTER_COUNTS,
    K8S_TOPOLOGY_MODES,
)
from waldur_mastermind.marketplace_k8s.fields import K8sEgressRuleSerializer

K8S_LOAD_BALANCER_MODES = (
    ("required", "Always included"),
    ("optional", "Customer chooses"),
    ("disabled", "Not offered"),
)


class K8sDefaultConfigurationSerializer(serializers.Serializer):
    """Serializer for Kubernetes cluster default configuration options"""

    # Controller node defaults
    default_controller_vcpus = serializers.IntegerField(
        min_value=1, max_value=64, required=False
    )
    default_controller_ram_gb = serializers.IntegerField(
        min_value=1, max_value=128, required=False
    )
    default_controller_system_disk_gb = serializers.IntegerField(
        min_value=1, max_value=500, required=False
    )
    default_controller_etcd_disk_gb = serializers.IntegerField(
        min_value=1, max_value=1000, required=False
    )

    # Load balancer defaults
    default_lb_vcpus = serializers.IntegerField(
        min_value=1, max_value=32, required=False
    )
    default_lb_ram_gb = serializers.IntegerField(
        min_value=1, max_value=256, required=False
    )
    default_lb_system_disk_gb = serializers.IntegerField(
        min_value=1, max_value=500, required=False
    )
    default_lb_logs_disk_gb = serializers.IntegerField(
        min_value=1, max_value=2000, required=False
    )
    load_balancer_mode = serializers.ChoiceField(
        choices=K8S_LOAD_BALANCER_MODES,
        required=False,
        help_text="Whether clusters get a load balancer: always (required), "
        "at the customer's choice (optional) or never (disabled). "
        "Treated as required when omitted.",
    )
    # Firewall nodes, sized and offered like load balancer nodes.
    default_firewall_vcpus = serializers.IntegerField(
        min_value=1, max_value=32, required=False
    )
    default_firewall_ram_gb = serializers.IntegerField(
        min_value=1, max_value=256, required=False
    )
    default_firewall_system_disk_gb = serializers.IntegerField(
        min_value=1, max_value=500, required=False
    )
    default_firewall_logs_disk_gb = serializers.IntegerField(
        min_value=1, max_value=2000, required=False
    )
    firewall_mode = serializers.ChoiceField(
        choices=K8S_LOAD_BALANCER_MODES,
        required=False,
        help_text="Whether clusters get firewall nodes: always (required), "
        "at the customer's choice (optional) or never (disabled). "
        "Treated as disabled when omitted.",
    )
    topology_mode = serializers.ChoiceField(
        choices=K8S_TOPOLOGY_MODES,
        required=False,
        help_text="Cluster topology: one site with three controllers "
        "(1-datacenter), three sites with one controller each (3-datacenter) "
        "or the customer's pick (customer_choice). Treated as customer_choice "
        "when omitted.",
    )

    # Worker node requirements
    minimal_worker_vcpus = serializers.IntegerField(
        min_value=1,
        max_value=32,
        required=False,
        help_text="Smallest vCPU count of a flavor for worker and combined "
        "worker + storage node groups.",
    )
    minimal_worker_ram_gb = serializers.IntegerField(
        min_value=1,
        max_value=64,
        required=False,
        help_text="Smallest RAM, in GB, of a flavor for worker and combined "
        "worker + storage node groups.",
    )
    node_configuration_mode = serializers.ChoiceField(
        choices=K8S_NODE_CONFIGURATION_MODES,
        required=False,
        help_text="How customers order the cluster's nodes: node groups per site "
        "(node_groups) or a number of workers used on every site with one "
        "flavor (workers_per_site). Treated as node_groups when omitted.",
    )
    min_workers_per_site = serializers.IntegerField(
        min_value=1,
        max_value=100,
        required=False,
        help_text="Fewest workers per site with workers_per_site. 1 when omitted.",
    )
    max_workers_per_site = serializers.IntegerField(
        min_value=1,
        max_value=100,
        required=False,
        help_text="Most workers per site with workers_per_site. No limit when omitted.",
    )
    maximal_worker_vcpus = serializers.IntegerField(
        min_value=1,
        max_value=512,
        required=False,
        help_text="Largest vCPU count of a flavor for worker and combined "
        "worker + storage node groups. No limit when omitted.",
    )
    maximal_worker_ram_gb = serializers.IntegerField(
        min_value=1,
        max_value=4096,
        required=False,
        help_text="Largest RAM, in GB, of a flavor for worker and combined "
        "worker + storage node groups. No limit when omitted.",
    )

    # Volume defaults
    default_worker_data_disk_gb = serializers.IntegerField(
        min_value=1, max_value=10000, required=False
    )
    default_storage_data_disk_gb = serializers.IntegerField(
        min_value=1, max_value=10000, required=False
    )
    default_storage_san_disk_gb = serializers.IntegerField(
        min_value=1, max_value=50000, required=False
    )

    # Configuration options
    kubernetes_version_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether customers pick the cluster's Kubernetes version from "
        "available_kubernetes_versions. Turn it off where something else "
        "decides the version, such as the release the order names; an order "
        "then names none. On when omitted.",
    )
    available_kubernetes_versions = serializers.CharField(
        required=False,
        help_text="Comma-separated list of Kubernetes versions (e.g., 1.32.0,1.33.0,1.34.0)",
        allow_blank=True,
    )

    # Egress policy
    public_access_rules_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether customers may give public access rules (inbound "
        "traffic to the cluster's services). On when omitted.",
    )
    administrative_access_rules_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether customers may give administrative access rules "
        "(inbound SSH and Kubernetes API access). On when omitted.",
    )
    egress_rules_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether customers may restrict the cluster's outbound traffic "
        "to a list of destinations (egress_rules). Off when omitted.",
    )
    egress_domain_rules_allowed = serializers.BooleanField(
        required=False,
        help_text="Whether customers' egress rules may name domains; otherwise "
        "only networks (CIDR). Off when omitted.",
    )
    egress_baseline_rules = serializers.ListField(
        child=K8sEgressRuleSerializer(),
        required=False,
        help_text="Destinations every cluster of the offering may reach, such as "
        "DNS, NTP and image registries. Shown to customers read-only; once a "
        "cluster has any egress rule, outbound traffic is allowed to these and "
        "to the customer's destinations only.",
    )

    infrastructure_mode = serializers.ChoiceField(
        choices=K8S_INFRASTRUCTURE_MODES,
        required=False,
        help_text="Who picks the OpenStack infrastructure of each site: the "
        "customer, from the tenant offerings they can order, the VPC being "
        "created with the order (customer_choice); the provider, in "
        "fixed_openstack_offerings (provider_fixed); or the customer, from the "
        "project's existing VPCs, with a network and subnet of each "
        "(customer_vpc). Treated as customer_choice when omitted.",
    )
    fixed_openstack_offerings = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        help_text="With provider_fixed: the UUIDs of the OpenStack tenant "
        "offerings a cluster is deployed to, per topology, in site order. "
        '"1-datacenter" takes one, "3-datacenter" three; every topology the '
        "option allows needs its list.",
    )

    def validate_available_kubernetes_versions(self, value):
        """Validate Kubernetes version format"""
        if not value or not value.strip():
            return value

        versions = [v.strip() for v in value.split(",") if v.strip()]
        if not versions:
            return value

        # Validate version format (x.y.z)
        import re

        version_pattern = re.compile(r"^\d+\.\d+\.\d+$")
        invalid_versions = [v for v in versions if not version_pattern.match(v)]

        if invalid_versions:
            raise serializers.ValidationError(
                {
                    "available_kubernetes_versions": f"Invalid Kubernetes version format(s): {', '.join(invalid_versions)}. Expected format: x.y.z"
                }
            )

        return value


class K8sSitesQuerySerializer(serializers.Serializer):
    option = serializers.CharField(
        help_text="Name of the offering's k8s_cluster_config order option."
    )
    topology = serializers.ChoiceField(
        choices=list(K8S_TOPOLOGY_DATACENTER_COUNTS),
        help_text="The cluster topology whose sites to list.",
    )


class K8sSiteSerializer(serializers.Serializer):
    uuid = serializers.CharField(help_text="UUID of the OpenStack tenant offering.")
    name = serializers.CharField()


class K8sSiteFlavorSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField(
        help_text="UUID of the site's OpenStack tenant offering."
    )
    flavor_uuid = serializers.CharField(help_text="UUID of the flavor on that site.")


class K8sCommonFlavorSerializer(serializers.Serializer):
    name = serializers.CharField()
    cores = serializers.IntegerField()
    ram = serializers.IntegerField(help_text="RAM in MiB.")
    disk = serializers.IntegerField(
        help_text="Root disk in MiB; the smallest among the sites."
    )
    sites = K8sSiteFlavorSerializer(
        many=True, help_text="The flavor of every site, in site order."
    )


class K8sSitesSerializer(serializers.Serializer):
    sites = K8sSiteSerializer(many=True, help_text="The sites, in order.")
    flavors = K8sCommonFlavorSerializer(
        many=True,
        help_text="Flavors every site has under one name with the same vCPUs "
        "and RAM, smallest first.",
    )
