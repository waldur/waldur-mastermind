from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import signals as core_signals
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    INSTANCE_METRIC_KEYS,
    VOLUME_METRIC_KEYS,
)
from waldur_mastermind.marketplace.offering_merge import (
    serializers as offering_merge_serializers,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace_openstack import metrics
from waldur_mastermind.marketplace_openstack.utils import _apply_quotas
from waldur_openstack import models as openstack_models
from waldur_openstack import serializers as openstack_serializers

from .utils import get_external_ip


class MarketplaceTenantCreateSerializer(
    openstack_serializers.OpenStackTenantSerializer
):
    # 0 is a valid quota for a tenant ordered with zero limits.
    quotas = serializers.DictField(
        child=serializers.IntegerField(min_value=0), required=False, default=dict
    )
    skip_connection_extnet = serializers.BooleanField(default=False)
    skip_creation_of_default_router = serializers.BooleanField(default=False)
    skip_creation_of_default_subnet = serializers.BooleanField(default=False)
    mtu = serializers.IntegerField(min_value=68, max_value=9000, required=False)

    class Meta(openstack_serializers.OpenStackTenantSerializer.Meta):
        fields = openstack_serializers.OpenStackTenantSerializer.Meta.fields + (
            "skip_connection_extnet",
            "skip_creation_of_default_router",
            "skip_creation_of_default_subnet",
            "quotas",
            "mtu",
        )

    @transaction.atomic
    def create(self, validated_data):
        quotas = validated_data.pop("quotas")
        tenant = super().create(validated_data)
        if quotas:
            _apply_quotas(tenant, quotas)
        return tenant

    def _validate_service_settings(self, service_settings, project):
        pass


def get_marketplace_resource_uuid(serializer, volume) -> str | None:
    try:
        resource = resources_models.Resource.objects.filter(scope=volume).get()
        return resource.uuid.hex
    except resources_models.Resource.DoesNotExist:
        return


def add_marketplace_resource_uuid(sender, fields, **kwargs):
    """Add a marketplace resource UUID field to the serializer."""
    fields["marketplace_resource_uuid"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_resource_uuid", get_marketplace_resource_uuid)


core_signals.pre_serializer_fields.connect(
    sender=openstack_serializers.OpenStackNestedVolumeSerializer,
    receiver=add_marketplace_resource_uuid,
)


def get_router_external_ips(serializer, router) -> list[str] | None:
    try:
        if not (router.fixed_ips or router.tenant):
            return

        resource = resources_models.Resource.objects.filter(scope=router.tenant).get()
        external_ips = []

        for router_fixed_ip in router.fixed_ips:
            external_ip = get_external_ip(resource.offering, router_fixed_ip)
            external_ip and external_ips.append(external_ip)

        return external_ips
    except resources_models.Resource.DoesNotExist:
        return


def add_router_external_ips(sender, fields, **kwargs):
    """Add router external IPs to the serializer."""
    fields["offering_external_ips"] = serializers.SerializerMethodField()
    setattr(sender, "get_offering_external_ips", get_router_external_ips)


core_signals.pre_serializer_fields.connect(
    sender=openstack_serializers.OpenStackRouterSerializer,
    receiver=add_router_external_ips,
)


@extend_schema_field(serializers.BooleanField())
def get_config_drive_default(serializer, offering: catalog_models.Offering) -> bool:
    try:
        service = offering.scope
    except AttributeError:
        return False
    if isinstance(service, structure_models.BaseResource):
        service = service.service_settings
    if not isinstance(service, structure_models.ServiceSettings):
        return False
    return bool(service.options.get("config_drive", False))


def add_openstack_config_drive_default(sender, fields, **kwargs):
    """Expose the OpenStack-wide config_drive default on public offering details.

    Kept here (not in marketplace core) so that OpenStack-specific concerns
    do not leak into the generic marketplace offering serializer.
    """
    fields["config_drive_default"] = serializers.SerializerMethodField()
    setattr(sender, "get_config_drive_default", get_config_drive_default)


core_signals.pre_serializer_fields.connect(
    sender=catalog_serializers.PublicOfferingDetailsSerializer,
    receiver=add_openstack_config_drive_default,
)


class TenantSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = openstack_models.Tenant
        fields = (
            "url",
            "uuid",
            "name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "openstack-marketplace-tenant-detail",
            },
        }


class ImageCreateSerializer(serializers.Serializer):
    DISK_FORMATS = [
        "qcow2",
        "raw",
        "vhd",
        "vmdk",
        "vdi",
        "iso",
        "aki",
        "ami",
        "ari",
    ]

    CONTAINER_FORMATS = [
        "bare",
        "ovf",
        "aki",
        "ami",
        "ari",
    ]

    name = serializers.CharField()
    min_ram = serializers.IntegerField(required=False, default=0)
    min_disk = serializers.IntegerField(required=False, default=0)
    disk_format = serializers.ChoiceField(
        choices=[(format, format) for format in DISK_FORMATS], default="qcow2"
    )
    container_format = serializers.ChoiceField(
        choices=[(format, format) for format in CONTAINER_FORMATS], default="bare"
    )
    visibility = serializers.ChoiceField(
        choices=[(format, format) for format in ["private", "public"]],
        default="private",
    )

    def validate_visibility(self, value):
        public_images_is_available = self.context.get("public_images_is_available")
        if value == "public" and not public_images_is_available:
            raise serializers.ValidationError(
                _("You do not have permissions to create public images.")
            )
        return value


class ImageCreateResponseSerializer(serializers.Serializer):
    image_id = serializers.UUIDField()
    name = serializers.CharField()
    status = serializers.CharField()
    upload_url = serializers.CharField()


class ImageUploadResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    message = serializers.CharField()


class DuplicateOfferingCandidateSerializer(serializers.Serializer):
    """One offering in a duplicate per-tenant group (read-only diagnostics)."""

    id = serializers.IntegerField()
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    state = serializers.CharField()
    active_resources = serializers.IntegerField()
    total_resources = serializers.IntegerField()
    is_recommended_keeper = serializers.BooleanField()


class DuplicateOfferingGroupSerializer(serializers.Serializer):
    """A tenant + offering type that has more than one per-tenant offering.

    Shape produced by ``utils.build_duplicate_offering_report``; surfaces the
    duplicate offerings, the recommended keeper and the count of orphaned
    resources so a staff user can see the problem without reading logs, and
    what the offering merge form needs to resolve the group: the keeper as the
    merge target, the duplicates as its sources, the suggested mapping, and the
    blockers and warnings of that merge.
    """

    tenant_id = serializers.IntegerField()
    tenant_uuid = serializers.UUIDField(allow_null=True)
    tenant_name = serializers.CharField(allow_null=True)
    customer_name = serializers.CharField(allow_null=True)
    customer_uuid = serializers.UUIDField(allow_null=True)
    offering_type = serializers.CharField()
    recommended_keeper_id = serializers.IntegerField()
    keeper_uuid = serializers.UUIDField(
        help_text="The recommended keeper: the target of the merge that "
        "resolves the group."
    )
    duplicate_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="Every other offering of the group: the sources of that merge.",
    )
    suggested_mapping = (
        offering_merge_serializers.OfferingMergeSuggestedMappingSerializer(
            help_text="Plan and component mappings suggested by name and type."
        )
    )
    blockers = offering_merge_serializers.OfferingMergeIssueSerializer(
        many=True,
        help_text="What would refuse that merge with the suggested mapping.",
    )
    warnings = offering_merge_serializers.OfferingMergeIssueSerializer(
        many=True,
        help_text="What that merge would ask staff to acknowledge.",
    )
    orphan_count = serializers.IntegerField()
    candidates = DuplicateOfferingCandidateSerializer(many=True)


class InstanceMetricsPollingSerializer(serializers.Serializer):
    """How often an instance's metrics are read, and whether the user may change it."""

    enabled = serializers.BooleanField(
        help_text="Whether the instance's provider collects instance metrics."
    )
    interval_minutes = serializers.IntegerField(
        help_text="Minutes between reads now, the faster ones included."
    )
    offering_interval_minutes = serializers.IntegerField(
        help_text="Minutes between reads when nobody asked for faster ones."
    )
    faster_until = serializers.DateTimeField(allow_null=True)
    last_polled_at = serializers.DateTimeField(allow_null=True)
    next_poll_at = serializers.DateTimeField(
        allow_null=True, help_text="Empty while the instance is not running."
    )
    can_manage = serializers.BooleanField(
        help_text="Whether the user may ask for faster reads or a read now."
    )
    instance_name = serializers.CharField(
        allow_null=True,
        help_text="The instance whose reads cover the resource; for a volume, the "
        "one it is attached to. Empty for a detached volume.",
    )
    instance_resource_uuid = serializers.UUIDField(format="hex", allow_null=True)


class InstanceMetricsFasterUpdatesSerializer(serializers.Serializer):
    interval_minutes = serializers.ChoiceField(choices=metrics.FAST_INTERVALS)
    hours = serializers.IntegerField(min_value=1, max_value=metrics.MAX_FAST_HOURS)


class OpenStackPluginOptionsSerializer(serializers.Serializer):
    pre_flight_check_enabled = serializers.BooleanField(
        required=False,
        help_text="Check the tenant's quotas before an instance is ordered",
    )
    default_internal_network_mtu = serializers.IntegerField(
        required=False,
        min_value=68,
        max_value=9000,
        help_text="If set, it will be used as a default MTU for the first network in a tenant",
    )
    max_instances = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of instances in OpenStack tenant",
    )
    max_volumes = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of volumes in OpenStack tenant",
    )
    max_security_groups = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of security groups in OpenStack tenant",
    )
    storage_mode = serializers.ChoiceField(
        required=False,
        choices=["fixed", "dynamic"],
        help_text="Storage mode for OpenStack offering",
    )
    snapshot_size_limit_gb = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for snapshot size in GB",
    )
    lbaas_enabled = serializers.BooleanField(
        required=False,
        help_text="If True, Octavia LBaaS (load balancers) is intended to be available for tenants from this offering.",
    )
    usage_poll_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=15,
        max_value=1440,
        help_text="Interval in minutes between usage polling for this offering (default: 60)",
    )
    instance_metrics_enabled = serializers.BooleanField(
        required=False,
        help_text="Collect custom metrics of the instances in tenants of this "
        "offering and show them to their projects.",
    )
    instance_metrics = serializers.ListField(
        child=serializers.ChoiceField(
            choices=INSTANCE_METRIC_KEYS + VOLUME_METRIC_KEYS
        ),
        required=False,
        allow_empty=True,
        help_text="Instance and volume metrics shown to projects; empty shows "
        "all of them.",
    )
    instance_metrics_poll_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=5,
        max_value=1440,
        help_text="Minutes between custom metrics polls of each instance in "
        "tenants of this offering (default: 360).",
    )
    billing_source = serializers.ChoiceField(
        required=False,
        choices=["quota", "placement"],
        help_text="Source for OpenStack instance compute ComponentUsage: "
        "'quota' (flavor-derived Nova quota, default) or 'placement' "
        "(Placement allocations; also bills VGPU/PCI/custom resource classes).",
    )
    bill_inactive_instances = serializers.BooleanField(
        required=False,
        help_text="Bill the cores, RAM and other compute of instances that are "
        "not running (SHUTOFF, SUSPENDED, SHELVED, SHELVED_OFFLOADED) under "
        "usage-based billing (default: true). Storage is billed either way.",
    )
