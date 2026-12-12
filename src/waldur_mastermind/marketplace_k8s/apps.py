from django.apps import AppConfig


class MarketplaceK8sConfig(AppConfig):
    """Kubernetes cluster options: their option types (option_types, which
    option_types.autodiscover() imports), the OpenStack sites a cluster is
    deployed to, its egress rules, and the sites route of the order form."""

    name = "waldur_mastermind.marketplace_k8s"
    label = "marketplace_k8s"
    verbose_name = "Marketplace Kubernetes options"
