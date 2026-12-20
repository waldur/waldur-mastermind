from django.apps import AppConfig
from django.db.models import signals

from waldur_mastermind.marketplace.enums import RANCHER_OFFERING
from waldur_mastermind.marketplace_rancher.const import RANCHER_BILLING_COMPONENTS


class MarketplaceRancherConfig(AppConfig):
    name = "waldur_mastermind.marketplace_rancher"
    verbose_name = "Marketplace Rancher"

    def ready(self):
        from waldur_core.core import events as domain_events
        from waldur_core.structure import events as structure_events
        from waldur_mastermind.marketplace.plugins import PluginSpec, manager
        from waldur_mastermind.marketplace.resources import (
            handlers as resources_handlers,
        )
        from waldur_mastermind.marketplace.resources import models as resources_models
        from waldur_openstack import models as openstack_models
        from waldur_rancher import executors as rancher_executors
        from waldur_rancher import models as rancher_models
        from waldur_rancher.apps import RancherConfig

        from . import handlers, importers, processors, serializers

        manager.register(
            PluginSpec(
                offering_type=RANCHER_OFFERING,
                create_resource_processor=processors.RancherCreateProcessor,
                delete_resource_processor=processors.RancherDeleteProcessor,
                service_type=RancherConfig.service_name,
                components=RANCHER_BILLING_COMPONENTS,
                get_importable_resources_backend_method="get_importable_clusters",
                resource_importer=importers.import_cluster,
                pull_resource_executor=rancher_executors.ClusterPullExecutor,
                plugin_options_serializer=serializers.RancherPluginOptionsSerializer,
                secret_options_serializer=serializers.RancherSecretOptionsSerializer,
            )
        )

        resources_handlers.connect_resource_metadata_handlers(rancher_models.Cluster)
        resources_handlers.connect_resource_handlers(rancher_models.Cluster)

        domain_events.subscribe_in_transaction(
            structure_events.ResourceImported,
            handlers.create_marketplace_resource_for_imported_cluster,
            dispatch_uid="waldur_mastermind.marketplace_rancher."
            "create_resource_for_imported_cluster",
        )

        signals.post_save.connect(
            handlers.create_offering_user_for_rancher_user,
            sender=rancher_models.RancherUser,
            dispatch_uid="waldur_mastermind.marketplace_rancher.create_offering_user_for_rancher_user",
        )

        signals.pre_delete.connect(
            handlers.drop_offering_user_for_rancher_user,
            sender=rancher_models.RancherUser,
            dispatch_uid="waldur_mastermind.marketplace_rancher.drop_offering_user_for_rancher_user",
        )

        signals.post_save.connect(
            handlers.update_argocd_secret_when_resource_options_changed,
            sender=resources_models.Resource,
            dispatch_uid="waldur_mastermind.marketplace_rancher.update_argocd_secret_when_resource_options_changed",
        )

        signals.post_save.connect(
            handlers.create_public_cluster_ip_for_floating_ip,
            sender=openstack_models.FloatingIP,
            dispatch_uid="waldur_mastermind.marketplace_rancher.create_public_cluster_ip_for_floating_ip",
        )

        # Objects of a cluster are concealed with it.
        from waldur_mastermind.marketplace.resources.filters import (
            register_concealment_parent,
        )

        for model, path in (
            (rancher_models.Node, "cluster"),
            (rancher_models.Workload, "cluster"),
            (rancher_models.HPA, "cluster"),
            (rancher_models.Application, "cluster"),
            (rancher_models.Ingress, "cluster"),
            (rancher_models.Service, "namespace__project__cluster"),
            (rancher_models.ClusterSecurityGroup, "cluster"),
            (rancher_models.Project, "cluster"),
            (rancher_models.Namespace, "project__cluster"),
            (rancher_models.Template, "cluster"),
        ):
            register_concealment_parent(model, path, rancher_models.Cluster)
