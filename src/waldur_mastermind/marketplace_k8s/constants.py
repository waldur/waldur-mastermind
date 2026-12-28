"""The vocabulary of Kubernetes cluster options."""

from waldur_mastermind.marketplace_k8s.enums import K8sTopologyModes

K8S_TOPOLOGY_DATACENTER_COUNTS = {
    K8sTopologyModes.ONE_DATACENTER: 1,
    K8sTopologyModes.THREE_DATACENTERS: 3,
}


K8S_CLUSTER_CONFIG_FIELD_TYPE = "k8s_cluster_config"


K8S_EGRESS_RULES_FIELD_TYPE = "k8s_egress_rules"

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
