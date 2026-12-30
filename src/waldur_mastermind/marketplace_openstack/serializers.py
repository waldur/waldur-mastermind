from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import prefetch_related_objects
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.core.typed_options import serializer_from_options
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.offering_merge import (
    serializers as offering_merge_serializers,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import queries as resources_queries
from waldur_mastermind.marketplace_openstack import metrics
from waldur_mastermind.marketplace_openstack import models as billing_models
from waldur_mastermind.marketplace_openstack.enums import (
    ImageContainerFormats,
    ImageDiskFormats,
    ImageVisibilities,
)
from waldur_mastermind.marketplace_openstack.utils import _apply_quotas
from waldur_openstack import models as openstack_models
from waldur_openstack import serializers as openstack_serializers

from .options import OpenStackPluginOptions, OpenStackSecretOptions
from .utils import external_ip_mapper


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


def load_volume_resource_uuids(volumes, ctx):
    """The UUID of the marketplace resource of each volume, in one query."""
    return dict(
        resources_models.Resource.objects.filter(
            content_type=ContentType.objects.get_for_model(openstack_models.Volume),
            object_id__in=[volume.pk for volume in volumes],
        ).values_list("object_id", "uuid")
    )


# The marketplace resource of a volume nested in an instance.
NESTED_VOLUME_RESOURCE_UUID = contributions.Contribution(
    key="marketplace_openstack.volume_resource_uuid",
    load=load_volume_resource_uuids,
    fields={
        "marketplace_resource_uuid": contributions.Projection(
            serializers.CharField(read_only=True, allow_null=True),
            get=lambda uuid: uuid.hex,
        )
    },
)


def load_router_external_ips(routers, ctx):
    """The external addresses of each router's fixed IPs, through the
    external IP mapping of its tenant's offering."""
    tenant_ids = {router.tenant_id for router in routers if router.tenant_id}
    offering_by_tenant = {
        resource.object_id: resource.offering
        for resource in resources_models.Resource.objects.filter(
            content_type=ContentType.objects.get_for_model(openstack_models.Tenant),
            object_id__in=tenant_ids,
        ).select_related("offering")
    }
    mappers = {}
    external_ips = {}
    for router in routers:
        offering = offering_by_tenant.get(router.tenant_id)
        if offering is None:
            continue
        if offering.pk not in mappers:
            mappers[offering.pk] = external_ip_mapper(offering)
        mapped = (mappers[offering.pk](ip) for ip in router.fixed_ips)
        external_ips[router.pk] = [ip for ip in mapped if ip]
    return external_ips


ROUTER_EXTERNAL_IPS = contributions.Contribution(
    key="marketplace_openstack.router_external_ips",
    load=load_router_external_ips,
    fields={
        "offering_external_ips": contributions.Projection(
            serializers.ListField(
                child=serializers.CharField(), read_only=True, allow_null=True
            )
        )
    },
)


def _config_drive_default(offering: catalog_models.Offering) -> bool:
    try:
        service = offering.scope
    except AttributeError:
        return False
    if isinstance(service, structure_models.BaseResource):
        service = service.service_settings
    if not isinstance(service, structure_models.ServiceSettings):
        return False
    return bool(service.options.get("config_drive", False))


def load_config_drive_defaults(offerings, ctx):
    """The OpenStack-wide config_drive default of each offering's service
    settings, reached through its scope."""
    offerings = list(offerings)
    prefetch_related_objects(offerings, "scope")
    prefetch_related_objects(
        [
            offering.scope
            for offering in offerings
            if isinstance(offering.scope, structure_models.BaseResource)
        ],
        "service_settings",
    )
    return {offering.pk: _config_drive_default(offering) for offering in offerings}


# Kept here, not in marketplace core, so that OpenStack-specific concerns do
# not leak into the generic marketplace offering serializer.
OFFERING_CONFIG_DRIVE_DEFAULT = contributions.Contribution(
    key="marketplace_openstack.config_drive_default",
    load=load_config_drive_defaults,
    fields={
        "config_drive_default": contributions.Projection(
            serializers.BooleanField(read_only=True), default=False
        )
    },
)


def _make_related_marketplace_uuid_loader(model_class, fk_attr: str):
    """Build a contribution loader resolving a related scope's marketplace UUID
    in one query per page."""

    def _load(objects, ctx):
        uuids = resources_queries.load_marketplace_uuids_for_model(
            model_class, (getattr(obj, fk_attr) for obj in objects)
        )
        return {
            obj.pk: uuids[fk_id]
            for obj in objects
            if (fk_id := getattr(obj, fk_attr)) in uuids
        }

    return _load


VOLUME_INSTANCE_MARKETPLACE_UUID = contributions.Contribution(
    key="marketplace_openstack.volume_instance_marketplace_uuid",
    load=_make_related_marketplace_uuid_loader(
        openstack_models.Instance, "instance_id"
    ),
    fields={
        "instance_marketplace_uuid": contributions.Projection(
            serializers.UUIDField(read_only=True)
        )
    },
)

SNAPSHOT_SOURCE_VOLUME_MARKETPLACE_UUID = contributions.Contribution(
    key="marketplace_openstack.snapshot_source_volume_marketplace_uuid",
    load=_make_related_marketplace_uuid_loader(
        openstack_models.Volume, "source_volume_id"
    ),
    fields={
        "source_volume_marketplace_uuid": contributions.Projection(
            serializers.UUIDField(read_only=True)
        )
    },
)

BACKUP_INSTANCE_MARKETPLACE_UUID = contributions.Contribution(
    key="marketplace_openstack.backup_instance_marketplace_uuid",
    load=_make_related_marketplace_uuid_loader(
        openstack_models.Instance, "instance_id"
    ),
    fields={
        "instance_marketplace_uuid": contributions.Projection(
            serializers.UUIDField(read_only=True)
        )
    },
)


def register_contributions():
    """What this app shows on OpenStack resources and on public offerings;
    called from MarketplaceOpenStackConfig.ready()."""
    contributions.register(
        openstack_serializers.OpenStackNestedVolumeSerializer,
        NESTED_VOLUME_RESOURCE_UUID,
    )
    contributions.register(
        openstack_serializers.OpenStackVolumeSerializer,
        VOLUME_INSTANCE_MARKETPLACE_UUID,
    )
    contributions.register(
        openstack_serializers.OpenStackSnapshotSerializer,
        SNAPSHOT_SOURCE_VOLUME_MARKETPLACE_UUID,
    )
    contributions.register(
        openstack_serializers.OpenStackBackupSerializer,
        BACKUP_INSTANCE_MARKETPLACE_UUID,
    )
    contributions.register(
        openstack_serializers.OpenStackRouterSerializer, ROUTER_EXTERNAL_IPS
    )
    # Not on booking's offering, which extends the public details.
    contributions.register(
        catalog_serializers.PublicOfferingDetailsSerializer,
        OFFERING_CONFIG_DRIVE_DEFAULT,
        subclasses=False,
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
    name = serializers.CharField()
    min_ram = serializers.IntegerField(required=False, default=0)
    min_disk = serializers.IntegerField(required=False, default=0)
    disk_format = serializers.ChoiceField(
        choices=ImageDiskFormats.choices, default=ImageDiskFormats.QCOW2
    )
    container_format = serializers.ChoiceField(
        choices=ImageContainerFormats.choices, default=ImageContainerFormats.BARE
    )
    visibility = serializers.ChoiceField(
        choices=ImageVisibilities.choices,
        default=ImageVisibilities.PRIVATE,
    )

    def validate_visibility(self, value):
        public_images_is_available = self.context.get("public_images_is_available")
        if value == ImageVisibilities.PUBLIC and not public_images_is_available:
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


OpenStackPluginOptionsSerializer = serializer_from_options(
    OpenStackPluginOptions,
    "OpenStackPluginOptionsSerializer",
    module=__name__,
)


OpenstackSecretOptionsSerializer = serializer_from_options(
    OpenStackSecretOptions,
    "OpenstackSecretOptionsSerializer",
    module=__name__,
)


class OfferingPciAliasesSerializer(serializers.Serializer):
    pci_aliases = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text="PCI device aliases, such as GPU models, that flavors of the "
        "offering's cloud request.",
    )


class ServerComponentUsageSerializer(serializers.ModelSerializer):
    resource_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.uuid"
    )
    plan_uuid = serializers.UUIDField(
        read_only=True, allow_null=True, source="component_usage.plan_period.plan.uuid"
    )
    component_type = serializers.CharField(
        read_only=True, source="component_usage.component.type"
    )
    measured_unit = serializers.CharField(
        read_only=True, source="component_usage.component.measured_unit"
    )
    billing_period = serializers.DateField(
        read_only=True, source="component_usage.billing_period"
    )

    class Meta:
        model = billing_models.ServerComponentUsage
        fields = (
            "uuid",
            "server_id",
            "server_name",
            "usage",
            "resource_uuid",
            "plan_uuid",
            "component_type",
            "measured_unit",
            "billing_period",
        )
        read_only_fields = fields
