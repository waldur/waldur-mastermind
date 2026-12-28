from django.db import models


class K8sTopologyModes(models.TextChoices):
    ONE_DATACENTER = "1-datacenter", "Single site, 3 controllers"
    THREE_DATACENTERS = "3-datacenter", "Three sites, 1 controller each"
    CUSTOMER_CHOICE = "customer_choice", "Customer chooses"


class K8sNodeConfigurationModes(models.TextChoices):
    """How a cluster's nodes are ordered: node groups per site, or one count of
    workers used on every site with one flavor."""

    NODE_GROUPS = "node_groups", "Node groups per site"
    WORKERS_PER_SITE = "workers_per_site", "Workers per site with one flavor"


class K8sInfrastructureModes(models.TextChoices):
    """Who picks the OpenStack infrastructure of each site of a cluster."""

    CUSTOMER_CHOICE = "customer_choice", "The customer picks each site"
    PROVIDER_FIXED = "provider_fixed", "The provider fixes the sites"
    CUSTOMER_VPC = (
        "customer_vpc",
        "The customer picks an existing VPC of the project for each site",
    )


class K8sRuleProtocols(models.TextChoices):
    TCP = "TCP"
    UDP = "UDP"
    ICMP = "ICMP"


class K8sEgressDestinationTypes(models.TextChoices):
    CIDR = "cidr", "IPv4 or IPv6 network"
    DOMAIN = "domain", "Domain name"


class K8sLoadBalancerModes(models.TextChoices):
    REQUIRED = "required", "Always included"
    OPTIONAL = "optional", "Customer chooses"
    DISABLED = "disabled", "Not offered"
