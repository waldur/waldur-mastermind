"""The vocabulary of Kubernetes cluster options."""

K8S_TOPOLOGY_ONE_DATACENTER = "1-datacenter"
K8S_TOPOLOGY_THREE_DATACENTERS = "3-datacenter"
K8S_TOPOLOGY_CUSTOMER_CHOICE = "customer_choice"

K8S_TOPOLOGY_MODES = (
    (K8S_TOPOLOGY_ONE_DATACENTER, "Single site, 3 controllers"),
    (K8S_TOPOLOGY_THREE_DATACENTERS, "Three sites, 1 controller each"),
    (K8S_TOPOLOGY_CUSTOMER_CHOICE, "Customer chooses"),
)

K8S_TOPOLOGY_DATACENTER_COUNTS = {
    K8S_TOPOLOGY_ONE_DATACENTER: 1,
    K8S_TOPOLOGY_THREE_DATACENTERS: 3,
}


K8S_CLUSTER_CONFIG_FIELD_TYPE = "k8s_cluster_config"

# How a cluster's nodes are ordered: node groups per site, or one count of
# workers used on every site with one flavor.
K8S_NODE_CONFIGURATION_NODE_GROUPS = "node_groups"
K8S_NODE_CONFIGURATION_WORKERS_PER_SITE = "workers_per_site"
K8S_NODE_CONFIGURATION_MODES = (
    (K8S_NODE_CONFIGURATION_NODE_GROUPS, "Node groups per site"),
    (K8S_NODE_CONFIGURATION_WORKERS_PER_SITE, "Workers per site with one flavor"),
)

# Who picks the OpenStack infrastructure of each site of a cluster.
K8S_INFRASTRUCTURE_CUSTOMER_CHOICE = "customer_choice"
K8S_INFRASTRUCTURE_PROVIDER_FIXED = "provider_fixed"
K8S_INFRASTRUCTURE_CUSTOMER_VPC = "customer_vpc"
K8S_INFRASTRUCTURE_MODES = (
    (K8S_INFRASTRUCTURE_CUSTOMER_CHOICE, "The customer picks each site"),
    (K8S_INFRASTRUCTURE_PROVIDER_FIXED, "The provider fixes the sites"),
    (
        K8S_INFRASTRUCTURE_CUSTOMER_VPC,
        "The customer picks an existing VPC of the project for each site",
    ),
)
K8S_EGRESS_RULES_FIELD_TYPE = "k8s_egress_rules"

K8S_RULE_PROTOCOLS = ("TCP", "UDP", "ICMP")
K8S_EGRESS_DESTINATION_CIDR = "cidr"
K8S_EGRESS_DESTINATION_DOMAIN = "domain"
K8S_EGRESS_DESTINATION_TYPES = (
    (K8S_EGRESS_DESTINATION_CIDR, "IPv4 or IPv6 network"),
    (K8S_EGRESS_DESTINATION_DOMAIN, "Domain name"),
)
# The ingress rule lists of a cluster configuration. Their egress rows moved to
# egress_rules (marketplace migration 0330), which is where they belong now.
K8S_INGRESS_RULE_KEYS = ("public_access_rules", "administrative_access_rules")
# The offering's egress policy, in the k8s option's default_configs; a
# k8s_egress_rules resource option carries a copy of it.
K8S_EGRESS_POLICY_KEYS = (
    "egress_rules_enabled",
    "egress_domain_rules_allowed",
    "egress_baseline_rules",
)
