# Marketplace Kubernetes options

The Kubernetes cluster options of an offering: the order form's cluster
configuration (`k8s_cluster_config`) and the egress rules a resource changes
after provisioning (`k8s_egress_rules`). An integration app above the
marketplace: catalog and orders run its rules through the option-type runners
in `waldur_mastermind.common.option_types` and never import it.

## Owns

- Option types in `marketplace_k8s.option_types`: `K8sClusterConfig` and `K8sEgressRules` (a `PairedResourceOption`)
- Vocabulary in `marketplace_k8s.constants`: topologies, node configuration and infrastructure modes, the egress policy keys
- Value fields in `marketplace_k8s.fields`: `K8sConfigField`, `K8sEgressRulesField`, `K8sEgressRuleSerializer`, `validate_egress_destination`
- The provider's policy, `marketplace_k8s.serializers.K8sDefaultConfigurationSerializer`, merged into the `default_configs` of an option definition (`OptionType.Policy`)
- The route `/api/marketplace-public-offerings/{uuid}/k8s_sites/`, `marketplace_k8s.views.K8sSitesViewSet`

## Rules

- `marketplace_k8s.sites`: the OpenStack sites of a cluster, fixed by the provider (`validate_fixed_sites_policy`, `check_offering_sites`, `check_cluster_sites`, `get_sites`, `common_flavors`) or picked by the customer in the project's VPCs (`check_k8s_clusters`). Reads the OpenStack flavors and networks directly, as `SiteFlavor` and `VpcNetwork` values.
- `marketplace_k8s.egress`: the egress rules resource option, paired with the cluster order option (`pair_resource_options`), valued from the ordered cluster (`ordered_egress_rules`) and backfilled for resources created before it (`existing_resource_values`).

## Hooks

| Hook | Type | Rule |
|------|------|------|
| `check_definition` | `K8sClusterConfig` | fixed sites, worker bounds |
| `check_value` | `K8sClusterConfig` | `marketplace_k8s.sites.check_cluster_sites` |
| `check_offering` | `K8sClusterConfig` | `marketplace_k8s.sites.check_offering_sites` |
| `check_in_project` | `K8sClusterConfig` | `marketplace_k8s.sites.check_k8s_clusters` |
| `check_without_project` | `K8sClusterConfig` | refuses project-checked clusters requested without a project |
| `project_checked_options` | `K8sClusterConfig` | `marketplace_k8s.sites.project_checked_options` |
| `check_order_options` | `K8sEgressRules` | a resource option only (`marketplace_k8s.egress.validate_order_options`) |
| `pair`, `ordered_values`, `backfill` | `K8sEgressRules` | `marketplace_k8s.egress` |

## Depends on

- `catalog.models` and `catalog.offering_resources` (a project's VPC), `managers.OfferingQuerySet` (the public visibility of the sites route)
- `waldur_openstack.models`: flavors, tenants, networks and subnets
