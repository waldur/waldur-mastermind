from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.enums import (
    DEPLOYMENT_MODE_MANAGED,
    DEPLOYMENT_MODE_SELF_MANAGED,
)
from waldur_rancher import models as rancher_models
from waldur_rancher.serializers import RancherCreateNodeSerializer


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


class RancherPluginOptionsSerializer(serializers.Serializer):
    deployment_mode = serializers.ChoiceField(
        required=False,
        choices=[DEPLOYMENT_MODE_SELF_MANAGED, DEPLOYMENT_MODE_MANAGED],
        help_text="Rancher deployment mode",
    )
    flavors_regex = serializers.CharField(
        required=False, help_text="Regular expression to limit flavors list"
    )
    openstack_offering_uuid_list = serializers.ListSerializer(
        child=serializers.CharField(validators=[core_utils.validate_uuid]),
        required=False,
        help_text="List of UUID of OpenStack offerings where tenant can be created",
    )
    managed_rancher_server_flavor_name = serializers.CharField(
        required=False,
        help_text="Flavor name for managed Rancher server instances",
    )
    managed_rancher_server_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher server",
    )
    managed_rancher_server_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher server",
    )
    managed_rancher_server_data_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="Data volume size in GB for managed Rancher server",
    )
    managed_rancher_server_data_volume_type_name = serializers.CharField(
        required=False,
        help_text="Data volume type name for managed Rancher server",
    )
    managed_rancher_worker_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher worker nodes",
    )
    managed_rancher_worker_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher worker nodes",
    )
    managed_rancher_load_balancer_flavor_name = serializers.CharField(
        required=False,
        help_text="Flavor name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="Data volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_type_name = serializers.CharField(
        required=False,
        help_text="Data volume type name for managed Rancher load balancer",
    )
    managed_rancher_tenant_max_cpu = serializers.IntegerField(
        help_text=_("Max number of vCPUs for tenants"),
        required=False,
    )
    managed_rancher_tenant_max_ram = serializers.IntegerField(
        help_text=_("Max number of RAM for tenants (GB)"),
        required=False,
    )
    managed_rancher_tenant_max_disk = serializers.IntegerField(
        help_text=_("Max size of disk space for tenants (GB)"),
        required=False,
    )
