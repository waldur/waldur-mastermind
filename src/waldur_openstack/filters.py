from typing import cast

import django_filters
from django.db.models import JSONField, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, NullIf
from django_filters.widgets import BooleanWidget
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.core import utils as core_utils
from waldur_core.core.auth_utils import is_pat_auth
from waldur_core.core.enums import CoreStates
from waldur_core.core.permissions import has_staff_or_support_read_access
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.utils import check_pat_binding_on_path
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers,
)
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_openstack import enums
from waldur_openstack.enums import RbacPolicyDirections
from waldur_openstack.utils import get_valid_availability_zones, provider_binding_path

from . import models


class TenantFilterSet(django_filters.FilterSet):
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="tenant__uuid",
        label="Tenant UUID",
    )
    tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail",
        field_name="tenant__uuid",
        label="Tenant URL",
    )


class SharedTenantFilterSet(django_filters.FilterSet):
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail", method="filter_tenant", label="Tenant UUID"
    )
    tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail",
        method="filter_tenant",
        label="Tenant URL",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering",
        label="Offering UUID",
    )

    def filter_tenant(self, queryset, name, value):
        try:
            tenant = models.Tenant.objects.get(uuid=value)
        except models.Tenant.DoesNotExist:
            return queryset.none()
        return queryset.filter(tenants=tenant)

    def filter_offering(self, queryset, name, value):
        """Narrow service properties to those an offering can use.

        An offering's scope is a generic relation, and OpenStack uses two kinds.
        The tenant-provisioning offering is scoped to the service settings,
        while the per-tenant instance and volume offerings that Waldur creates
        alongside a tenant are scoped to that tenant. Assuming settings meant a
        tenant-scoped offering reached a Tenant queryset with a Tenant instance,
        which Django rejects outright — the request failed with a 500 rather
        than an empty or filtered result.
        """
        try:
            offering = Offering.objects.get(uuid=value)
        except Offering.DoesNotExist:
            return queryset.none()

        scope = offering.scope
        if isinstance(scope, models.Tenant):
            return queryset.filter(tenants=scope).distinct()
        if isinstance(scope, structure_models.ServiceSettings):
            tenants = models.Tenant.objects.filter(service_settings=scope)
            if tenants.exists():
                return queryset.filter(tenants__in=tenants).distinct()
            # Fall back to service settings level when no tenants exist yet
            return queryset.filter(settings=scope)
        return queryset.none()


class SecurityGroupFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    query = django_filters.CharFilter(
        method="filter_query", label="Search by name or description"
    )

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.SecurityGroup

    def filter_query(self, queryset, name, value):
        query = queryset.filter(
            Q(name__icontains=value) | Q(description__icontains=value)
        )
        return query


class ServerGroupFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.ServerGroup


class DnsZoneFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.DnsZone


class DnsRecordSetFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    zone_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-dns-zone-detail",
        field_name="zone__uuid",
        label="DNS zone UUID",
    )
    zone = core_filters.URLFilter(
        view_name="openstack-dns-zone-detail",
        field_name="zone__uuid",
        label="DNS zone URL",
    )
    record_type = django_filters.ChoiceFilter(
        choices=enums.DnsRecordTypes.choices, label="Record type"
    )

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.DnsRecordSet


class FloatingIPFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    free = django_filters.BooleanFilter(
        field_name="port", lookup_expr="isnull", widget=BooleanWidget, label="Is free"
    )
    address = core_filters.IPAddressFilter(label="Address")
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by name, address or mapped public IP",
    )

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(name__icontains=value)
            | Q(address__icontains=value)
            | Q(external_address__icontains=value)
        )

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.FloatingIP
        fields = structure_filters.BaseResourceFilter.Meta.fields + (
            "runtime_state",
            "address",
        )


class FlavorFilter(
    SharedTenantFilterSet, structure_filters.ServicePropertySettingsFilter
):
    o = django_filters.OrderingFilter(fields=("cores", "ram", "disk"), label="Ordering")
    name_iregex = django_filters.CharFilter(
        field_name="name", lookup_expr="iregex", label="Name (regex)"
    )

    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.Flavor
        fields = dict(
            {
                "cores": ["exact", "gte", "lte"],
                "ram": ["exact", "gte", "lte"],
                "disk": ["exact", "gte", "lte"],
            },
            **{
                field: ["exact"]
                for field in structure_filters.ServicePropertySettingsFilter.Meta.fields
            },
        )


class ImageFilter(
    SharedTenantFilterSet, structure_filters.ServicePropertySettingsFilter
):
    show_duplicate_names = django_filters.BooleanFilter(
        method="filter_show_duplicate_names",
        label="Show duplicate image names",
        widget=BooleanWidget,
    )
    is_rescue_image = django_filters.BooleanFilter(
        method="filter_is_rescue_image",
        label="Filter to images usable as Nova rescue images.",
        widget=BooleanWidget,
    )

    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.Image

    def filter_show_duplicate_names(self, queryset, name, value):
        if value:
            return queryset.model.all_objects.all()
        return queryset

    def filter_is_rescue_image(self, queryset, name, value):
        if value is None:
            return queryset
        # Either property is sufficient to mark an image as a rescue image.
        rescue_q = ~Q(hw_rescue_device="") | ~Q(hw_rescue_bus="")
        return queryset.filter(rescue_q) if value else queryset.exclude(rescue_q)


class VolumeTypeFilter(
    SharedTenantFilterSet, structure_filters.ServicePropertySettingsFilter
):
    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.VolumeType


class ExternalNetworkFilter(structure_filters.ServicePropertySettingsFilter):
    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.ExternalNetwork


def _owned_customers_within_bindings(request):
    """Ids of the organizations the request's user owns, as a provider sees
    its clouds' private rows: with a personal access token, only those its
    bindings reach, as for acting on them (``utils.is_openstack_service_provider``)."""
    owned = get_connected_customers(request.user, CustomerRole.OWNER)
    if not is_pat_auth(getattr(request, "auth", None)):
        return owned
    return [
        customer.id
        for customer in structure_models.Customer.objects.filter(
            id__in=owned
        ).select_related("serviceprovider")
        if check_pat_binding_on_path(request, provider_binding_path(customer))
    ]


class ExternalNetworkVisibilityFilterBackend(BaseFilterBackend):
    """Staff and support see every external network (with a personal access
    token, only one carrying the staff or support scope). Owners of the
    organization that owns a cloud's service settings see all of that cloud's;
    others see the shared external networks of the service settings they can
    see.

    A non-shared external network is provider-internal, as
    ``utils.get_tenant_external_networks`` says, and is not shown to consumers.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        # A personal access token reaches every row only with the staff or
        # support scope.
        sees_all = has_staff_or_support_read_access(request)
        if sees_all:
            return queryset
        user = request.user
        owned_customers = _owned_customers_within_bindings(request)
        visible_settings = filter_queryset_for_user(
            structure_models.ServiceSettings.objects.all(), user, sees_all=sees_all
        )
        return queryset.filter(
            Q(settings__customer__in=owned_customers)
            | Q(is_shared=True, settings__in=visible_settings)
        )


class VolumeTypeVisibilityFilterBackend(BaseFilterBackend):
    """Every signed-in user sees the public volume types. A private one is
    shown to staff and support (with a personal access token, only one
    carrying the staff or support scope), to owners of the organization that
    owns its cloud's service settings, and to those who see a tenant it is
    assigned to.

    A private Cinder volume type is given to particular projects, and its name
    and description may name the organization it was made for. Public types
    are the cloud's catalog, which the tenant order form reads by service
    settings before the caller has a tenant there.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        sees_all = has_staff_or_support_read_access(request)
        if sees_all:
            return queryset
        user = request.user
        owned_customers = _owned_customers_within_bindings(request)
        visible_tenants = filter_queryset_for_user(
            models.Tenant.objects.all(), user, sees_all=sees_all
        )
        # A subquery rather than a join on the tenants, which would repeat a
        # type once per tenant and need a DISTINCT over every column.
        assigned = models.VolumeType.tenants.through.objects.filter(
            tenant__in=visible_tenants
        ).values("volumetype_id")
        return queryset.filter(
            Q(is_public=True)
            | Q(settings__customer__in=owned_customers)
            | Q(pk__in=assigned)
        )


class AvailabilityZoneVisibilityFilterBackend(BaseFilterBackend):
    """Staff and support see every availability zone (with a personal access
    token, only one carrying the staff or support scope); others see the
    zones of the service settings they can see, and of the clouds of the
    tenants they can see.

    Zones are the cloud's, not a tenant's: they are pulled per service
    settings, and their tenant field, which only rows from older pulls have
    set, is not used.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        sees_all = has_staff_or_support_read_access(request)
        if sees_all:
            return queryset
        user = request.user
        visible_settings = filter_queryset_for_user(
            structure_models.ServiceSettings.objects.all(), user, sees_all=sees_all
        )
        tenant_settings = filter_queryset_for_user(
            models.Tenant.objects.all(), user, sees_all=sees_all
        ).values("service_settings")
        return queryset.filter(
            Q(settings__in=visible_settings) | Q(settings__in=tenant_settings)
        )


class HypervisorFilter(structure_filters.ServicePropertySettingsFilter):
    trait = django_filters.CharFilter(
        method="filter_traits_and",
        label="Trait names with AND logic (comma-separated)",
    )

    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.Hypervisor
        fields = structure_filters.ServicePropertySettingsFilter.Meta.fields + (
            "hypervisor_type",
            "state",
            "status",
        )

    def filter_traits_and(self, queryset, name, value):
        """Filter hypervisors that have ALL specified traits (AND logic).

        Accepts comma-separated trait names (case-insensitive exact match);
        a single value degenerates to a plain single-trait filter. Note that
        CUSTOM_* trait names are only meaningful within a single source, so
        callers should scope by settings_uuid when filtering on them.
        """
        if not value:
            return queryset
        names = [n.strip() for n in value.split(",") if n.strip()]
        for trait_name in names:
            queryset = queryset.filter(traits__name__iexact=trait_name)
        return queryset.distinct()


class HypervisorInventoryFilter(django_filters.FilterSet):
    hypervisor_uuid = core_filters.RelatedUUIDFilter(
        field_name="hypervisor__uuid",
        view_name="openstack-hypervisor-detail",
    )
    settings_uuid = core_filters.RelatedUUIDFilter(
        field_name="hypervisor__settings__uuid",
        view_name="servicesettings-detail",
    )
    resource_class = django_filters.CharFilter(lookup_expr="iexact")

    class Meta:
        model = models.HypervisorInventory
        fields = ("hypervisor_uuid", "settings_uuid", "resource_class")


class RouterFilter(TenantFilterSet, structure_filters.NameFilterSet):
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.Router
        fields = ("state",)


class LoadBalancerFilter(TenantFilterSet, structure_filters.NameFilterSet):
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.LoadBalancer
        fields = ("state",)


class PoolFilter(structure_filters.NameFilterSet):
    load_balancer_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="load_balancer__uuid",
        label="Load balancer UUID",
    )
    load_balancer = core_filters.URLFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="load_balancer__uuid",
        label="Load balancer URL",
    )
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="load_balancer__tenant__uuid",
        label="Tenant UUID",
    )
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.Pool
        fields = ("state",)


class ListenerFilter(structure_filters.NameFilterSet):
    load_balancer_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="load_balancer__uuid",
        label="Load balancer UUID",
    )
    load_balancer = core_filters.URLFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="load_balancer__uuid",
        label="Load balancer URL",
    )
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="load_balancer__tenant__uuid",
        label="Tenant UUID",
    )
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.Listener
        fields = ("state",)


class PoolMemberFilter(structure_filters.NameFilterSet):
    pool_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-pool-detail",
        field_name="pool__uuid",
        label="Pool UUID",
    )
    pool = core_filters.URLFilter(
        view_name="openstack-pool-detail",
        field_name="pool__uuid",
        label="Pool URL",
    )
    load_balancer_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="pool__load_balancer__uuid",
        label="Load balancer UUID",
    )
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="pool__load_balancer__tenant__uuid",
        label="Tenant UUID",
    )
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.PoolMember
        fields = ("state",)


class HealthMonitorFilter(structure_filters.NameFilterSet):
    pool_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-pool-detail",
        field_name="pool__uuid",
        label="Pool UUID",
    )
    pool = core_filters.URLFilter(
        view_name="openstack-pool-detail",
        field_name="pool__uuid",
        label="Pool URL",
    )
    load_balancer_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-loadbalancer-detail",
        field_name="pool__load_balancer__uuid",
        label="Load balancer UUID",
    )
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="pool__load_balancer__tenant__uuid",
        label="Tenant UUID",
    )
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )

    class Meta:
        model = models.HealthMonitor
        fields = ("state",)


class PortFilter(TenantFilterSet, structure_filters.NameFilterSet):
    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("created", "created"),
            ("mac_address", "mac_address"),
            ("device_owner", "device_owner"),
            ("admin_state_up", "admin_state_up"),
            ("status", "status"),
            ("network__name", "network_name"),
            ("subnet__name", "subnet_name"),
            ("instance__name", "instance_name"),
        ),
        label="Ordering",
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by name, MAC address, backend ID, fixed IP, "
        "floating IP or its mapped public IP",
    )
    has_device_owner = django_filters.BooleanFilter(
        method="filter_has_device_owner", label="Has device owner"
    )
    exclude_subnet_uuids = django_filters.CharFilter(
        method="filter_exclude_subnet_uuids",
        label="Exclude Subnet UUIDs (comma-separated)",
    )
    network_name = django_filters.CharFilter(
        label="Search by network name", field_name="network__name"
    )
    network_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-network-detail",
        label="Search by network UUID",
        field_name="network__uuid",
    )
    fixed_ips = django_filters.CharFilter(
        label="Search by fixed IP", lookup_expr="icontains"
    )

    def filter_has_device_owner(self, queryset, name, value):
        if value:
            return queryset.exclude(device_owner="").exclude(device_owner__isnull=True)
        else:
            return queryset.filter(Q(device_owner="") | Q(device_owner__isnull=True))

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(name__icontains=value)
            | Q(mac_address__icontains=value)
            | Q(backend_id__icontains=value)
            | Q(fixed_ips__icontains=value)
            | Q(floating_ips__address__icontains=value)
            | Q(floating_ips__external_address__icontains=value)
        ).distinct()

    def filter_exclude_subnet_uuids(self, queryset, name, value):
        if not value:
            return queryset
        uuids = [uuid.strip() for uuid in value.split(",") if uuid.strip()]
        if uuids:
            return queryset.exclude(subnet__uuid__in=uuids)
        return queryset

    class Meta:
        model = models.Port
        fields = (
            "status",
            "mac_address",
            "backend_id",
            "admin_state_up",
            "device_owner",
            "device_id",
        )


def filter_tenant_fabric(model):
    target_tenant_path = ""
    tenant_path = ""

    if model == models.Network:
        target_tenant_path = "rbac_policies__target_tenant"
        tenant_path = "tenant"
    elif model == models.SubNet:
        target_tenant_path = "network__rbac_policies__target_tenant"
        tenant_path = "network__tenant"

    def filter_tenant(self, queryset, name, value):
        if name == "tenant":
            uuid = list(filter(None, value.split("/")))[-1]
        else:
            uuid = value

        try:
            tenant = models.Tenant.objects.get(uuid=uuid)
        except models.Tenant.DoesNotExist:
            return queryset.none()

        direct_networks = queryset.filter(**{tenant_path: tenant})
        # A subquery, not a join through the RBAC policies: a network shared
        # with the tenant under two policy types would be listed twice.
        rbac_networks = queryset.filter(
            pk__in=queryset.model.objects.filter(**{target_tenant_path: tenant}).values(
                "pk"
            )
        )

        if self.request.query_params.get("direct_only") == "true":
            return direct_networks

        if self.request.query_params.get("rbac_only") == "true":
            return rbac_networks

        return (direct_networks | rbac_networks).distinct()

    return filter_tenant


class NetworkFilter(structure_filters.BaseResourceFilter):
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail", method="filter_tenant", label="Tenant UUID"
    )
    tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail", method="filter_tenant", label="Tenant URL"
    )
    direct_only = django_filters.BooleanFilter(
        method="filter_direct_only", label="Direct only"
    )
    rbac_only = django_filters.BooleanFilter(
        method="filter_rbac_only", label="RBAC only"
    )

    filter_tenant = filter_tenant_fabric(models.Network)

    def filter_direct_only(self, queryset, name, value):
        return queryset

    def filter_rbac_only(self, queryset, name, value):
        return queryset

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.Network
        fields = structure_filters.BaseResourceFilter.Meta.fields + (
            "type",
            "is_external",
        )


class SubNetFilter(structure_filters.BaseResourceFilter):
    network_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-network-detail",
        field_name="network__uuid",
        label="Network UUID",
    )
    network = core_filters.URLFilter(
        view_name="openstack-network-detail",
        field_name="network__uuid",
        label="Network URL",
    )

    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail", method="filter_tenant", label="Tenant UUID"
    )
    tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail", method="filter_tenant", label="Tenant URL"
    )
    direct_only = django_filters.BooleanFilter(
        method="filter_direct_only", label="Direct only"
    )
    rbac_only = django_filters.BooleanFilter(
        method="filter_rbac_only", label="RBAC only"
    )

    filter_tenant = filter_tenant_fabric(models.SubNet)

    def filter_direct_only(self, queryset, name, value):
        return queryset

    def filter_rbac_only(self, queryset, name, value):
        return queryset

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.SubNet
        fields = structure_filters.BaseResourceFilter.Meta.fields + (
            "ip_version",
            "enable_dhcp",
        )


class VolumeFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    instance = core_filters.URLFilter(
        view_name="openstack-instance-detail",
        field_name="instance__uuid",
        label="Instance URL",
    )
    instance_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-instance-detail",
        field_name="instance__uuid",
        label="Instance UUID",
    )

    snapshot = core_filters.URLFilter(
        view_name="openstack-snapshot-detail",
        field_name="restoration__snapshot__uuid",
        label="Snapshot URL",
    )
    snapshot_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-snapshot-detail",
        field_name="restoration__snapshot__uuid",
        label="Snapshot UUID",
    )

    availability_zone_name = django_filters.CharFilter(
        field_name="availability_zone__name", label="Availability zone name"
    )

    attach_instance_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-instance-detail",
        method="filter_attach_instance",
        label="Filter for attachment to instance UUID",
    )

    def filter_attach_instance(self, queryset, name, value):
        """
        This filter is used by volume attachment dialog for instance.
        It allows to filter out volumes that could be attached to the given instance.
        """
        try:
            instance = models.Instance.objects.get(uuid=value)
        except models.Volume.DoesNotExist:
            return queryset.none()

        queryset = queryset.filter(
            tenant=instance.tenant, project=instance.project
        ).exclude(instance=instance)

        zones_map = get_valid_availability_zones(instance)
        if instance.availability_zone and zones_map:
            zone_names = {
                nova_zone
                for (nova_zone, cinder_zone) in zones_map.items()
                if cinder_zone == instance.availability_zone.name
            }
            nova_zones = models.InstanceAvailabilityZone.objects.filter(
                tenant=instance.tenant, name__in=zone_names, available=True
            )
            queryset = queryset.filter(availability_zone__in=nova_zones)
        return queryset

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.Volume
        fields = structure_filters.BaseResourceFilter.Meta.fields + ("runtime_state",)

    ORDERING_FIELDS = structure_filters.BaseResourceFilter.ORDERING_FIELDS + (
        ("instance__name", "instance_name"),
        ("size", "size"),
    )


class SnapshotFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    source_volume_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-volume-detail",
        field_name="source_volume__uuid",
        label="Source volume UUID",
    )
    source_volume = core_filters.URLFilter(
        view_name="openstack-volume-detail",
        field_name="source_volume__uuid",
        label="Source volume URL",
    )
    backup_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-backup-detail",
        field_name="backups__uuid",
        label="Backup UUID",
    )
    backup = core_filters.URLFilter(
        view_name="openstack-backup-detail",
        field_name="backups__uuid",
        label="Backup URL",
    )

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.Snapshot
        fields = structure_filters.BaseResourceFilter.Meta.fields + ("runtime_state",)

    ORDERING_FIELDS = structure_filters.BaseResourceFilter.ORDERING_FIELDS + (
        ("source_volume__name", "source_volume_name"),
        ("size", "size"),
    )


class InstanceAvailabilityZoneFilter(
    TenantFilterSet, structure_filters.ServicePropertySettingsFilter
):
    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.InstanceAvailabilityZone


class InstanceOrderingFilter(django_filters.OrderingFilter):
    """Orders by ip_address: the first fixed IP of the instance's first port.

    fixed_ips is JSON stored as text (waldur_core's JSONField is a TextField),
    which has no key lookups: cast to jsonb, its first IP is read through a
    subquery, which also keeps an instance with several ports to one row. The
    IP is annotated only when the ordering asks for it.
    """

    def filter(self, qs, value):
        if value and any(v.lstrip("-") == "ip_address" for v in value):
            first_ip = (
                models.Port.objects.filter(instance=OuterRef("pk"))
                .order_by("id")
                .annotate(
                    ip=KeyTextTransform(
                        "ip_address",
                        KeyTransform(
                            0, Cast(NullIf("fixed_ips", Value("")), JSONField())
                        ),
                    )
                )
                .values("ip")[:1]
            )
            qs = qs.annotate(first_fixed_ip=Subquery(first_ip))
        return super().filter(qs, value)


class InstanceFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["o"] = InstanceOrderingFilter(
            fields=self.ORDERING_FIELDS, label="Ordering"
        )

    # Through the ports and their floating IPs, which can match twice: an
    # address is unique only within a tenant.
    external_ip = core_filters.IPAddressFilter(
        field_name="ports__floating_ips__address", label="External IP", distinct=True
    )
    availability_zone_name = django_filters.CharFilter(
        field_name="availability_zone__name", label="Availability zone name"
    )
    attach_volume_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-volume-detail",
        method="filter_attach_volume",
        label="Filter for attachment to volume UUID",
    )
    security_group = core_filters.URLFilter(
        view_name="openstack-sgp-detail",
        method="filter_security_group_url",
        label="Security group URL",
    )
    security_group_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-sgp-detail",
        method="filter_security_group",
        label="Security group UUID",
    )
    query = django_filters.CharFilter(
        method="filter_query", label="Search by name, internal IP, or external IP"
    )

    def filter_security_group(self, queryset, name, value):
        """
        A security group is attached to an instance directly, as reported by
        Nova, and to its ports, as applied by Neutron. Both relations are
        traversed, since the direct one is refreshed by instance pull only.
        """
        return queryset.filter(
            Q(security_groups__uuid=value) | Q(ports__security_groups__uuid=value)
        ).distinct()

    def filter_security_group_url(self, queryset, name, value):
        # A filter method replaces Filter.filter, so the URL is resolved to the
        # UUID here instead of by URLFilter itself.
        security_group_filter = cast(
            core_filters.URLFilter, self.filters["security_group"]
        )
        uuid = security_group_filter.get_uuid(value)
        if not uuid or not core_utils.is_uuid_like(uuid):
            return queryset.none()
        return self.filter_security_group(queryset, name, uuid)

    def filter_attach_volume(self, queryset, name, value):
        """
        This filter is used by volume attachment dialog.
        It allows to filter out instances that could be attached to the given volume.
        """
        try:
            volume = models.Volume.objects.get(uuid=value)
        except models.Volume.DoesNotExist:
            return queryset.none()

        queryset = queryset.filter(tenant=volume.tenant, project=volume.project)

        zones_map = get_valid_availability_zones(volume)
        if volume.availability_zone and zones_map:
            zone_names = {
                nova_zone
                for (nova_zone, cinder_zone) in zones_map.items()
                if cinder_zone == volume.availability_zone.name
            }
            nova_zones = models.InstanceAvailabilityZone.objects.filter(
                tenant=volume.tenant,
                name__in=zone_names,
                available=True,
            )
            queryset = queryset.filter(availability_zone__in=nova_zones)
        return queryset

    def filter_query(self, queryset, name, value):
        """
        This filter allows searching instances by name, internal IP, or external IP.
        """
        return queryset.filter(
            Q(name__icontains=value)
            | Q(ports__floating_ips__address__icontains=value)
            | Q(ports__fixed_ips__icontains=value)
        ).distinct()

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.Instance
        fields = structure_filters.BaseResourceFilter.Meta.fields + (
            "runtime_state",
            "external_ip",
        )

    ORDERING_FIELDS = structure_filters.BaseResourceFilter.ORDERING_FIELDS + (
        ("first_fixed_ip", "ip_address"),
        ("ports__floating_ips__address", "external_ips"),
    )


class BackupFilter(TenantFilterSet, structure_filters.BaseResourceFilter):
    instance = core_filters.URLFilter(
        view_name="openstack-instance-detail",
        field_name="instance__uuid",
        label="Instance URL",
    )
    instance_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-instance-detail",
        field_name="instance__uuid",
        label="Instance UUID",
    )

    class Meta(structure_filters.BaseResourceFilter.Meta):
        model = models.Backup


class VolumeAvailabilityZoneFilter(
    TenantFilterSet, structure_filters.ServicePropertySettingsFilter
):
    class Meta(structure_filters.ServicePropertySettingsFilter.Meta):
        model = models.VolumeAvailabilityZone


class NetworkRBACPolicyFilter(django_filters.FilterSet):
    tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="network__tenant__uuid",
        label="Tenant UUID",
    )
    tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail",
        field_name="network__tenant__uuid",
        label="Tenant URL",
    )

    network_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-network-detail",
        field_name="network__uuid",
        label="Network UUID",
    )
    network = core_filters.URLFilter(
        view_name="openstack-network-detail",
        field_name="network__uuid",
        label="Network URL",
    )

    target_tenant_uuid = core_filters.RelatedUUIDFilter(
        view_name="openstack-tenant-detail",
        field_name="target_tenant__uuid",
        label="Target tenant UUID",
    )
    target_tenant = core_filters.URLFilter(
        view_name="openstack-tenant-detail",
        field_name="target_tenant__uuid",
        label="Target tenant URL",
    )

    DIRECTION_CHOICES = (*RbacPolicyDirections.choices, ("all", "All"))
    direction = django_filters.ChoiceFilter(
        choices=DIRECTION_CHOICES,
        method="filter_direction",
        label="Direction relative to the requesting user",
    )

    def filter_direction(self, queryset, name, value):
        request = self.request
        user = getattr(request, "user", None) if request else None
        if value == "all" or user is None or not user.is_authenticated:
            return queryset
        if user.is_staff or user.is_support:
            return queryset
        from waldur_core.structure.managers import (
            get_connected_customers,
            get_connected_projects,
        )

        connected_projects = get_connected_projects(user)
        connected_customers = get_connected_customers(user)
        if value == RbacPolicyDirections.OUTBOUND:
            return queryset.filter(
                Q(network__tenant__project__in=connected_projects)
                | Q(network__tenant__project__customer__in=connected_customers)
            )
        if value == RbacPolicyDirections.INBOUND:
            return queryset.filter(
                Q(target_tenant__project__in=connected_projects)
                | Q(target_tenant__project__customer__in=connected_customers)
            )
        return queryset

    class Meta:
        model = models.NetworkRBACPolicy
        fields = ["policy_type"]
