from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.marketplace.plugin_options import serializer_from_options
from waldur_mastermind.marketplace.resources import queries as resources_queries
from waldur_openstack import models as openstack_models
from waldur_rancher import models as rancher_models
from waldur_rancher import serializers as rancher_serializers
from waldur_rancher.serializers import RancherCreateNodeSerializer

from .options import RancherPluginOptions, RancherSecretOptions


class ManagedClusterCreateSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Unique identifier for the cluster")
    worker_nodes_count = serializers.IntegerField()
    worker_nodes_flavor_name = serializers.CharField()
    worker_nodes_data_volume_size = serializers.IntegerField(
        help_text="Data volume size for worker nodes in MB (consistent with OpenStack)"
    )
    worker_nodes_data_volume_type_name = serializers.CharField(required=False)
    openstack_offering_uuid_list = serializers.ListSerializer(
        child=serializers.UUIDField(),
        required=False,
        help_text="List of UUID of OpenStack offerings where tenant can be created",
    )
    install_longhorn = serializers.BooleanField(
        default=False,
        help_text="Longhorn is a distributed block storage deployed on top of Kubernetes cluster",
    )
    worker_nodes_longhorn_volume_size = serializers.IntegerField(
        required=False,
        help_text="Longhorn storage volume size for worker nodes in MB (consistent with OpenStack)",
    )
    worker_nodes_longhorn_volume_type_name = serializers.CharField(required=False)


class ManagedRancherCreateNodeSerializer(RancherCreateNodeSerializer):
    class Meta:
        model = rancher_models.Node
        fields = (
            "role",
            "system_volume_size",
            "system_volume_type",
            "memory",
            "cpu",
            "subnet",
            "flavor",
            "data_volumes",
            "ssh_public_key",
            "tenant",
            "uuid",
        )

    def validate(self, attrs):
        # The value of autoexpand_tenant is hardcoded for now:
        # True for the Managed Rancher plugin
        # False for the regular Rancher plugin
        attrs["autoexpand_tenant"] = True
        attrs["cluster"] = self.context["cluster"]
        attrs = super().validate(attrs)
        return attrs


RancherPluginOptionsSerializer = serializer_from_options(
    RancherPluginOptions,
    "RancherPluginOptionsSerializer",
    module=__name__,
)


RancherSecretOptionsSerializer = serializer_from_options(
    RancherSecretOptions,
    "RancherSecretOptionsSerializer",
    module=__name__,
)


def _load_node_instance_marketplace_uuids(nodes, ctx):
    uuids = resources_queries.load_marketplace_uuids_for_model(
        openstack_models.Instance, (node.instance_id for node in nodes)
    )
    return {
        node.pk: uuids[node.instance_id] for node in nodes if node.instance_id in uuids
    }


NODE_INSTANCE_MARKETPLACE_UUID = contributions.Contribution(
    key="marketplace_rancher.node_instance_marketplace_uuid",
    load=_load_node_instance_marketplace_uuids,
    fields={
        "instance_marketplace_uuid": contributions.Projection(
            serializers.UUIDField(read_only=True)
        )
    },
)


def _load_cluster_reference_marketplace_uuids(clusters, ctx):
    return resources_queries.load_marketplace_uuids_for_model(
        rancher_models.Cluster, (cluster.pk for cluster in clusters)
    )


CLUSTER_REFERENCE_MARKETPLACE_UUID = contributions.Contribution(
    key="marketplace_rancher.cluster_reference_marketplace_uuid",
    load=_load_cluster_reference_marketplace_uuids,
    fields={
        "marketplace_uuid": contributions.Projection(
            serializers.CharField(read_only=True, allow_null=True)
        )
    },
)


def register_contributions():
    """What this app shows on Rancher serializers; called from
    MarketplaceRancherConfig.ready()."""
    contributions.register(
        rancher_serializers.RancherNodeSerializer,
        NODE_INSTANCE_MARKETPLACE_UUID,
    )
    contributions.register(
        rancher_serializers.RancherClusterReference,
        CLUSTER_REFERENCE_MARKETPLACE_UUID,
    )
