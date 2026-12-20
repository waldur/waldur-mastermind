import logging
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from model_utils.tracker import FieldInstanceTracker

from waldur_core.structure import events as structure_events
from waldur_kubernetes.backend import KubernetesBackend
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.utils import get_resource_state
from waldur_mastermind.marketplace_rancher.const import (
    OS_LB_PREFIX,
)
from waldur_mastermind.marketplace_rancher.options import (
    RancherPluginOptions,
    RancherSecretOptions,
)
from waldur_openstack import models as openstack_models
from waldur_rancher.exceptions import RancherException
from waldur_rancher.models import Cluster, ClusterPublicIP, RancherUser

logger = logging.getLogger(__name__)


def create_marketplace_resource_for_imported_cluster(
    event: structure_events.ResourceImported,
):
    """Create marketplace resource when Rancher cluster is imported from external system."""
    instance, offering, plan = event.resource, event.offering, event.plan
    if not isinstance(instance, Cluster):
        return
    if not offering:
        # When cluster is imported directly (ie without marketplace),
        # marketplace resources are not created.
        return

    resources_services.create_resource(
        project=instance.project,
        state=get_resource_state(instance.state),
        created=instance.created,
        plan=cast("catalog_models.Plan | None", plan),
        offering=cast(catalog_models.Offering, offering),
        name=instance.name,
        scope=instance,
    )


def create_offering_user_for_rancher_user(
    sender, instance: RancherUser, created=False, **kwargs
):
    if not created:
        return

    try:
        offering = catalog_models.Offering.objects.get(scope=instance.settings)
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Skipping Rancher user synchronization because offering is not found. "
            "Rancher settings ID: %s",
            instance.settings.id,
        )
        return

    # Through the shared creator so a provider-scoped offering gets a backed
    # account; the username below is only used outside provider scope.
    accounts_utils.create_offering_user(
        instance.user, offering, username=instance.user.username
    )


def drop_offering_user_for_rancher_user(sender, instance: RancherUser, **kwargs):
    try:
        offering = catalog_models.Offering.objects.get(scope=instance.settings)
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Skipping Rancher user synchronization because offering is not found. "
            "Rancher settings ID: %s",
            instance.settings.id,
        )
        return

    accounts_models.OfferingUser.objects.filter(
        offering=offering, user=instance.user
    ).delete()


def update_argocd_secret_when_resource_options_changed(
    sender, instance: resources_models.Resource, **kwargs
):
    # Lazy import: keep the kubernetes SDK out of Django startup.
    # See CLAUDE.md, "Lazy imports for heavy optional backends".
    import kubernetes as k8s

    resource = instance
    tracker = cast(FieldInstanceTracker, resource.tracker)
    if not tracker.has_changed("options"):
        return

    if resource.state != ResourceStates.OK:
        return

    if not RancherPluginOptions.of(resource.offering).is_managed:
        return

    options = cast(dict, resource.options)
    secret_options = RancherSecretOptions.of(resource.offering)

    kubeconfig_str = secret_options.argocd_k8s_kubeconfig
    namespace = secret_options.argocd_k8s_namespace
    if not kubeconfig_str or not namespace:
        raise RancherException(
            'Failed to update the ArgoCD secret because "argocd_k8s_kubeconfig" or '
            '"argocd_k8s_namespace" is not set in the offering.'
        )

    cluster = cast(Cluster, resource.scope)
    secret_name = f"cluster-{cluster.uuid}"

    k8s_backend = KubernetesBackend(kubeconfig_str=kubeconfig_str)
    try:
        k8s_backend.update_k8s_secret(secret_name, namespace, data=None, labels=options)
    except k8s.client.ApiException:
        logger.error("Failed to update the ArgoCD secret %s", secret_name)
        raise


def create_public_cluster_ip_for_floating_ip(
    sender, instance: openstack_models.FloatingIP, created=False, **kwargs
):
    floating_ip = instance
    tracker = cast(FieldInstanceTracker, floating_ip.tracker)

    if not (
        tracker.has_changed("runtime_state") and floating_ip.runtime_state == "ACTIVE"
    ):
        return

    floating_ip_instance = floating_ip.port.instance if floating_ip.port else None

    if not floating_ip_instance:
        logger.warning(
            "Skipping creation of public cluster IP for floating IP %s because "
            "floating IP instance is not found.",
            floating_ip,
        )
        return

    # Naming convention for Managed Rancher load balancer IPs
    # See ManagedRancherCreateProcessor.create_load_balancers method for details
    if not floating_ip_instance.name.startswith(OS_LB_PREFIX):
        return

    resource_slug = floating_ip_instance.name.replace(OS_LB_PREFIX, "", 1)

    # Load balancers live in the cluster's dedicated VM project (managed
    # clusters) or in its tenant (imported ones); a VM anywhere else that merely
    # carries the name gives no cluster an IP.
    own_clusters = Cluster.objects.filter(
        Q(vm_project=floating_ip_instance.project)
        | Q(tenant=floating_ip_instance.tenant)
    )
    resource = resources_models.Resource.objects.filter(
        slug=resource_slug,
        content_type=ContentType.objects.get_for_model(Cluster),
        object_id__in=own_clusters.values("id"),
    ).first()

    if not resource:
        logger.warning(
            "Skipping creation of public cluster IP for floating IP %s because "
            "resource with slug %s is not found.",
            floating_ip,
            resource_slug,
        )
        return

    cluster = cast(Cluster, resource.scope)

    if not cluster:
        logger.warning(
            "Skipping creation of public cluster IP for floating IP %s because "
            "cluster is not found.",
            floating_ip,
        )
        return

    ClusterPublicIP.objects.get_or_create(
        cluster=cluster,
        floating_ip=floating_ip,
    )
