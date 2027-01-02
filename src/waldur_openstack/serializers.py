import collections
import copy
import logging
import re
from ipaddress import (
    AddressValueError,
    IPv4Network,
    IPv6Network,
    NetmaskValueError,
    ip_address,
    ip_network,
)
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.contrib.auth import password_validation
from django.core.exceptions import (
    ValidationError,
)
from django.core.validators import validate_ipv46_address
from django.db import transaction
from django.db.models import Q
from django.template.defaultfilters import slugify
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from netaddr import AddrFormatError, IPNetwork, all_matching_cidrs
from rest_framework import serializers
from rest_framework.reverse import reverse

from waldur_core.core import access, contributions
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.validators import (
    BackendURLValidator,
    is_valid_ipv4_cidr,
    is_valid_ipv6_cidr,
    validate_x509_certificate,
)
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.utils import check_pat_binding_on_path
from waldur_core.quotas.models import SharedQuotaMixin
from waldur_core.quotas.serializers import QuotaSerializer
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers,
    get_connected_projects,
)
from waldur_openstack.enums import (
    PREFIX_BASED_IPV6_MODES,
    VALID_ROUTER_INTERFACE_OWNERS,
    EtherTypes,
    FederatedUserFields,
    FederatedUserMatches,
    HealthMonitorTypes,
    LoadBalancerAlgorithms,
    LoadBalancerProtocols,
    RbacPolicyDirections,
    SecurityGroupRuleDirections,
)
from waldur_openstack.utils import (
    get_designated_external_network,
    get_no_ipv4_external_network_message,
    get_subnet_external_network_id,
    get_subnet_external_network_ids,
    get_tenant_external_networks,
    get_tenant_own_external_network_id,
    get_valid_availability_zones,
    is_flavor_valid_for_tenant,
    is_image_valid_for_tenant,
    is_openstack_service_provider,
    is_valid_volume_type_name,
    is_volume_type_valid_for_tenant,
    tenant_has_ipv6,
    volume_type_name_to_quota_name,
)

from . import enums, models
from .permissions import can_manage_network_project, can_manage_project

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

logger = logging.getLogger(__name__)

# (existing floating IP or None to allocate one, subnet, external network
# backend id the caller asked a new one to come from, or "")
FloatingIPSpec = list[tuple[models.FloatingIP | None, models.SubNet, str]]


class OpenStackServiceSerializer(structure_serializers.ServiceOptionsSerializer):
    class Meta:
        secret_fields = ("backend_url", "username", "password", "domain", "certificate")

    certificate = serializers.CharField(
        required=False, validators=[validate_x509_certificate]
    )

    backend_url = serializers.CharField(
        max_length=200,
        label=_("API URL"),
        default="http://keystone.example.com:5000/v3",
        help_text=_("Keystone auth URL (e.g. http://keystone.example.com:5000/v3)"),
        validators=[BackendURLValidator()],
    )

    username = serializers.CharField(
        max_length=100, help_text=_("Administrative user"), default="admin"
    )

    password = serializers.CharField(max_length=100)

    domain = serializers.CharField(
        max_length=200,
        help_text=_("Domain name. If not defined default domain will be used."),
        required=False,
        allow_null=True,
    )

    auth_type = serializers.ChoiceField(
        source="options.auth_type",
        choices=[
            ("password", "Password"),
            ("v3applicationcredential", "Application Credential"),
        ],
        default="password",
        required=False,
        help_text=_("Authentication method: password or v3applicationcredential"),
    )

    availability_zone = serializers.CharField(
        source="options.availability_zone",
        help_text=_("Default availability zone for provisioned instances"),
        required=False,
    )

    flavor_exclude_regex = serializers.CharField(
        source="options.flavor_exclude_regex",
        help_text=_(
            "Flavors matching this regex expression will not be pulled from the backend."
        ),
        required=False,
    )

    volume_type_blacklist = serializers.CharField(
        source="options.volume_type_blacklist",
        help_text=_(
            "List of coma-separated volume types which should not be possible to select when creating VM/Volume."
        ),
        required=False,
    )

    live_resize_of_volumes_enabled = serializers.BooleanField(
        source="options.live_resize_of_volumes_enabled",
        default=False,
        required=False,
    )

    console_type = serializers.CharField(
        source="options.console_type",
        help_text=_(
            "The type of remote console. "
            "The valid values are novnc, xvpvnc, rdp-html5, "
            "spice-html5, serial, and webmks."
        ),
        default="novnc",
        required=False,
    )

    config_drive = serializers.BooleanField(
        source="options.config_drive",
        help_text=_("Indicates whether a config drive enables metadata injection"),
        required=False,
    )

    verify_ssl = serializers.BooleanField(
        source="options.verify_ssl",
        help_text=_("Verify or ignore server certificate"),
        default=False,
        required=False,
    )

    tenant_name = serializers.CharField(
        source="options.tenant_name",
        label=_("Tenant name"),
        default="admin",
        required=False,
    )

    volume_availability_zone_name = serializers.CharField(
        source="options.volume_availability_zone_name",
        label=_("Name of default volume availability zone to use"),
        help_text=_("Default availability zone name for provisioned volumes"),
        required=False,
    )

    valid_availability_zones = serializers.DictField(
        child=serializers.CharField(),
        source="options.valid_availability_zones",
        help_text=_(
            "Optional dictionary where key is Nova availability "
            "zone name and value is Cinder availability zone name."
        ),
        required=False,
    )

    external_network_id = serializers.CharField(
        source="options.external_network_id",
        help_text=_(
            "ID of OpenStack external network that will be connected to tenants"
        ),
        label=_("Public/gateway network UUID"),
        required=False,
    )

    latitude = serializers.CharField(
        source="options.latitude",
        help_text=_("Latitude of the datacenter (e.g. 40.712784)"),
        required=False,
    )

    longitude = serializers.CharField(
        source="options.longitude",
        help_text=_("Longitude of the datacenter (e.g. -74.005941)"),
        required=False,
    )

    access_url = serializers.CharField(
        source="options.access_url",
        label=_("Access URL"),
        help_text=_("Publicly accessible OpenStack dashboard URL"),
        required=False,
    )

    console_domain_override = serializers.CharField(
        source="options.console_domain_override",
        label=_("Console domain override"),
        help_text=_(
            "Override of the console URL domain. Supports hostname (e.g. lb.example.com), hostname:port (e.g. lb.example.com:443), "
            "an IPv6 address (e.g. 2001:db8::20 or [2001:db8::20]) or a bracketed IPv6 address with port (e.g. [2001:db8::20]:443). "
            "Without a port, the console's own port is kept."
        ),
        required=False,
    )

    dns_nameservers = serializers.ListField(
        child=serializers.CharField(),
        source="options.dns_nameservers",
        help_text=_(
            "Default value for new subnets DNS name servers. Should be defined as list."
        ),
        required=False,
    )

    create_ha_routers = serializers.BooleanField(
        source="options.create_ha_routers",
        default=False,
        help_text=_("Create highly available Neutron routers."),
        required=False,
    )

    federated_user_domain = serializers.CharField(
        source="options.federated_user_domain",
        label=_("Federated user domain"),
        help_text=_(
            "Keystone domain of users from the identity provider Waldur also uses "
            "(e.g. Keycloak). When set, members of a Waldur project are granted "
            "roles on its tenants, so they can use them with their own identity."
        ),
        required=False,
        allow_blank=True,
    )

    federated_member_role = serializers.CharField(
        source="options.federated_member_role",
        label=_("Federated member role"),
        help_text=_("Keystone role granted to project members."),
        default="member",
        required=False,
    )

    federated_admin_role = serializers.CharField(
        source="options.federated_admin_role",
        label=_("Federated admin role"),
        help_text=_(
            "Keystone role granted to project administrators and managers, "
            "besides the member role. Avoid 'admin', which is cloud-wide in "
            "most OpenStack services."
        ),
        default="manager",
        required=False,
    )

    federated_user_field = serializers.ChoiceField(
        source="options.federated_user_field",
        label=_("Federated user field"),
        help_text=_(
            "Waldur user field that identifies the user in the federated user "
            "domain. The default, username, holds the identity provider's "
            "subject ID for users who signed in through it. preferred_username "
            "is read from the user's details, so the identity provider must "
            "list it in its extra fields."
        ),
        choices=FederatedUserFields.choices,
        default=FederatedUserFields.USERNAME,
        required=False,
    )

    federated_user_match = serializers.ChoiceField(
        source="options.federated_user_match",
        label=_("Federated user match"),
        help_text=_(
            "How the federated user field finds the Keystone user: 'id' uses it "
            "as the Keystone user ID (UUIDs without dashes), as the third-party "
            "keystone-keycloak-backend identity driver assigns it; 'name' looks "
            "the user up by name in the federated user domain; 'federation' "
            "looks up the shadow user Keystone federation created at the user's "
            "first OpenStack login, by identity provider, protocol and subject."
        ),
        choices=FederatedUserMatches.choices,
        default=FederatedUserMatches.ID,
        required=False,
    )

    federated_registration_method = serializers.CharField(
        source="options.federated_registration_method",
        label=_("Federated registration method"),
        help_text=_(
            "Registration method of the Waldur users to sync, the name of the "
            "identity provider they signed up through (e.g. keycloak). Other "
            "users, such as local accounts, are not looked up in Keystone. "
            "Leave empty to sync every project member."
        ),
        required=False,
        allow_blank=True,
    )

    federated_idp_id = serializers.CharField(
        source="options.federated_idp_id",
        label=_("Federated identity provider ID"),
        help_text=_(
            "ID of the Keystone identity provider users sign in through, "
            "required when federated user match is 'federation'."
        ),
        required=False,
        allow_blank=True,
    )

    federated_protocol_id = serializers.CharField(
        source="options.federated_protocol_id",
        label=_("Federated protocol ID"),
        help_text=_(
            "ID of the Keystone federation protocol of that identity provider, "
            "used when federated user match is 'federation'."
        ),
        default="openid",
        required=False,
    )

    max_concurrent_provision_instance = serializers.IntegerField(
        source="options.max_concurrent_provision_instance",
        help_text=_(
            "Maximum parallel executions of provisioning operations for instances."
        ),
        required=False,
    )

    max_concurrent_provision_volume = serializers.IntegerField(
        source="options.max_concurrent_provision_volume",
        help_text=_(
            "Maximum parallel executions of provisioning operations for volumes."
        ),
        required=False,
    )

    max_concurrent_provision_snapshot = serializers.IntegerField(
        source="options.max_concurrent_provision_snapshot",
        help_text=_(
            "Maximum parallel executions of provisioning operations for snapshots."
        ),
        required=False,
    )


class OpenStackFlavorSerializer(
    core_serializers.RestrictedSerializerMixin,
    structure_serializers.BasePropertySerializer,
):
    pci_aliases = serializers.DictField(
        child=serializers.IntegerField(),
        read_only=True,
        help_text="Number of PCI devices, such as GPUs, by alias.",
    )
    display_name = serializers.SerializerMethodField()

    class Meta(structure_serializers.BasePropertySerializer.Meta):
        model = models.Flavor
        fields = (
            "url",
            "uuid",
            "name",
            "settings",
            "cores",
            "ram",
            "disk",
            "pci_aliases",
            "backend_id",
            "display_name",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {"lookup_field": "uuid"},
        }

    def get_display_name(self, flavor: models.Flavor) -> str:
        return f"{flavor.name} ({flavor.cores} CPU, {flavor.ram} MB RAM, {flavor.disk} MB HDD)"


class OpenStackImageSerializer(structure_serializers.BasePropertySerializer):
    is_rescue_image = serializers.ReadOnlyField()

    class Meta:
        model = models.Image
        fields = (
            "url",
            "uuid",
            "name",
            "min_disk",
            "min_ram",
            "settings",
            "backend_id",
            "backend_created_at",
            "hw_rescue_device",
            "hw_rescue_bus",
            "is_rescue_image",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {"lookup_field": "uuid"},
        }


class OpenStackVolumeTypeSerializer(structure_serializers.BasePropertySerializer):
    class Meta(structure_serializers.BasePropertySerializer.Meta):
        model = models.VolumeType
        fields = ("url", "uuid", "name", "description", "settings", "is_public")
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {
                "lookup_field": "uuid",
                "view_name": "servicesettings-detail",
            },
        }


class ExternalSubnetSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.ExternalSubnet
        fields = (
            "uuid",
            "name",
            "backend_id",
            "cidr",
            "gateway_ip",
            "ip_version",
            "enable_dhcp",
            "allocation_pools",
            "dns_nameservers",
            "public_ip_range",
            "description",
        )


class ExternalNetworkSerializer(
    core_serializers.RestrictedSerializerMixin,
    structure_serializers.BasePropertySerializer,
):
    subnets = ExternalSubnetSerializer(many=True, read_only=True)

    class Meta(structure_serializers.BasePropertySerializer.Meta):
        model = models.ExternalNetwork
        fields = (
            "url",
            "uuid",
            "name",
            "settings",
            "backend_id",
            "is_shared",
            "is_default",
            "status",
            "description",
            "subnets",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {"lookup_field": "uuid"},
        }


class HypervisorSummarySerializer(serializers.Serializer):
    total_vcpus = serializers.IntegerField()
    used_vcpus = serializers.IntegerField()
    total_memory_mb = serializers.IntegerField()
    used_memory_mb = serializers.IntegerField()
    total_local_gb = serializers.IntegerField()
    used_local_gb = serializers.IntegerField()
    total_running_vms = serializers.IntegerField()


class AllocationCandidatesQuerySerializer(serializers.Serializer):
    """Query params for the Placement allocation-candidates endpoint."""

    settings_uuid = serializers.UUIDField(
        help_text="UUID of the OpenStack ServiceSettings to query."
    )
    resources = serializers.CharField(
        help_text=(
            "Comma-separated resource:amount pairs, e.g. "
            "'VCPU:4,MEMORY_MB:8192,DISK_GB:10'."
        ),
    )
    # A field may be named like an attribute of Field; DRF moves it to _declared_fields.
    required = serializers.CharField(  # ty: ignore[invalid-assignment]
        required=False,
        allow_blank=True,
        help_text=(
            "Optional comma-separated list of required traits, e.g. "
            "'HW_CPU_X86_AVX2,STORAGE_DISK_SSD'."
        ),
    )
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=100, default=10
    )

    @staticmethod
    def parse_resources(spec: str) -> dict:
        """Parse 'VCPU:4,MEMORY_MB:8192' → {'VCPU': 4, 'MEMORY_MB': 8192}."""
        result = {}
        for pair in (s.strip() for s in spec.split(",") if s.strip()):
            if ":" not in pair:
                raise serializers.ValidationError(
                    f"resources entry '{pair}' must be of form CLASS:N"
                )
            cls, raw = pair.split(":", 1)
            try:
                result[cls.strip().upper()] = int(raw)
            except ValueError as e:
                raise serializers.ValidationError(
                    f"resources entry '{pair}' has non-integer amount"
                ) from e
        if not result:
            raise serializers.ValidationError(
                "resources must contain at least one CLASS:N pair"
            )
        return result


class ResourceClassSummarySerializer(serializers.Serializer):
    used = serializers.IntegerField()
    capacity = serializers.IntegerField()


class ProviderSummarySerializer(serializers.Serializer):
    resources = serializers.DictField(child=ResourceClassSummarySerializer())
    traits = serializers.ListField(child=serializers.CharField())


class AllocationCandidatesResponseSerializer(serializers.Serializer):
    """Response shape for the allocation-candidates endpoint."""

    candidate_count = serializers.IntegerField(
        help_text="Total number of allocation candidates Placement returned."
    )
    provider_summaries = serializers.DictField(
        child=ProviderSummarySerializer(),
        help_text=(
            "Placement's per-provider summary: maps resource_provider_uuid → "
            "{resources: {CLASS: {used, capacity}, ...}, traits: [...]}."
        ),
    )


class InstancePlacementAllocationSerializer(serializers.Serializer):
    """One Placement allocation record for an instance, scoped to a single
    resource provider. Returned as a list (one entry per RP the instance
    consumes from). Audience is restricted at the view layer
    (``can_diagnose_openstack_instance``) — staff, support and service-
    provider owners only — so all fields including the resource provider
    UUID and name are unconditionally exposed here.
    """

    resource_provider_uuid = serializers.CharField()
    resource_provider_name = serializers.CharField()
    resources = serializers.DictField(child=serializers.IntegerField())


class HypervisorSerializer(structure_serializers.BasePropertySerializer):
    traits = serializers.SlugRelatedField(slug_field="name", many=True, read_only=True)

    class Meta(structure_serializers.BasePropertySerializer.Meta):
        model = models.Hypervisor
        fields = (
            "url",
            "uuid",
            "name",
            "settings",
            "backend_id",
            "hypervisor_type",
            "vcpus",
            "vcpus_used",
            "memory_mb",
            "memory_mb_used",
            "local_gb",
            "local_gb_used",
            "running_vms",
            "state",
            "status",
            "traits",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {"lookup_field": "uuid"},
        }


class HypervisorInventorySerializer(serializers.HyperlinkedModelSerializer):
    hypervisor = serializers.HyperlinkedRelatedField(
        view_name="openstack-hypervisor-detail",
        lookup_field="uuid",
        read_only=True,
    )
    hypervisor_uuid = serializers.ReadOnlyField(source="hypervisor.uuid")
    hypervisor_name = serializers.ReadOnlyField(source="hypervisor.name")
    settings = serializers.HyperlinkedRelatedField(
        source="hypervisor.settings",
        view_name="servicesettings-detail",
        lookup_field="uuid",
        read_only=True,
    )
    settings_uuid = serializers.ReadOnlyField(source="hypervisor.settings.uuid")
    effective_total = serializers.ReadOnlyField()

    class Meta:
        model = models.HypervisorInventory
        fields = (
            "url",
            "uuid",
            "hypervisor",
            "hypervisor_uuid",
            "hypervisor_name",
            "settings",
            "settings_uuid",
            "resource_class",
            "total",
            "reserved",
            "allocation_ratio",
            "used",
            "effective_total",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "openstack-hypervisor-inventory-detail",
            },
        }


class OpenStackTenantQuotaSerializer(serializers.Serializer):
    """Quotas a provider sets on an existing tenant.

    Compute and storage quotas start at 1 here, while a tenant can be ordered
    with zero limits (MarketplaceTenantCreateSerializer accepts 0).
    """

    instances = serializers.IntegerField(min_value=1, required=False)
    volumes = serializers.IntegerField(min_value=1, required=False)
    snapshots = serializers.IntegerField(min_value=1, required=False)
    ram = serializers.IntegerField(min_value=1, required=False)
    vcpu = serializers.IntegerField(min_value=1, required=False)
    storage = serializers.IntegerField(min_value=1, required=False)
    security_group_count = serializers.IntegerField(min_value=1, required=False)
    security_group_rule_count = serializers.IntegerField(min_value=1, required=False)
    # Neutron quotas: 0 means "deny all", -1 means "unlimited"
    floating_ip_count = serializers.IntegerField(min_value=-1, required=False)
    network_count = serializers.IntegerField(min_value=-1, required=False)
    subnet_count = serializers.IntegerField(min_value=-1, required=False)
    port_count = serializers.IntegerField(min_value=-1, required=False)

    def to_internal_value(self, data):
        # Accept declared fields via default path.
        result = super().to_internal_value(data)

        # Accept dynamic per-volume-type storage quota keys of the form
        # gigabytes_<volume_type_name> (e.g. gigabytes_ssd, gigabytes___DEFAULT__).
        # Cinder stores and returns these in GB (not MiB), so values are passed
        # through unchanged; no unit conversion is applied here or in push_tenant_quotas.
        errors = {}
        for key, value in data.items():
            if not is_valid_volume_type_name(key):
                continue
            if key in result:
                # Already handled by a declared field — should not happen, but guard anyway.
                continue
            try:
                coerced = int(value)
            except (TypeError, ValueError):
                errors[key] = [_("A valid integer is required.")]
                continue
            if coerced < -1:
                errors[key] = [_("Ensure this value is greater than or equal to -1.")]
                continue
            result[key] = coerced

        if errors:
            raise serializers.ValidationError(errors)

        return result


class OpenStackFixedIpSerializer(serializers.Serializer):
    ip_address = serializers.IPAddressField(
        help_text=_("IP address to assign to the port")
    )
    subnet_id = serializers.CharField(
        help_text=_("ID of the subnet in which to assign the IP address")
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        subnet_id = attrs.get("subnet_id")
        port_ip = attrs.get("ip_address")

        try:
            subnet = models.SubNet.objects.get(backend_id=subnet_id)
        except models.SubNet.DoesNotExist:
            raise serializers.ValidationError(_("Subnet with this ID does not exist."))

        ip_addr = ip_address(port_ip)

        if subnet.allocation_pools:
            in_allocation_pool = False
            for pool in subnet.allocation_pools:
                start_ip = ip_address(pool["start"])
                end_ip = ip_address(pool["end"])
                if start_ip <= ip_addr <= end_ip:
                    in_allocation_pool = True
                    break

            if not in_allocation_pool:
                logger.info(
                    "Requested IP address %s is outside the allocation pools.",
                    ip_address,
                )

        return attrs


@extend_schema_field(OpenStackFixedIpSerializer(many=True))
class OpenStackFixedIpField(serializers.JSONField):
    pass


class OpenStackFloatingIPSerializer(structure_serializers.BaseResourceActionSerializer):
    port = serializers.HyperlinkedRelatedField(
        view_name="openstack-port-detail",
        lookup_field="uuid",
        read_only=True,
    )

    port_fixed_ips = OpenStackFixedIpField(source="port.fixed_ips", read_only=True)
    router = serializers.HyperlinkedRelatedField(
        view_name="openstack-router-detail",
        lookup_field="uuid",
        queryset=models.Router.objects.all(),
        required=False,
        allow_null=True,
        write_only=True,
        help_text=_("Optional router to use for external network detection"),
    )

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.FloatingIP
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "runtime_state",
            "address",
            "backend_network_id",
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "port",
            "external_address",
            "port_fixed_ips",
            "router",
            "dns_name",
            "dns_domain",
        )
        related_paths = ("tenant",)
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "runtime_state",
                "address",
                "description",
                "name",
                "tenant",
                "backend_network_id",
                "service_settings",
                "project",
                "port",
            )
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def validate_dns_name(self, value):
        value = (value or "").strip().lower()
        if value and not _NEUTRON_DNS_LABEL.match(value):
            raise serializers.ValidationError(
                _("A DNS name is a single label of letters, digits and hyphens.")
            )
        return value

    def validate_dns_domain(self, value):
        value = (value or "").strip()
        if not value:
            return ""
        value = normalize_fqdn(value, "DNS domain")
        labels = value[:-1].split(".")
        if any(not _NEUTRON_DNS_LABEL.match(label) for label in labels) or (
            len(labels) > 1 and labels[-1].isdigit()
        ):
            raise serializers.ValidationError(
                _(
                    "A DNS domain has labels of letters, digits and hyphens, "
                    "and a top-level label that is not all digits."
                )
            )
        return value

    def validate(self, attrs):
        # Skip validation on update
        if self.instance:
            return attrs

        attrs["tenant"] = tenant = self.context["view"].get_object()
        attrs["service_settings"] = tenant.service_settings
        attrs["project"] = tenant.project

        if bool(attrs.get("dns_name")) != bool(attrs.get("dns_domain")):
            # Neutron stores either alone but publishes nothing: asking for one
            # without the other is a mistake, not a choice.
            raise serializers.ValidationError(
                {
                    "dns_domain": _(
                        "Give both dns_name and dns_domain to publish the address."
                    )
                }
            )

        router = attrs.get("router")
        if router:
            if router.tenant != tenant:
                raise serializers.ValidationError(
                    {"router": _("Router must belong to the same tenant.")}
                )
            # When supplied, the router determines which network the FIP is
            # allocated from (via detect_external_network). Apply the same
            # is_shared / RBAC predicate as set_external_gateway so a consumer
            # cannot indirectly target a provider-internal pool by picking a
            # router whose gateway was set before WAL-9987 closed that hole.
            ext_id = router.external_network_id
            if ext_id:
                if not _is_external_network_offered(
                    tenant, ext_id
                ) and not _is_external_network_visible(
                    tenant, ext_id, self.context["request"]
                ):
                    raise serializers.ValidationError(
                        {
                            "router": _(
                                "Router's external network is not available to you "
                                "for floating IP allocation."
                            )
                        }
                    )
                # Allocate from the router's network without touching the
                # tenant's: a tenant with several routers keeps one default.
                attrs["backend_network_id"] = ext_id

        _validate_floating_ip_can_be_allocated(
            tenant, external_network_id=attrs.get("backend_network_id") or None
        )

        return super().validate(attrs)


class OpenStackFloatingIPAttachSerializer(serializers.Serializer):
    port = serializers.HyperlinkedRelatedField(
        queryset=models.Port.objects.all(),
        view_name="openstack-port-detail",
        lookup_field="uuid",
        many=False,
        required=True,
    )
    fixed_ip_address = serializers.IPAddressField(
        protocol="IPv4",
        required=False,
        help_text=_(
            "IPv4 address among the port's fixed IPs to map the floating IP to. "
            "Required when the port has more than one IPv4 fixed IP; "
            "defaults to the port's only IPv4 fixed IP otherwise."
        ),
    )
    replace_existing = serializers.BooleanField(
        required=False,
        default=False,
        help_text=_(
            "If the target fixed IP already has a floating IP, detach that one "
            "first. The detached floating IP stays allocated in the tenant. "
            "If the attachment then fails, it is re-attached."
        ),
    )


class OpenStackFloatingIPDescriptionUpdateSerializer(serializers.Serializer):
    description = serializers.CharField(
        required=False, help_text=_("New floating IP description.")
    )


class BaseSecurityGroupRuleSerializer(serializers.ModelSerializer):
    remote_group_name = serializers.ReadOnlyField(source="remote_group.name")
    remote_group_uuid = serializers.UUIDField(
        read_only=True, source="remote_group.uuid"
    )

    class Meta:
        fields = (
            "ethertype",
            "direction",
            "protocol",
            "from_port",
            "to_port",
            "cidr",
            "description",
            "remote_group_name",
            "remote_group_uuid",
        )


def validate_security_group_rule(rule: dict):
    ethertype = rule.get("ethertype", EtherTypes.IPV4)
    protocol = rule.get("protocol")
    from_port = rule.get("from_port")
    to_port = rule.get("to_port")
    cidr = rule.get("cidr")
    # for managed rancher remote group is not used
    remote_group = rule.get("remote_group")

    if cidr:
        if ethertype == EtherTypes.IPV4 and not is_valid_ipv4_cidr(cidr):
            raise serializers.ValidationError(
                {
                    "cidr": _(
                        "Expected CIDR format: <0-255>.<0-255>.<0-255>.<0-255>/<0-32>"
                    )
                }
            )
        elif ethertype == EtherTypes.IPV6 and not is_valid_ipv6_cidr(cidr):
            raise serializers.ValidationError(
                {
                    "cidr": _(
                        "IPv6 addresses are represented as eight groups, separated by colons."
                    )
                }
            )

    if cidr and remote_group:
        raise serializers.ValidationError(
            _("You can specify either the remote_group_id or cidr attribute, not both.")
        )

    if to_port is None:
        raise serializers.ValidationError({"to_port": _("Empty value is not allowed.")})

    if from_port is None:
        raise serializers.ValidationError(
            {"from_port": _("Empty value is not allowed.")}
        )

    if protocol == "icmp":
        if from_port is not None and not -1 <= from_port <= 255:
            raise serializers.ValidationError(
                {
                    "from_port": _("Value should be in range [-1, 255], found %d")
                    % from_port
                }
            )
        if to_port is not None and not -1 <= to_port <= 255:
            raise serializers.ValidationError(
                {"to_port": _("Value should be in range [-1, 255], found %d") % to_port}
            )

    elif protocol in ("tcp", "udp"):
        if from_port is not None and to_port is not None:
            if from_port > to_port:
                raise serializers.ValidationError(
                    _('"from_port" should be less or equal to "to_port"')
                )
        if from_port == -1 and to_port != -1:
            raise serializers.ValidationError(
                _('"from_port" should not be -1 if "to_port" is defined.')
            )
        if from_port is not None and from_port != -1 and from_port < 1:
            raise serializers.ValidationError(
                {
                    "from_port": _("Value should be in range [1, 65535], found %d")
                    % from_port
                }
            )
        if to_port is not None and to_port != -1 and to_port < 1:
            raise serializers.ValidationError(
                {
                    "to_port": _("Value should be in range [1, 65535], found %d")
                    % to_port
                }
            )

    elif protocol == "" or _is_numeric_ip_protocol(protocol):
        # See also: https://github.com/openstack/neutron/blob/af130e79cbe5d12b7c9f9f4dcbcdc8d972bfcfd4/neutron/db/securitygroups_db.py#L500
        # Neutron rejects port_range_min/max for protocols other than tcp/udp/icmp.

        if from_port != -1:
            raise serializers.ValidationError(
                {
                    "from_port": _(
                        "Port range is not supported if protocol is not specified "
                        "or is not tcp/udp/icmp."
                    )
                }
            )

        if to_port != -1:
            raise serializers.ValidationError(
                {
                    "to_port": _(
                        "Port range is not supported if protocol is not specified "
                        "or is not tcp/udp/icmp."
                    )
                }
            )

    else:
        raise serializers.ValidationError(
            {
                "protocol": _(
                    "Value should be one of (tcp, udp, icmp) or an IANA protocol "
                    "number 0-255, found %s"
                )
                % protocol
            }
        )


def _is_numeric_ip_protocol(value) -> bool:
    return isinstance(value, str) and value.isdigit() and 0 <= int(value) <= 255


class OpenStackSecurityGroupRuleSerializer(
    BaseSecurityGroupRuleSerializer, serializers.HyperlinkedModelSerializer
):
    class Meta(BaseSecurityGroupRuleSerializer.Meta):
        model = models.SecurityGroupRule
        fields = BaseSecurityGroupRuleSerializer.Meta.fields + ("id", "remote_group")
        extra_kwargs = dict(
            remote_group={"lookup_field": "uuid", "view_name": "openstack-sgp-detail"},
        )

    def validate(self, rule):
        validate_security_group_rule(self.to_representation(rule))
        return rule


class OpenStackSecurityGroupRuleCreateSerializer(OpenStackSecurityGroupRuleSerializer):
    """Create rules on security group creation"""

    def to_internal_value(self, data):
        if "id" in data:
            raise serializers.ValidationError(
                _("Cannot add existed rule with id %s to new security group")
                % data["id"]
            )
        internal_data = super(
            OpenStackSecurityGroupRuleSerializer, self
        ).to_internal_value(data)
        return models.SecurityGroupRule(**internal_data)


class OpenStackSecurityGroupRuleUpdateSerializer(OpenStackSecurityGroupRuleSerializer):
    class Meta(OpenStackSecurityGroupRuleSerializer.Meta):
        extra_kwargs = {
            **OpenStackSecurityGroupRuleSerializer.Meta.extra_kwargs,
            "direction": {"default": SecurityGroupRuleDirections.INGRESS},
            "ethertype": {"default": EtherTypes.IPV4},
        }

    def to_internal_value(self, data):
        """Create new rule if id is not specified, update exist rule if id is specified"""
        security_group = self.context["view"].get_object()
        internal_data = super(
            OpenStackSecurityGroupRuleSerializer, self
        ).to_internal_value(data)
        if "id" not in data:
            return models.SecurityGroupRule(
                security_group=security_group, **internal_data
            )
        rule_id = data.pop("id")
        try:
            rule = security_group.rules.select_related("remote_group").get(id=rule_id)
        except models.SecurityGroupRule.DoesNotExist:
            raise serializers.ValidationError(
                {"id": _("Security group does not have rule with id %s.") % rule_id}
            )
        for key, value in internal_data.items():
            setattr(rule, key, value)
        return rule


def validate_duplicate_security_group_rules(rules):
    values = rules.values_list(
        "ethertype",
        "direction",
        "protocol",
        "from_port",
        "to_port",
        "cidr",
        "remote_group",
    )
    if len(set(values)) != len(values):
        raise serializers.ValidationError(
            _("Duplicate security group rules are not allowed.")
        )


class OpenStackSecurityGroupRuleListUpdateSerializer(serializers.ListSerializer):
    child = OpenStackSecurityGroupRuleUpdateSerializer()

    @transaction.atomic()
    def save(self, **kwargs):
        security_group = self.context["view"].get_object()
        old_rules_count = security_group.rules.count()
        rules = self.validated_data
        security_group.rules.exclude(id__in=[r.id for r in rules if r.id]).delete()
        for rule in rules:
            rule.save()
        validate_duplicate_security_group_rules(security_group.rules)
        security_group.change_backend_quotas_usage_on_rules_update(
            old_rules_count, validate=True
        )
        return rules


class OpenStackSecurityGroupSerializer(
    structure_serializers.BaseResourceActionSerializer
):
    rules = OpenStackSecurityGroupRuleCreateSerializer(many=True)
    instance_count = serializers.SerializerMethodField(
        help_text=_(
            "Number of instances the security group is attached to. "
            "It is annotated by the security group endpoints only, so it is "
            "null when the group is rendered as a nested object."
        )
    )

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.SecurityGroup
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "rules",
            "instance_count",
        )
        related_paths = ("tenant",)
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + ("service_settings", "project")
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "openstack-sgp-detail"},
            "tenant": {
                "lookup_field": "uuid",
                "view_name": "openstack-tenant-detail",
                "read_only": True,
            },
        }

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_instance_count(self, security_group: models.SecurityGroup) -> int | None:
        return getattr(security_group, "instance_count", None)

    def validate_rules(self, value):
        for rule in value:
            if rule.id is not None:
                raise serializers.ValidationError(
                    _("Cannot add existing rule with id %s to new security group")
                    % rule.id
                )
            rule.full_clean(exclude=["security_group"])
        return value

    def validate_name(self, value):
        if value == "default":
            raise serializers.ValidationError(
                _("Default security group is managed by OpenStack itself.")
            )
        return value

    def validate(self, attrs):
        tenant = self.context["view"].get_object()
        name = attrs["name"]

        if tenant.security_groups.filter(name=name):
            raise serializers.ValidationError(
                _("Security group name should be unique.")
            )

        attrs["tenant"] = tenant
        attrs["service_settings"] = tenant.service_settings
        attrs["project"] = tenant.project
        return super().validate(attrs)

    def create(self, validated_data):
        rules = validated_data.pop("rules", [])
        with transaction.atomic():
            # quota usage has to be increased only after rules creation,
            # so we cannot execute BaseResourceSerializer create method.
            security_group = super(
                structure_serializers.BaseResourceSerializer, self
            ).create(validated_data)
            for rule in rules:
                security_group.rules.add(rule, bulk=False)
            validate_duplicate_security_group_rules(security_group.rules)
            security_group.increase_backend_quotas_usage(validate=True)
        return security_group


class OpenStackSecurityGroupUpdateSerializer(serializers.ModelSerializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.SecurityGroup  # ty: ignore[incompatible-mutable-override]

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.SecurityGroup
        fields = ("name", "description")

    def validate_name(self, name):
        if name:
            if name == "default":
                raise serializers.ValidationError(
                    _("Default security group is managed by OpenStack itself.")
                )

            if self.instance.tenant.security_groups.filter(name=name).exclude(
                pk=self.instance.pk
            ):
                raise serializers.ValidationError(
                    _("Security group name should be unique.")
                )
        return name


class OpenStackSecurityGroupRuleUpdateByNameSerializer(
    OpenStackSecurityGroupRuleSerializer
):
    remote_group = serializers.HyperlinkedRelatedField(
        lookup_field="uuid",
        view_name="openstack-sgp-detail",
        required=False,
        queryset=models.SecurityGroup.objects.all(),
    )
    remote_group_name = serializers.CharField(write_only=True, required=False)

    class Meta(OpenStackSecurityGroupRuleSerializer.Meta):
        fields = OpenStackSecurityGroupRuleSerializer.Meta.fields + (
            "remote_group_name",
        )


class TenantSecurityGroupUpdateSerializer(serializers.ModelSerializer):
    uuid = serializers.UUIDField(required=False)
    rules = OpenStackSecurityGroupRuleUpdateByNameSerializer(many=True, required=False)

    class Meta:
        model = models.SecurityGroup
        fields = ("uuid", "name", "description", "rules")

    def validate_name(self, value):
        if value == "default":
            raise serializers.ValidationError(
                _("Default security group is managed by OpenStack itself.")
            )
        return value


class TenantPushSecurityGroupsSerializer(serializers.ListSerializer):
    child = TenantSecurityGroupUpdateSerializer()

    def validate(self, data):
        names = [sg["name"] for sg in data]
        if len(names) != len(set(names)):
            raise serializers.ValidationError(
                {"security_groups": _("Security group names must be unique.")}
            )

        tenant = cast(models.Tenant, self.instance)
        for sg_data in data:
            if "uuid" in sg_data:
                if not tenant.security_groups.filter(uuid=sg_data["uuid"]).exists():
                    raise serializers.ValidationError(
                        _("Security group with UUID %s does not belong to the tenant.")
                        % sg_data["uuid"]
                    )
            if tenant.security_groups.filter(name=sg_data["name"]).exclude(
                uuid=sg_data.get("uuid")
            ):
                raise serializers.ValidationError(
                    {"name": _("Security group with this name already exists.")}
                )

        return data

    @transaction.atomic
    def save(self, **kwargs):
        tenant = cast(models.Tenant, self.instance)
        validated_data = self.validated_data

        # Maps for quick lookups
        existing_sgs_by_uuid = {sg.uuid.hex: sg for sg in tenant.security_groups.all()}
        sg_payload_by_uuid = {d["uuid"].hex: d for d in validated_data if "uuid" in d}

        # 1. Delete SGs from DB not in payload
        uuids_to_delete = set(existing_sgs_by_uuid.keys()) - set(
            sg_payload_by_uuid.keys()
        )
        tenant.security_groups.filter(uuid__in=uuids_to_delete).delete()

        # 2. First pass: Create/update SGs to ensure they all exist in DB before processing rules
        sgs_in_payload_by_name: dict[str, models.SecurityGroup] = {}
        for sg_data in validated_data:
            sg_uuid = sg_data.get("uuid")
            if sg_uuid:
                sg = existing_sgs_by_uuid[sg_uuid.hex]
                sg.name = sg_data["name"]
                sg.description = sg_data.get("description", "")
                sg.save()
            else:
                sg = models.SecurityGroup.objects.create(
                    tenant=tenant,
                    project=tenant.project,
                    service_settings=tenant.service_settings,
                    name=sg_data["name"],
                    description=sg_data.get("description", ""),
                )
            sgs_in_payload_by_name[sg.name] = sg

        # 3. Second pass: update rules now that all groups exist
        for sg_data in validated_data:
            sg = sgs_in_payload_by_name[sg_data["name"]]
            rules_data = sg_data.get("rules", [])

            sg.rules.all().delete()
            for rule_data in rules_data:
                remote_group_name = rule_data.pop("remote_group_name", None)
                if remote_group_name:
                    if remote_group_name in sgs_in_payload_by_name:
                        rule_data["remote_group"] = sgs_in_payload_by_name[
                            remote_group_name
                        ]
                    else:
                        try:
                            remote_sg = tenant.security_groups.get(
                                name=remote_group_name
                            )
                            rule_data["remote_group"] = remote_sg
                        except models.SecurityGroup.DoesNotExist:
                            pass  # Let it fail on DB level if remote group is not found

                models.SecurityGroupRule.objects.create(security_group=sg, **rule_data)

        return tenant.security_groups.all()


class OpenStackNestedInstanceSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Instance
        fields = ("backend_id", "name", "uuid")


class OpenStackServerGroupSerializer(
    structure_serializers.BaseResourceActionSerializer
):
    class Meta:
        model = models.ServerGroup
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "policy",
            "display_name",
            "name",
            "instances",
        )
        related_paths = ("tenant",)
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + ("service_settings", "project")
        )

        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "openstack-server-group-detail",
            },
            "tenant": {
                "lookup_field": "uuid",
                "view_name": "openstack-tenant-detail",
                "read_only": True,
            },
            "policy": {
                "help_text": _(
                    "affinity — all instances are placed on the same hypervisor. "
                    "anti-affinity — all instances are placed on different hypervisors. "
                    "soft-affinity — instances are placed on the same hypervisor if possible, but not enforced. "
                    "soft-anti-affinity — instances are placed on different hypervisors if possible, but not enforced."
                ),
            },
        }

    display_name = serializers.SerializerMethodField()
    instances = serializers.SerializerMethodField()

    def get_display_name(self, server_group) -> str:
        return f"Name: {server_group.name}, Policy: {server_group.policy}"

    @extend_schema_field(OpenStackNestedInstanceSerializer(many=True))
    def get_instances(self, server_group):
        filtered_instances = (
            models.Instance.objects.filter(
                server_group__backend_id=server_group.backend_id
            )
            .values("backend_id", "name", "uuid")
            .order_by("name")
        )
        return filtered_instances

    def validate(self, attrs):
        tenant = self.context["view"].get_object()
        name = attrs["name"]

        if tenant.server_groups.filter(name=name):
            raise serializers.ValidationError("Server group name should be unique.")

        attrs["tenant"] = tenant
        attrs["service_settings"] = tenant.service_settings
        attrs["project"] = tenant.project
        return super().validate(attrs)


_DNS_LABEL = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)$")
# Neutron's dns_name and dns_domain labels: no underscore, unlike record
# names (_acme-challenge, DKIM, SRV), which Designate accepts.
_NEUTRON_DNS_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def normalize_fqdn(
    value: str, field_label: str = "name", wildcard: bool = False
) -> str:
    """A domain name as Designate stores it: lower case with a trailing dot.

    The dot is added when missing, which is what a user typing
    ``example.org`` means; Designate itself would refuse the name. With
    ``wildcard``, the leftmost label may be ``*``, as in ``*.apps.example.org``.
    """
    name = (value or "").strip().lower()
    if name and not name.endswith("."):
        name += "."
    labels = name[:-1].split(".") if name else []
    if wildcard and len(labels) > 1 and labels[0] == "*":
        labels = labels[1:]
    if (
        not labels
        or len(name) > 254
        or any(not _DNS_LABEL.match(label) for label in labels)
    ):
        raise serializers.ValidationError(
            _("%(value)s is not a valid %(label)s.")
            % {"value": value, "label": field_label}
        )
    return name


def _validate_dns_records(record_type: str, records: list[str]) -> list[str]:
    if not records:
        raise serializers.ValidationError(
            {"records": _("At least one record is required.")}
        )
    # A name with a CNAME has no other data (RFC 1034), so Designate refuses
    # a second target.
    if record_type == enums.DnsRecordTypes.CNAME and len(records) > 1:
        raise serializers.ValidationError(
            {"records": _("A CNAME record has exactly one target.")}
        )
    cleaned = []
    for record in records:
        record = record.strip()
        if record_type in (enums.DnsRecordTypes.A, enums.DnsRecordTypes.AAAA):
            version = 4 if record_type == enums.DnsRecordTypes.A else 6
            try:
                valid = ip_address(record).version == version
            except ValueError:
                valid = False
            if not valid:
                raise serializers.ValidationError(
                    {
                        "records": _("%(record)s is not an IPv%(version)s address.")
                        % {"record": record, "version": version}
                    }
                )
        elif record_type in (
            enums.DnsRecordTypes.CNAME,
            enums.DnsRecordTypes.NS,
            enums.DnsRecordTypes.PTR,
        ):
            record = normalize_fqdn(record, "domain name")
        cleaned.append(record)
    return cleaned


class OpenStackDnsZoneShareSerializer(serializers.ModelSerializer):
    target_tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        read_only=True,
        allow_null=True,
    )
    target_tenant_uuid = serializers.UUIDField(
        source="target_tenant.uuid", read_only=True, allow_null=True
    )
    target_tenant_name = serializers.CharField(
        source="target_tenant.name", read_only=True, allow_null=True
    )

    class Meta:
        model = models.DnsZoneShare
        fields = (
            "uuid",
            "target_project_id",
            "target_tenant",
            "target_tenant_uuid",
            "target_tenant_name",
            "created",
        )
        read_only_fields = fields


class DnsZoneShareActionSerializer(serializers.Serializer):
    target_tenant = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Tenant.objects.all(),
        help_text=_("UUID of the tenant to share the zone with, on the same cloud"),
    )

    def validate_target_tenant(self, target_tenant):
        zone: models.DnsZone = self.context["view"].get_object()
        user = self.context["request"].user
        # Sharing names the target tenant: only one the user can see.
        if not filter_queryset_for_user(
            models.Tenant.objects.filter(pk=target_tenant.pk), user
        ).exists():
            raise serializers.ValidationError(_("Tenant not found."))
        if target_tenant.service_settings_id != zone.service_settings_id:
            raise serializers.ValidationError(
                _("A zone can be shared only with a tenant of the same cloud.")
            )
        if target_tenant.pk == zone.tenant_id:
            raise serializers.ValidationError(_("The zone already belongs to it."))
        if not target_tenant.backend_id:
            raise serializers.ValidationError(_("The tenant is not created yet."))
        return target_tenant


class DnsZoneShareCreateSerializer(DnsZoneShareActionSerializer):
    def validate_target_tenant(self, target_tenant):
        target_tenant = super().validate_target_tenant(target_tenant)
        zone: models.DnsZone = self.context["view"].get_object()
        if zone.shares.filter(target_project_id=target_tenant.backend_id).exists():
            raise serializers.ValidationError(
                _("The zone is already shared with this tenant.")
            )
        return target_tenant


class DnsZoneShareDeleteSerializer(serializers.Serializer):
    share = serializers.UUIDField(
        help_text=_(
            "UUID of the share to remove, from the zone's shares; also a share "
            "with a project Waldur does not know."
        )
    )

    def validate_share(self, value) -> models.DnsZoneShare:
        zone: models.DnsZone = self.context["view"].get_object()
        share = zone.shares.filter(uuid=value).select_related("target_tenant").first()
        if share is None:
            raise serializers.ValidationError(_("The zone has no such share."))
        return share


class OpenStackDnsZoneSerializer(structure_serializers.BaseResourceActionSerializer):
    recordset_count = serializers.SerializerMethodField()
    is_owned = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether the tenant owns the zone. A zone shared with the tenant by "
            "another project takes recordsets but cannot be changed or deleted."
        ),
    )
    shares = OpenStackDnsZoneShareSerializer(many=True, read_only=True)

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.DnsZone
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "email",
            "ttl",
            "zone_type",
            "serial",
            "backend_status",
            "recordset_count",
            "is_owned",
            "is_shared",
            "owner_project_id",
            "shares",
        )
        related_paths = ("tenant",)
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "tenant",
                "service_settings",
                "project",
                "zone_type",
                "serial",
                "backend_status",
                "is_shared",
                "owner_project_id",
            )
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            name={
                "help_text": _(
                    "Fully qualified domain name of the zone, such as "
                    "apps.example.org. The trailing dot is added when missing."
                )
            },
            email={"help_text": _("Contact address, published in the SOA record")},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def get_fields(self):
        fields = super().get_fields()
        # A zone's name is what Designate knows it by: it cannot be renamed.
        if self.instance is not None and "name" in fields:
            fields["name"].read_only = True
        return fields

    def get_recordset_count(self, zone) -> int:
        # Annotated by the view's queryset; counted for a zone just created.
        count = getattr(zone, "recordset_count", None)
        if count is None:
            count = zone.recordsets.count() if zone.pk else 0
        return count

    def validate_name(self, value):
        return normalize_fqdn(value, "zone name")

    def validate_email(self, value):
        if not value:
            raise serializers.ValidationError(
                _("A primary zone needs a contact email address.")
            )
        return value

    def validate_ttl(self, value):
        # Designate keeps a TTL for every zone and cannot clear it: accepted,
        # a cleared TTL would be silently ignored.
        if value is None and self.instance is not None:
            raise serializers.ValidationError(
                _("A zone always has a TTL. Give the new value in seconds.")
            )
        return value

    def validate(self, attrs):
        if self.instance is not None:
            return super().validate(attrs)
        tenant = self.context["view"].get_object()
        if not attrs.get("email"):
            raise serializers.ValidationError(
                {"email": _("A primary zone needs a contact email address.")}
            )
        if tenant.dns_zones.filter(name=attrs["name"]).exists():
            raise serializers.ValidationError(
                {"name": _("This tenant already has a zone with this name.")}
            )
        attrs["tenant"] = tenant
        attrs["service_settings"] = tenant.service_settings
        attrs["project"] = tenant.project
        return super().validate(attrs)


class OpenStackDnsRecordSetSerializer(
    structure_serializers.BaseResourceActionSerializer
):
    zone = serializers.HyperlinkedRelatedField(
        view_name="openstack-dns-zone-detail",
        lookup_field="uuid",
        read_only=True,
    )
    zone_name = serializers.ReadOnlyField(source="zone.name")
    zone_uuid = serializers.ReadOnlyField(source="zone.uuid")
    records = serializers.ListField(
        child=serializers.CharField(max_length=4096),
        allow_empty=False,
        help_text=_(
            "Record data, one entry per record: addresses for A and AAAA, "
            "a name for CNAME, quoted text for TXT."
        ),
    )
    is_managed = serializers.BooleanField(
        read_only=True,
        help_text=_("SOA and apex NS recordsets belong to Designate and are read only"),
    )
    is_editable = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether the tenant may change the recordset: not Designate's own, "
            "and in a zone shared with the tenant one the tenant created."
        ),
    )

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.DnsRecordSet
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "zone",
            "zone_name",
            "zone_uuid",
            "record_type",
            "records",
            "ttl",
            "backend_status",
            "is_managed",
            "is_editable",
            "owner_project_id",
        )
        related_paths = ("tenant",)
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "tenant",
                "service_settings",
                "project",
                "backend_status",
                "owner_project_id",
            )
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            name={
                "help_text": _(
                    "Name within the zone: a fully qualified name, a name "
                    "relative to the zone such as www, or @ for the zone itself."
                )
            },
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def get_fields(self):
        fields = super().get_fields()
        # Name and type identify the recordset in Designate; to change them,
        # create another.
        if self.instance is not None:
            for name in ("name", "record_type"):
                if name in fields:
                    fields[name].read_only = True
        return fields

    def _zone(self) -> models.DnsZone:
        if self.instance is not None:
            return self.instance.zone
        return self.context["view"].get_object()

    def validate_name(self, value):
        zone = self._zone()
        value = (value or "").strip().lower()
        if value in ("@", zone.name, zone.name.rstrip(".")):
            return zone.name
        # Without a trailing dot a name is relative to the zone, unless it
        # already ends in the zone's name: www.apps.example.org in the zone
        # apps.example.org. means that name, not one inside it twice over.
        if not value.endswith(".") and not value.endswith("." + zone.name[:-1]):
            value = f"{value}.{zone.name}"
        name = normalize_fqdn(value, wildcard=True)
        if not name.endswith("." + zone.name):
            raise serializers.ValidationError(
                _("The name must be inside the zone %(zone)s.") % {"zone": zone.name}
            )
        return name

    def validate_record_type(self, value):
        if value == enums.DnsRecordTypes.SOA:
            raise serializers.ValidationError(
                _("Designate keeps the zone's SOA record itself.")
            )
        return value

    def validate(self, attrs):
        if self.instance is not None:
            if not self.instance.is_editable:
                raise serializers.ValidationError(
                    _("This recordset cannot be changed by this tenant.")
                )
            if "records" in attrs:
                attrs["records"] = _validate_dns_records(
                    self.instance.record_type, attrs["records"]
                )
            return super().validate(attrs)

        zone = self._zone()
        record_type = attrs["record_type"]
        name = attrs["name"]
        if record_type == enums.DnsRecordTypes.NS and name == zone.name:
            raise serializers.ValidationError(
                {"name": _("Designate keeps the zone's apex NS records itself.")}
            )
        if record_type == enums.DnsRecordTypes.CNAME and name == zone.name:
            raise serializers.ValidationError(
                {"name": _("A CNAME cannot be placed at the zone's apex.")}
            )
        attrs["records"] = _validate_dns_records(record_type, attrs["records"])
        siblings = zone.recordsets.filter(name=name)
        if siblings.filter(record_type=record_type).exists():
            raise serializers.ValidationError(
                {
                    "name": _(
                        "The zone already has a %(type)s recordset for this name."
                    )
                    % {"type": record_type}
                }
            )
        if (
            record_type == enums.DnsRecordTypes.CNAME and siblings.exists()
        ) or siblings.filter(record_type=enums.DnsRecordTypes.CNAME).exists():
            raise serializers.ValidationError(
                {"name": _("A CNAME cannot share its name with other records.")}
            )
        attrs["zone"] = zone
        attrs["tenant"] = zone.tenant
        attrs["service_settings"] = zone.service_settings
        attrs["project"] = zone.project
        return super().validate(attrs)


ALLOWED_PRIVATE_NETWORKS = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)


def validate_private_cidr(value, enforced_prefixlen=None):
    try:
        network = IPv4Network(value, strict=True)
    except (AddressValueError, NetmaskValueError, ValueError):
        raise ValidationError(
            message=_("Enter a valid IPv4 address."),
            code="invalid",
        )

    if enforced_prefixlen and network.prefixlen != enforced_prefixlen:
        raise ValidationError(
            message=_("Network mask length should be equal to %s.")
            % enforced_prefixlen,
            code="invalid",
        )

    if not any(network.subnet_of(net) for net in ALLOWED_PRIVATE_NETWORKS):
        raise ValidationError(
            message=_("A private network CIDR is expected."),
            code="invalid",
        )

    return network.with_prefixlen


def validate_private_subnet_cidr(value):
    return validate_private_cidr(value, 24)


def parse_subnet_cidr(value):
    """The network a subnet CIDR names, in either family.

    Neutron requires the prefix length to be written out, so an address without
    one -- which ``ip_network`` would read as a /32 or /128 -- is refused here
    instead of by Neutron after the subnet was already created. Host bits are
    tolerated, as Neutron tolerates them.
    """
    message = _(
        "Enter a network address in CIDR format with a prefix length, "
        "e.g. 192.168.42.0/24 or 2001:db8::/64."
    )
    if not isinstance(value, str) or "/" not in value:
        raise serializers.ValidationError(message)
    try:
        return ip_network(value, strict=False)
    except ValueError:
        raise serializers.ValidationError(message)


def validate_default_subnet_cidr(value):
    """The CIDR of the subnet a new tenant gets by default.

    An order cannot carry IPv6 address modes, so an IPv6 default subnet uses
    SLAAC, which Neutron only allows on a /64.
    """
    network = parse_subnet_cidr(value)
    if network.version == 6 and network.prefixlen != 64:
        raise serializers.ValidationError(
            _(
                "An IPv6 default subnet uses SLAAC, which needs a /64 prefix, "
                "because instances build their address from it."
            )
        )
    return value


class OpenStackTenantSecurityGroupSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    rules = OpenStackSecurityGroupRuleCreateSerializer(many=True, required=False)

    def validate_name(self, value):
        if value == "default":
            raise serializers.ValidationError(
                _("Default security group is managed by OpenStack itself.")
            )
        return value


class OpenStackTenantSerializer(structure_serializers.BaseResourceSerializer):
    quotas = QuotaSerializer(many=True, read_only=True)
    subnet_cidr = serializers.CharField(
        default="192.168.42.0/24",
        initial="192.168.42.0/24",
        write_only=True,
    )
    security_groups = OpenStackTenantSecurityGroupSerializer(
        many=True,
        required=False,
        write_only=True,
    )
    skip_creation_of_default_subnet = serializers.BooleanField(
        default=False,
        write_only=True,
    )
    # No default here: a PUT that leaves the field out would store it.
    skip_creation_of_default_router = serializers.BooleanField(required=False)

    external_network_ref_uuid = serializers.ReadOnlyField(
        source="external_network_ref.uuid",
        default=None,
    )
    external_network_ref_name = serializers.ReadOnlyField(
        source="external_network_ref.name",
        default="",
    )
    default_external_network_id = serializers.SerializerMethodField(
        help_text=_(
            "Backend ID of the provider's default external network for the "
            "tenant's organization on this cloud: the organization's own "
            "default, else the cloud's. A router uplink on this network is "
            "used for automatic floating IPs even when it is not shared."
        )
    )
    default_external_network_source = serializers.SerializerMethodField(
        help_text=_(
            "Where default_external_network_id comes from: 'organization' "
            "(the organization's own default on this cloud), 'cloud' (the "
            "cloud's default) or null when neither is set."
        )
    )

    def _designated_external_network(self, tenant):
        # Asked twice per tenant and the same for every tenant of one
        # organization on one cloud, so a list resolves it once per pair.
        cache = self.__dict__.setdefault("_designated_external_networks", {})
        key = (tenant.service_settings_id, tenant.project.customer_id)
        if key not in cache:
            cache[key] = get_designated_external_network(tenant)
        return cache[key]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_default_external_network_id(self, tenant):
        return self._designated_external_network(tenant)[0] or None

    @extend_schema_field(
        serializers.ChoiceField(choices=["organization", "cloud"], allow_null=True)
    )
    def get_default_external_network_source(self, tenant):
        return self._designated_external_network(tenant)[1]

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Tenant
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "availability_zone",
            "internal_network_id",
            "external_network_id",
            "external_network_ref_uuid",
            "external_network_ref_name",
            "default_external_network_id",
            "default_external_network_source",
            "user_username",
            "user_password",
            "quotas",
            "subnet_cidr",
            "default_volume_type_name",
            "security_groups",
            "skip_creation_of_default_subnet",
            "skip_creation_of_default_router",
            "is_managed",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "is_managed",
                "internal_network_id",
                "external_network_id",
                "external_network_ref_uuid",
                "external_network_ref_name",
            )
        )
        protected_fields = (
            structure_serializers.BaseResourceSerializer.Meta.protected_fields
            + (
                "user_username",
                "subnet_cidr",
                "user_password",
                "security_groups",
            )
        )
        extra_kwargs = dict(
            name={"max_length": 64},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        if not settings.WALDUR_OPENSTACK["TENANT_CREDENTIALS_VISIBLE"]:
            for field in ("user_username", "user_password", "access_url"):
                if field in fields:
                    del fields[field]

        return fields

    def validate_subnet_cidr(self, value):
        # A marketplace order is validated by this serializer too, so a CIDR
        # Neutron would refuse is rejected when the order is placed instead
        # of leaving an ERRED order and a half-created tenant behind.
        return validate_default_subnet_cidr(value)

    def validate_security_groups_configuration(self, attrs):
        security_groups = attrs.get("security_groups")
        if security_groups:
            names = [sg["name"] for sg in security_groups]
            if len(names) != len(set(names)):
                raise serializers.ValidationError(
                    {
                        "security_groups": _(
                            "Security group names must be unique within the request."
                        )
                    }
                )
            return

        plugin_settings = getattr(settings, "WALDUR_OPENSTACK", {})
        config_groups = plugin_settings.get("DEFAULT_SECURITY_GROUPS", [])
        for group in config_groups:
            sg_name = group.get("name")
            if sg_name in (None, ""):
                raise serializers.ValidationError(
                    _(
                        'Skipping misconfigured security group: parameter "name" not found or is empty.'
                    )
                )

            rules = group.get("rules")
            if type(rules) not in (list, tuple):
                raise serializers.ValidationError(
                    _(
                        'Skipping misconfigured security group: parameter "rules" should be list or tuple.'
                    )
                )

    def _get_neighbour_tenants(self, service_settings):
        domain = service_settings.domain
        backend_url = service_settings.backend_url
        tenants = models.Tenant.objects.filter(
            service_settings__backend_url=backend_url
        )
        if domain in (None, "", "default"):
            tenants = tenants.filter(
                Q(service_settings__domain="")
                | Q(service_settings__domain__isnull=True)
                | Q(service_settings__domain__iexact="default")
            )
        else:
            tenants = tenants.filter(service_settings__domain=domain)
        return tenants

    def _validate_tenant_name(self, service_settings, tenant_name):
        neighbour_tenants = self._get_neighbour_tenants(service_settings)
        existing_tenant_names = [
            service_settings.options.get("tenant_name", "admin")
        ] + list(neighbour_tenants.values_list("name", flat=True))
        if tenant_name in existing_tenant_names:
            raise serializers.ValidationError(
                {
                    "name": _(
                        'Name "%s" is already registered. Please choose another one.'
                        % tenant_name
                    ),
                }
            )

    def _validate_username(self, service_settings, username):
        neighbour_tenants = self._get_neighbour_tenants(service_settings)
        existing_usernames = [service_settings.username] + list(
            neighbour_tenants.values_list("user_username", flat=True)
        )
        if username in existing_usernames:
            raise serializers.ValidationError(
                {
                    "user_username": _(
                        'Name "%s" is already registered. Please choose another one.'
                    )
                    % username
                }
            )

        blacklisted_usernames = service_settings.options.get(
            "blacklisted_usernames",
            settings.WALDUR_OPENSTACK["DEFAULT_BLACKLISTED_USERNAMES"],
        )
        if username in blacklisted_usernames:
            raise serializers.ValidationError(
                {
                    "user_username": _(
                        'Name "%s" cannot be used as tenant user username.'
                    )
                    % username
                }
            )

    def validate(self, attrs):
        attrs = super().validate(attrs)

        self.validate_security_groups_configuration(attrs)

        if self.instance is not None:
            service_settings = self.instance.service_settings
        else:
            service_settings = attrs["service_settings"]

        # validate tenant name
        if self.instance is not None and attrs.get("name"):
            if self.instance.name != attrs["name"]:
                self._validate_tenant_name(service_settings, attrs["name"])
        elif attrs.get("name"):
            self._validate_tenant_name(service_settings, attrs["name"])

        # username generation/validation
        if (
            self.instance is not None
            or not settings.WALDUR_OPENSTACK["TENANT_CREDENTIALS_VISIBLE"]
        ):
            return attrs
        else:
            if not attrs.get("user_username"):
                attrs["user_username"] = models.Tenant.generate_username(attrs["name"])

            self._validate_username(service_settings, attrs.get("user_username"))

        return attrs

    def create(self, validated_data):
        service_settings: structure_models.ServiceSettings = validated_data[
            "service_settings"
        ]
        # get availability zone from service settings if it is not defined
        if not validated_data.get("availability_zone"):
            validated_data["availability_zone"] = (
                service_settings.get_option("availability_zone") or ""
            )
        # init tenant user username(if not defined) and password
        slugified_name = slugify(validated_data["name"])[:25]
        if not validated_data.get("user_username"):
            validated_data["user_username"] = models.Tenant.generate_username(
                validated_data["name"]
            )
        validated_data["user_password"] = core_utils.pwgen()

        subnet_cidr = validated_data.pop("subnet_cidr")
        security_groups_data = validated_data.pop("security_groups", None)

        # if MTU was passed
        mtu = validated_data.get("mtu")
        with transaction.atomic():
            tenant: models.Tenant = super().create(validated_data)
            if not validated_data.get("skip_creation_of_default_subnet"):
                network = models.Network.objects.create(
                    name=slugified_name + "-int-net",
                    description=_("Internal network for tenant %s") % tenant.name,
                    tenant=tenant,
                    service_settings=tenant.service_settings,
                    project=tenant.project,
                    mtu=mtu,
                )
                ip_version = ip_network(subnet_cidr, strict=False).version
                ipv6_mode = models.SubNet.Ipv6Modes.SLAAC if ip_version == 6 else None
                models.SubNet.objects.create(
                    name=slugified_name + "-sub-net",
                    description=_("SubNet for tenant %s internal network")
                    % tenant.name,
                    network=network,
                    tenant=tenant,
                    service_settings=tenant.service_settings,
                    project=tenant.project,
                    cidr=subnet_cidr,
                    ip_version=ip_version,
                    ipv6_ra_mode=ipv6_mode,
                    ipv6_address_mode=ipv6_mode,
                    # Neutron rejects a nameserver of the other family, and the
                    # defaults are usually IPv4 resolvers.
                    dns_nameservers=[
                        nameserver
                        for nameserver in service_settings.options.get(
                            "dns_nameservers", []
                        )
                        if _ip_version_of(nameserver) == ip_version
                    ],
                )
            self.create_default_security_groups(tenant, security_groups_data)

        return tenant

    def create_default_security_groups(
        self, tenant: models.Tenant, security_groups_data: dict | None = None
    ):
        if security_groups_data is not None:
            for group_data in security_groups_data:
                rules: list[models.SecurityGroupRule] = group_data.pop("rules", [])
                sg = models.SecurityGroup.objects.create(
                    service_settings=tenant.service_settings,
                    project=tenant.project,
                    tenant=tenant,
                    **group_data,
                )
                for rule in rules:
                    rule.security_group = sg
                    rule.save()
            return

        plugin_settings = getattr(settings, "WALDUR_OPENSTACK", {})
        config_groups = copy.deepcopy(
            plugin_settings.get("DEFAULT_SECURITY_GROUPS", [])
        )
        # IPv6 is not opened by default in a tenant that has no IPv6 network.
        # Groups sent in the request are created as given, above.
        has_ipv6 = tenant_has_ipv6(tenant)

        for group in config_groups:
            sg_name = group.get("name")
            sg_description = group.get("description", None)
            sg = models.SecurityGroup.objects.get_or_create(
                service_settings=tenant.service_settings,
                project=tenant.project,
                tenant=tenant,
                description=sg_description,
                name=sg_name,
            )[0]

            for rule in group.get("rules"):
                if rule.get("ethertype") == EtherTypes.IPV6 and not has_ipv6:
                    continue
                if "icmp_type" in rule:
                    rule["from_port"] = rule.pop("icmp_type")
                if "icmp_code" in rule:
                    rule["to_port"] = rule.pop("icmp_code")

                try:
                    rule = models.SecurityGroupRule(security_group=sg, **rule)
                    rule.full_clean()
                except serializers.ValidationError as e:
                    logger.error(
                        f"Failed to create rule for security group {sg_name}: {e}."
                    )
                else:
                    rule.save()


class OpenStackSubNetAllocationPoolSerializer(serializers.Serializer):
    start = serializers.IPAddressField()
    end = serializers.IPAddressField()


@extend_schema_field(OpenStackSubNetAllocationPoolSerializer(many=True))
class OpenStackSubNetAllocationPoolField(serializers.JSONField):
    pass


class OpenStackNestedSubNetSerializer(serializers.ModelSerializer):
    allocation_pools = OpenStackSubNetAllocationPoolField(read_only=True)
    ipv6_ra_mode = serializers.ChoiceField(
        choices=models.SubNet.Ipv6Modes.choices, read_only=True, allow_null=True
    )
    ipv6_address_mode = serializers.ChoiceField(
        choices=models.SubNet.Ipv6Modes.choices, read_only=True, allow_null=True
    )
    # Projected from the parent Network; Neutron owns this flag at the network level.
    port_security_enabled = serializers.BooleanField(
        source="network.port_security_enabled", read_only=True
    )

    class Meta:
        model = models.SubNet
        fields = (
            "uuid",
            "name",
            "description",
            "cidr",
            "gateway_ip",
            "allocation_pools",
            "ip_version",
            "ipv6_ra_mode",
            "ipv6_address_mode",
            "enable_dhcp",
            "port_security_enabled",
        )


class OpenStackStaticRouteSerializer(serializers.Serializer):
    destination = serializers.CharField()
    nexthop = serializers.IPAddressField()

    def validate_destination(self, value):
        try:
            return str(IPNetwork(value))
        except (AddrFormatError, TypeError):
            raise serializers.ValidationError("Invalid CIDR format.")


class OpenStackRouterSetRoutesSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Router  # ty: ignore[incompatible-mutable-override]

    routes = OpenStackStaticRouteSerializer(many=True)

    def validate(self, attrs):
        fixed_ips = self.instance.fixed_ips
        for route in attrs["routes"]:
            nexthop = route["nexthop"]
            if nexthop in fixed_ips:
                raise serializers.ValidationError(
                    _("Nexthop %s is used by router.") % nexthop
                )
        return attrs


class SetExternalGatewayFixedIPSerializer(serializers.Serializer):
    ip_address = serializers.CharField(
        help_text=_("IP address specification for the gateway port.")
    )
    subnet_id = serializers.CharField(
        required=False, help_text=_("Backend ID of the subnet.")
    )


class SetExternalGatewaySerializer(serializers.Serializer):
    external_network_id = serializers.CharField(
        help_text=_("Backend ID (OpenStack UUID) of the external network."),
    )
    enable_snat = serializers.BooleanField(
        required=False,
        default=None,
        allow_null=True,
        help_text=_(
            "Whether to enable SNAT on the gateway. "
            "None means use OpenStack default (True). "
            "Requires advanced permissions."
        ),
    )
    external_fixed_ips = SetExternalGatewayFixedIPSerializer(
        many=True,
        required=False,
        default=list,
        help_text=_(
            "List of fixed IP specifications for the gateway port. "
            "Each entry should have 'ip_address' and optionally 'subnet_id'. "
            "Requires advanced permissions."
        ),
    )

    def _resolve_network_source(self, external_network_id, router, request):
        """Resolve the external network and determine its source type.

        The global path is gated by ``get_tenant_external_networks`` so that
        non-provider users cannot attach a router to a provider-internal
        (non-shared) external network they don't have RBAC access to.
        """
        ext_net = (
            get_tenant_external_networks(router.tenant, request)
            .filter(backend_id=external_network_id)
            .first()
        )
        if ext_net:
            return "global", ext_net

        rbac_network = models.Network.objects.filter(
            backend_id=external_network_id,
            rbac_policies__target_tenant=router.tenant,
            rbac_policies__policy_type=models.NetworkRBACPolicy.NetworkShareType.EXTERNAL,
        ).first()
        if rbac_network:
            return "rbac", rbac_network

        return None, None

    def _can_set_advanced_gateway_options(
        self, request, router, network_source, network_obj
    ):
        """Check if the request can set enable_snat=False or external_fixed_ips."""
        user = request.user
        if network_source == "global":
            return is_openstack_service_provider(
                request, router.tenant.service_settings, target=router.project
            )

        if network_source == "rbac":
            # Staff, or an administrator or manager of the network's project;
            # a personal access token only within its bindings, staff's too.
            source_project = network_obj.tenant.project
            if not check_pat_binding_on_path(request, [source_project]):
                return False
            return (
                has_staff_access(request)
                or source_project.has_user(user, ProjectRole.ADMIN)
                or source_project.has_user(user, ProjectRole.MANAGER)
            )

        return False

    def validate(self, attrs):
        view = self.context.get("view")
        if not view:
            return attrs

        router = view.get_object()
        request = self.context["request"]
        external_network_id = attrs["external_network_id"]

        network_source, network_obj = self._resolve_network_source(
            external_network_id, router, request
        )
        if network_source is None:
            raise serializers.ValidationError(
                {
                    "external_network_id": _(
                        "Network with backend ID '%s' is not available as an external "
                        "network for this router's tenant."
                    )
                    % external_network_id,
                }
            )

        # Check advanced options (SNAT control, fixed IPs)
        enable_snat = attrs.get("enable_snat")
        external_fixed_ips = attrs.get("external_fixed_ips", [])
        needs_advanced = enable_snat is not None or bool(external_fixed_ips)

        if needs_advanced:
            if not self._can_set_advanced_gateway_options(
                request, router, network_source, network_obj
            ):
                raise serializers.ValidationError(
                    _(
                        "You do not have permission to set advanced gateway options "
                        "(SNAT control or fixed IPs) for this network."
                    )
                )

        # Validate external_fixed_ips entries against the chosen network's subnets.
        # A subnet_id pinned to a different external network would let a caller
        # bind the gateway to a subnet they should never reach (e.g. provider
        # admin pool), so the per-entry subnet_id must belong to network_obj.
        subnets_by_backend_id = {
            s.backend_id: s.cidr for s in network_obj.subnets.all()
        }
        for entry in external_fixed_ips:
            if "ip_address" not in entry:
                raise serializers.ValidationError(
                    {
                        "external_fixed_ips": _(
                            "Each entry must contain an 'ip_address' field."
                        )
                    }
                )
            subnet_id = entry.get("subnet_id")
            if subnet_id is not None:
                if subnet_id not in subnets_by_backend_id:
                    raise serializers.ValidationError(
                        {
                            "external_fixed_ips": _(
                                "subnet_id '%s' does not belong to the chosen "
                                "external network."
                            )
                            % subnet_id
                        }
                    )
                cidr = subnets_by_backend_id[subnet_id]
                if cidr:
                    try:
                        addr_in_net = ip_address(entry["ip_address"]) in ip_network(
                            cidr, strict=False
                        )
                    except ValueError:
                        raise serializers.ValidationError(
                            {
                                "external_fixed_ips": _("Invalid ip_address '%s'.")
                                % entry["ip_address"]
                            }
                        )
                    if not addr_in_net:
                        raise serializers.ValidationError(
                            {
                                "external_fixed_ips": _(
                                    "ip_address '%(ip)s' is not inside subnet "
                                    "'%(subnet)s' (%(cidr)s)."
                                )
                                % {
                                    "ip": entry["ip_address"],
                                    "subnet": subnet_id,
                                    "cidr": cidr,
                                }
                            }
                        )

        # Store resolved data for the view
        attrs["network_source"] = network_source
        attrs["network_obj"] = network_obj
        if network_source == "global":
            attrs["external_network_ref"] = network_obj
        else:
            attrs["external_network_ref"] = None

        return attrs


class AvailableExternalNetworkSubnetSerializer(serializers.Serializer):
    backend_id = serializers.CharField()
    name = serializers.CharField()
    cidr = serializers.CharField()


class AvailableExternalNetworkSerializer(serializers.Serializer):
    backend_id = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    # Serializer field name shadows DRF Field attribute.
    source = serializers.ChoiceField(  # ty: ignore[invalid-assignment]
        choices=["global", "rbac"]
    )
    subnets = AvailableExternalNetworkSubnetSerializer(many=True)


class TopologyNodeSerializer(serializers.Serializer):
    id = serializers.CharField()
    type = serializers.ChoiceField(
        choices=[
            "tenant",
            "router",
            "network",
            "subnet",
            "port",
            "instance",
            "floating_ip",
            "external_network",
            "rbac_share",
        ]
    )
    name = serializers.CharField(allow_blank=True)
    uuid = serializers.CharField(allow_null=True, required=False)
    attrs = serializers.DictField(child=serializers.JSONField())


class TopologyEdgeSerializer(serializers.Serializer):
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField()  # ty: ignore[invalid-assignment]
    target = serializers.CharField()
    kind = serializers.ChoiceField(
        choices=[
            "contains",
            "has_subnet",
            "has_port",
            "has_interface",
            "attached_to",
            "gateway",
            "floating_for",
            "shared_with",
        ]
    )


class TenantTopologySerializer(serializers.Serializer):
    nodes = TopologyNodeSerializer(many=True)
    edges = TopologyEdgeSerializer(many=True)


class EffectiveRouteSerializer(serializers.Serializer):
    destination = serializers.CharField()
    nexthop = serializers.IPAddressField(allow_null=True)
    # Serializer field name shadows DRF Field attribute.
    source = serializers.ChoiceField(  # ty: ignore[invalid-assignment]
        choices=["default", "connected", "static"]
    )
    subnet_uuid = serializers.CharField(allow_null=True, required=False)
    subnet_name = serializers.CharField(allow_blank=True, required=False)
    subnet_cidr = serializers.CharField(allow_blank=True, required=False)
    port_uuid = serializers.CharField(allow_null=True, required=False)
    port_backend_id = serializers.CharField(allow_blank=True, required=False)
    ip_on_router = serializers.IPAddressField(allow_null=True, required=False)
    gateway_ip_on_router = serializers.IPAddressField(allow_null=True, required=False)
    external_network_uuid = serializers.CharField(allow_null=True, required=False)
    external_network_name = serializers.CharField(allow_blank=True, required=False)


class EffectiveRoutesResponseSerializer(serializers.Serializer):
    snat = serializers.BooleanField(allow_null=True)
    has_external_gateway = serializers.BooleanField()
    routes = EffectiveRouteSerializer(many=True)


class DiagnoseCheckSerializer(serializers.Serializer):
    check = serializers.CharField()
    status = serializers.ChoiceField(choices=("ok", "warn", "fail", "skip"))
    detail = serializers.CharField()
    fix_hint = serializers.CharField(allow_blank=True)


class DiagnoseConnectivityRequestSerializer(serializers.Serializer):
    target = serializers.CharField(
        default="external",
        required=False,
        help_text=_(
            "Connectivity target. 'external' (default) checks outbound "
            "internet; 'internal:<ip>' checks east-west to another IP; "
            "'fip:<address>' verifies a specific floating-IP mapping."
        ),
    )


class DiagnoseConnectivityResponseSerializer(serializers.Serializer):
    target = serializers.CharField()
    target_address = serializers.CharField(allow_null=True)
    checks = DiagnoseCheckSerializer(many=True)
    root_cause = serializers.CharField(allow_null=True)


class OpenStackAllowedAddressPairSerializer(serializers.Serializer):
    ip_address = serializers.CharField(
        default="192.168.42.0/24",
        initial="192.168.42.0/24",
    )
    mac_address = serializers.CharField(required=False)

    def validate_ip_address(self, value):
        return validate_private_cidr(value)


# Neutron MAC format: six 2-character hex groups separated by colons.
_MAC_ADDRESS_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
# Neutron's typical per-port cap on allowed_address_pairs entries.
_AAP_MAX_ENTRIES = 64


# Unique local addresses, the IPv6 counterpart of the RFC 1918 ranges.
_IPV6_UNIQUE_LOCAL = IPv6Network("fc00::/7")
# Ranges no IPv6 pair may overlap, whatever the port's subnets are. A broad
# prefix such as ::/0 or 8000::/1 overlaps at least one of them.
_IPV6_PAIR_FORBIDDEN = (
    (IPv6Network("::/128"), _("the unspecified address")),
    (IPv6Network("::1/128"), _("the loopback address")),
    (IPv6Network("::ffff:0:0/96"), _("IPv4-mapped addresses")),
    (IPv6Network("fe80::/10"), _("link-local addresses")),
    (IPv6Network("ff00::/8"), _("multicast addresses")),
)


def validate_address_pair_ip(value):
    """The ``ip_address`` of one allowed address pair, as a normalised CIDR.

    IPv4 is bounded to RFC 1918 by ``validate_private_cidr``. IPv6 has no
    private range that every cloud uses, so here it only has to stay clear of
    the special-purpose ranges; whether it is a unique local address or lies in
    one of the port's own subnets needs the port, and is checked by
    ``validate_pairs_for_port``.
    """
    try:
        network = ip_network(value, strict=True)
    except (TypeError, ValueError):
        raise serializers.ValidationError(
            _("Enter a valid IPv4 or IPv6 address or network in CIDR format.")
        )
    if network.version == 4:
        return validate_private_cidr(value)
    for forbidden, description in _IPV6_PAIR_FORBIDDEN:
        if network.overlaps(forbidden):
            raise serializers.ValidationError(
                _("%(pair)s overlaps %(range)s, %(description)s.")
                % {
                    "pair": network.with_prefixlen,
                    "range": forbidden.with_prefixlen,
                    "description": description,
                }
            )
    return network.with_prefixlen


class AllowedAddressPairEntrySerializer(serializers.Serializer):
    """One {ip_address, mac_address?} entry, for both the port action and the
    instance action.

    The spoofable range is bounded -- to RFC 1918 for IPv4, to unique local
    addresses or the tenant's own subnets for IPv6 -- because accepting
    ``0.0.0.0/0``, ``::/0``, link-local, multicast, or public addresses would
    let a port impersonate the upstream router, the metadata service, or other
    tenants' fixed IPs, the textbook allowed-address-pairs escalation. Neutron
    leaves this to the caller: its default policy lets any member who owns the
    network set any range, and it only documents that ``0.0.0.0/0`` bypasses
    source-restricted security group rules for every port sharing the group
    (Neutron bug 1793029). What needs the port -- the IPv6 scope and the
    router addresses on its subnets -- is checked by ``validate_pairs_for_port``.
    """

    ip_address = serializers.CharField()
    mac_address = serializers.CharField(required=False, allow_blank=True)

    def validate_ip_address(self, value):
        return validate_address_pair_ip(value)

    def validate_mac_address(self, value):
        if not value:
            return value
        if not _MAC_ADDRESS_RE.match(value):
            raise serializers.ValidationError(
                _("MAC address must match aa:bb:cc:dd:ee:ff.")
            )
        return value.lower()


def validate_address_pair_list(pairs):
    """List-level rules for validated entries, shared by the port action and
    the instance action. Returns plain dicts without a blank MAC, which Neutron
    would reject; an omitted MAC means the port's own."""
    if len(pairs) > _AAP_MAX_ENTRIES:
        raise serializers.ValidationError(
            _("At most {limit} address pairs are supported per port.").format(
                limit=_AAP_MAX_ENTRIES
            )
        )
    cleaned = []
    seen = set()
    for entry in pairs:
        entry = {key: value for key, value in dict(entry).items() if value != ""}
        key = (entry.get("ip_address"), entry.get("mac_address") or "")
        if key in seen:
            raise serializers.ValidationError(
                _("Duplicate address pair entries are not allowed.")
            )
        seen.add(key)
        cleaned.append(entry)
    return cleaned


def _port_subnets(port: models.Port):
    """Every subnet the port has an address on."""
    subnet_ids = {
        fixed_ip.get("subnet_id")
        for fixed_ip in port.fixed_ips or []
        if isinstance(fixed_ip, dict) and fixed_ip.get("subnet_id")
    }
    subnets = list(
        models.SubNet.objects.filter(
            network_id=port.network_id, backend_id__in=subnet_ids
        )
    )
    if port.subnet_id and all(subnet.pk != port.subnet_id for subnet in subnets):
        subnets.append(cast(models.SubNet, port.subnet))
    return subnets


def _router_addresses(port: models.Port, subnets):
    """Addresses a router answers on next to the port, each with what it is.

    The gateway is only the first router: another one attached with
    add_router_interface sits on some other address of the subnet, and a host
    route points instances at its next hop.
    """
    addresses = []

    def add(value, description):
        try:
            addresses.append((ip_address(value), description))
        except ValueError:
            pass

    for subnet in subnets:
        if subnet.gateway_ip:
            add(subnet.gateway_ip, _("the subnet gateway"))
        for route in subnet.host_routes or []:
            if isinstance(route, dict) and route.get("nexthop"):
                add(route["nexthop"], _("the next hop of a host route"))
    network_ids = {subnet.network_id for subnet in subnets} | {port.network_id}
    router_ports = models.Port.objects.filter(
        network_id__in=network_ids - {None},
        device_owner__in=VALID_ROUTER_INTERFACE_OWNERS,
    ).exclude(pk=port.pk)
    for router_port in router_ports:
        for fixed_ip in router_port.fixed_ips or []:
            if isinstance(fixed_ip, dict) and fixed_ip.get("ip_address"):
                add(fixed_ip["ip_address"], _("a router interface"))
    return addresses


def _tenant_networks(port: models.Port):
    """Every subnet of the port's tenant, as networks.

    A pair is measured against all of them rather than only the port's own: an
    address in a neighbouring subnet is what a failover address (keepalived,
    VRRP) looks like, and Neutron allows it.
    """
    networks = []
    for cidr in models.SubNet.objects.filter(tenant_id=port.tenant_id).values_list(
        "cidr", flat=True
    ):
        try:
            networks.append(ip_network(cidr, strict=False))
        except ValueError:
            continue
    return networks


def validate_pairs_for_port(pairs, port: models.Port | None):
    """The rules that need the port, shared by the port action and the
    instance action.

    An IPv6 pair must be a unique local address or lie within one of the
    tenant's own IPv6 subnets: those are the addresses the tenant already
    controls. No pair may cover one of the tenant's subnets, which would let
    the port answer for every instance in it, nor an address a router answers
    on, which would intercept the traffic routed through it. A wide range that
    does not overlap those stays allowed: a container network routed through
    an instance (Magnum sets the whole pod CIDR as a pair) is exactly that.
    Without a port only unique local addresses can be vouched for.
    """
    subnets = _port_subnets(port) if port is not None else []
    tenant_networks = _tenant_networks(port) if port is not None else []
    for pair in pairs:
        network = ip_network(pair["ip_address"], strict=False)
        if network.version == 6 and not (
            network.subnet_of(_IPV6_UNIQUE_LOCAL)
            or any(
                own.version == 6 and network.subnet_of(own) for own in tenant_networks
            )
        ):
            raise serializers.ValidationError(
                {
                    "allowed_address_pairs": _(
                        "%(pair)s is neither a unique local address (fc00::/7) "
                        "nor within an IPv6 subnet of the tenant."
                    )
                    % {"pair": pair["ip_address"]}
                }
            )
    if port is None:
        return
    for pair in pairs:
        network = ip_network(pair["ip_address"], strict=False)
        for own in tenant_networks:
            if own.version == network.version and own.subnet_of(network):
                raise serializers.ValidationError(
                    {
                        "allowed_address_pairs": _(
                            "%(pair)s covers the subnet %(subnet)s of this "
                            "tenant, so the port could answer for every "
                            "address in it."
                        )
                        % {
                            "pair": pair["ip_address"],
                            "subnet": own.with_prefixlen,
                        }
                    }
                )
    addresses = _router_addresses(port, subnets)
    for pair in pairs:
        network = ip_network(pair["ip_address"], strict=False)
        for address, description in addresses:
            if address.version == network.version and address in network:
                raise serializers.ValidationError(
                    {
                        "allowed_address_pairs": _(
                            "%(pair)s contains %(address)s, %(description)s."
                        )
                        % {
                            "pair": pair["ip_address"],
                            "address": address,
                            "description": description,
                        }
                    }
                )


class SetAllowedAddressPairsSerializer(serializers.Serializer):
    """Body shape for ``POST .../ports/{uuid}/set_allowed_address_pairs/``.

    Expects the port in the serializer context, for the rules that need it."""

    allowed_address_pairs = AllowedAddressPairEntrySerializer(
        many=True, allow_empty=True
    )

    def validate_allowed_address_pairs(self, value):
        return validate_address_pair_list(value)

    def validate(self, attrs):
        validate_pairs_for_port(
            attrs["allowed_address_pairs"], self.context.get("port")
        )
        return attrs


@extend_schema_field(OpenStackAllowedAddressPairSerializer(many=True))
class OpenStackAllowedAddressPairField(serializers.JSONField):
    pass


class OpenStackPortNestedSecurityGroupSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    # Written as [{"url": ...}], read back as [{"uuid", "name", "url"}].
    url = serializers.HyperlinkedRelatedField(
        source="*",
        queryset=models.SecurityGroup.objects.all(),
        view_name="openstack-sgp-detail",
        lookup_field="uuid",
    )

    class Meta:
        model = models.SecurityGroup
        fields = ("uuid", "name", "url")
        read_only_fields = ("uuid", "name")

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {"non_field_errors": [_("Expected an object with a url.")]}
            )
        try:
            return self.fields["url"].run_validation(data.get("url", serializers.empty))
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"url": e.detail})


# Who validate() below lets create a port; the views declare it.
CREATES_PORT = access.custom(
    "The serializer requires staff, an owner of the organization, or an "
    "administrator or manager of the project of the tenant the port goes "
    "into: target_tenant, or else the network's tenant."
)


class OpenStackPortFloatingIpSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.FloatingIP
        fields = ("uuid", "address", "external_address")
        read_only_fields = fields


class OpenStackPortSerializer(structure_serializers.BaseResourceActionSerializer):
    tenant_name = serializers.CharField(source="tenant.name", read_only=True)
    tenant_uuid = serializers.UUIDField(source="tenant.uuid", read_only=True)
    network_name = serializers.CharField(source="network.name", read_only=True)
    network_uuid = serializers.UUIDField(source="network.uuid", read_only=True)
    # Set through set_allowed_address_pairs, which checks them: a declared field
    # is not made read-only by Meta.read_only_fields.
    allowed_address_pairs = OpenStackAllowedAddressPairField(read_only=True)
    floating_ips = serializers.HyperlinkedRelatedField(
        view_name="openstack-fip-detail",
        lookup_field="uuid",
        read_only=True,
        many=True,
    )
    floating_ip_addresses = OpenStackPortFloatingIpSerializer(
        source="floating_ips",
        many=True,
        read_only=True,
        help_text="Floating IPs associated with the port, with the public IP "
        "each one is mapped to, if any",
    )
    fixed_ips = OpenStackFixedIpField(required=False)
    security_groups = OpenStackPortNestedSecurityGroupSerializer(
        many=True, required=False
    )
    target_tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        queryset=models.Tenant.objects.filter(
            state=CoreStates.OK, is_managed=True
        ).all(),
        write_only=True,
        required=False,
        help_text="Target tenant for shared network port creation. If not specified, defaults to network's tenant.",
    )

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Port
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "fixed_ips",
            "mac_address",
            "allowed_address_pairs",
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "target_tenant",
            "network",
            "network_name",
            "network_uuid",
            "floating_ips",
            "floating_ip_addresses",
            "device_id",
            "device_owner",
            "port_security_enabled",
            "security_groups",
            "admin_state_up",
            "status",
        )
        protected_fields = (
            structure_serializers.BaseResourceSerializer.Meta.protected_fields
            + (
                "network",
                "port_security_enabled",
                "fixed_ips",
                "mac_address",
                "allowed_address_pairs",
                # Changed only through the update_security_groups action.
                "security_groups",
            )
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "tenant",
                "allowed_address_pairs",
                "device_id",
                "device_owner",
                "admin_state_up",
                "status",
            )
        )
        # Network and subnet should be writable for creation
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openstack-port-detail"},
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            network={"lookup_field": "uuid", "view_name": "openstack-network-detail"},
            subnet={"lookup_field": "uuid", "view_name": "openstack-subnet-detail"},
        )

    def validate(self, attrs):
        if self.instance:
            return attrs

        fixed_ips = attrs.get("fixed_ips")
        network = attrs.get("network")

        if not network:
            raise serializers.ValidationError(
                _("Network must be specified for creation of a port.")
            )

        # Waldur creates the port with the cloud's admin session, so Neutron
        # checks nothing. The tenant it goes into, whether the user may put a
        # port there and whether that tenant may use the network are settled
        # first, before anything about the network is reported.
        target_tenant = attrs.get("target_tenant")
        tenant = target_tenant or network.tenant
        if not tenant.is_managed:
            raise serializers.ValidationError(
                {
                    "target_tenant": _(
                        "The network belongs to an OpenStack project that Waldur "
                        "does not manage. Choose the tenant the port is for."
                    )
                }
            )
        if not can_manage_project(_request(self), tenant.project):
            raise serializers.ValidationError(
                {
                    "target_tenant" if target_tenant else "network": _(
                        "You do not have permission to create a port in this tenant."
                    )
                }
            )
        if (
            tenant != network.tenant
            # A share as external is for router gateways and floating IPs:
            # Neutron lets no port onto it, see Tenant.shared_network_ids.
            and not tenant.may_put_ports_on(network.pk)
        ):
            raise serializers.ValidationError(
                {
                    "target_tenant": _(
                        "Target tenant %(tenant)s does not have access to this network. "
                        "Network must be shared with it via an RBAC policy of type "
                        "access_as_shared."
                    )
                    % {"tenant": tenant.uuid}
                }
            )

        if fixed_ips:
            for fixed_ip in fixed_ips:
                if "ip_address" not in fixed_ip and "subnet_id" not in fixed_ip:
                    raise serializers.ValidationError(
                        _("Either ip_address or subnet_id field must be specified")
                    )

                wrong_fields = set(fixed_ip.keys()) - {"ip_address", "subnet_id"}
                if wrong_fields != set():
                    raise serializers.ValidationError(
                        _(
                            "Only ip_address and subnet_id fields can be specified. Got: %(fields)s"
                        )
                        % {"fields": wrong_fields}
                    )

                if fixed_ip.get("ip_address") == "":
                    raise serializers.ValidationError(
                        _("ip_address field must not be blank. Got %(fixed_ip)s.")
                        % {"fixed_ip": fixed_ip}
                    )
                if "ip_address" in fixed_ip:
                    validate_ipv46_address(fixed_ip["ip_address"])

                subnet_backend_id = fixed_ip.get("subnet_id")
                if subnet_backend_id:
                    if not models.SubNet.objects.filter(
                        backend_id=subnet_backend_id, network=network
                    ).exists():
                        raise serializers.ValidationError(
                            {
                                "subnet": _(
                                    "There is no subnet with backend_id [%(backend_id)s] in the network [%(network)s]"
                                )
                                % {
                                    "backend_id": subnet_backend_id,
                                    "network": network,
                                }
                            }
                        )

        attrs["service_settings"] = network.service_settings
        attrs["network"] = network
        # The port belongs to the project the check above was made against;
        # a network keeps its old project when its tenant is moved.
        attrs["tenant"] = tenant
        attrs["project"] = tenant.project
        if tenant != network.tenant:
            self._validate_owner_only_settings(attrs, network)

        security_groups = attrs.get("security_groups", [])
        if security_groups and not attrs.get("port_security_enabled", True):
            raise serializers.ValidationError(
                _("Security groups cannot be assigned when port security is disabled.")
            )
        for security_group in security_groups:
            if security_group.tenant != attrs["tenant"]:
                raise serializers.ValidationError(
                    {
                        "security_groups": _(
                            "Security group %s does not belong to the same tenant as port."
                        )
                        % security_group.name
                    }
                )

        return super().validate(attrs)

    def _validate_owner_only_settings(self, attrs, network):
        """Settings Neutron leaves to the network's owner on a shared network.

        The tenant may attach a port and let Neutron allocate its address, but
        choosing an address or MAC, or turning port security off, is the owner's
        (admin-or-network-owner policy). Waldur creates the port as the cloud
        admin, so the rule is applied here.
        """
        chooses = (
            any(fixed_ip.get("ip_address") for fixed_ip in attrs.get("fixed_ips") or [])
            or attrs.get("mac_address")
            or attrs.get("port_security_enabled") is False
        )
        if chooses and not can_manage_network_project(_request(self), network):
            raise serializers.ValidationError(
                _(
                    "Network %s belongs to another tenant: only its owner can choose "
                    "a port's IP or MAC address there, or disable its port security. "
                    "Leave them to OpenStack, or ask an administrator of that "
                    "network's project."
                )
                % network
            )

    @transaction.atomic
    def create(self, validated_data):
        security_groups = validated_data.pop("security_groups", [])
        port = super().create(validated_data)
        port.security_groups.set(security_groups)
        return port


class NetworkRBACPolicySerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    network = serializers.HyperlinkedRelatedField(
        view_name="openstack-network-detail",
        lookup_field="uuid",
        queryset=models.Network.objects.filter(state=CoreStates.OK).all(),
    )

    target_tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        queryset=models.Tenant.objects.filter(
            state=CoreStates.OK, is_managed=True
        ).all(),
    )
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-network-rbac-policy-detail", lookup_field="uuid"
    )
    network_name = serializers.CharField(source="network.name", read_only=True)
    source_tenant_uuid = serializers.UUIDField(
        source="network.tenant.uuid", read_only=True
    )
    source_tenant_name = serializers.CharField(
        source="network.tenant.name", read_only=True
    )
    target_tenant_name = serializers.CharField(
        source="target_tenant.name", read_only=True
    )
    target_label = serializers.SerializerMethodField()
    direction = serializers.SerializerMethodField()

    class Meta:
        model = models.NetworkRBACPolicy
        fields = (
            "url",
            "uuid",
            "network",
            "network_name",
            "source_tenant_uuid",
            "source_tenant_name",
            "target_tenant",
            "target_tenant_name",
            "target_label",
            "direction",
            "backend_id",
            "policy_type",
            "created",
        )
        read_only_fields = ("uuid", "created", "backend_id")

    @extend_schema_field(serializers.CharField())
    def get_target_label(self, obj: models.NetworkRBACPolicy) -> "StrOrPromise":
        return obj.target_tenant.name if obj.target_tenant_id else _("All projects")

    @extend_schema_field(serializers.ChoiceField(choices=RbacPolicyDirections.choices))
    def get_direction(self, obj: models.NetworkRBACPolicy) -> str:
        """Direction relative to the requesting user.

        ``outbound`` if the user can manage the source network's project
        (they are the sharer); ``inbound`` otherwise (they are the
        consumer). Staff/support default to ``outbound`` for parity with
        the legacy view; the explicit filter handles their case.
        """
        request = self.context.get("request") if self.context else None
        user = getattr(request, "user", None) if request else None
        if user is None or not user.is_authenticated:
            return RbacPolicyDirections.OUTBOUND
        if user.is_staff or user.is_support:
            return RbacPolicyDirections.OUTBOUND
        source_project = obj.network.tenant.project
        if (
            source_project.has_user(user, ProjectRole.ADMIN)
            or source_project.has_user(user, ProjectRole.MANAGER)
            or source_project.customer.has_user(user, CustomerRole.OWNER)
        ):
            return RbacPolicyDirections.OUTBOUND
        return RbacPolicyDirections.INBOUND

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # The deprecated network action passes the network in the context, since
        # its serializer has the field read-only; the standalone viewset takes it
        # from the payload. Reading both keeps one implementation covering the
        # two, and is why this no longer lives in validate_target_tenant(): that
        # only ever saw the context, so on the standalone endpoint — where the
        # payload is the only source — the check silently stopped running.
        network = self.context.get("network") or attrs.get("network")
        target_tenant = attrs.get("target_tenant")
        if not network or not target_tenant:
            return attrs

        if not network.tenant.is_managed:
            raise serializers.ValidationError(
                {
                    "network": _(
                        "The network belongs to an OpenStack project that Waldur "
                        "does not manage, so it can only be shared in OpenStack."
                    )
                }
            )

        if target_tenant.service_settings != network.tenant.service_settings:
            # Neutron will not catch this for us: target_tenant is an opaque
            # string to it, and a real deployment answers 201 for a project id
            # that exists on no cloud it knows. This check is the only guard.
            raise serializers.ValidationError(
                {
                    "target_tenant": _(
                        "Target tenant must belong to the same service settings as the network's tenant."
                    )
                }
            )

        # Redundant with the UniqueTogetherValidator on the standalone endpoint,
        # but the deprecated action's serializer makes `network` read-only, which
        # drops the field from the validator's scope.
        policy_type = attrs.get("policy_type")
        if models.NetworkRBACPolicy.objects.filter(
            network=network, target_tenant=target_tenant, policy_type=policy_type
        ).exists():
            raise serializers.ValidationError(
                _(
                    "Policy with this network, target tenant and policy type already exists."
                )
            )

        return attrs


class DeprecatedNetworkRBACPolicySerializer(NetworkRBACPolicySerializer):
    network = serializers.HyperlinkedRelatedField(
        view_name="openstack-network-detail",
        lookup_field="uuid",
        read_only=True,
    )


class OpenStackNetworkSerializer(
    structure_serializers.FieldFilteringMixin,
    structure_serializers.BaseResourceActionSerializer,
):
    subnets = OpenStackNestedSubNetSerializer(many=True, read_only=True)
    tenant_name = serializers.CharField(source="tenant.name", read_only=True)
    tenant_uuid = serializers.UUIDField(source="tenant.uuid", read_only=True)
    tenant_is_managed = serializers.BooleanField(
        source="tenant.is_managed",
        read_only=True,
        help_text=_(
            "False when the network belongs to an OpenStack project that Waldur "
            "does not manage and only reaches tenants through an RBAC share."
        ),
    )
    rbac_policies = serializers.SerializerMethodField()

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Network
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "tenant_is_managed",
            "is_external",
            "type",
            "segmentation_id",
            "subnets",
            "mtu",
            "rbac_policies",
            "port_security_enabled",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "tenant",
                "is_external",
                "type",
                "segmentation_id",
                "mtu",
                "service_settings",
                "project",
                "rbac_policies",
                "port_security_enabled",
            )
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def validate(self, attrs):
        # Skip validation on update
        if self.instance:
            return attrs

        attrs["tenant"] = tenant = self.context["view"].get_object()
        attrs["service_settings"] = tenant.service_settings
        attrs["project"] = tenant.project
        return super().validate(attrs)

    def get_filtered_field(self):
        return [
            (
                "segmentation_id",
                lambda user: (
                    user.is_authenticated and (user.is_staff or user.is_support)
                ),
            ),
        ]

    @extend_schema_field(NetworkRBACPolicySerializer(many=True))
    def get_rbac_policies(self, network: models.Network):
        """The shares of the network that the viewer is party to.

        The owner's side, staff and support see them all. A tenant the network
        is shared with sees its own share only: a provider network shared with
        every project would otherwise list every tenant of the cloud to each.
        """
        policies = network.rbac_policies.all()
        user = _request_user(self)
        if user is not None and not (user.is_staff or user.is_support):
            customers, projects = self._connected_scopes(user)
            if not (
                network.project_id in projects
                or network.project.customer_id in customers
            ):
                policies = [
                    policy
                    for policy in policies
                    if policy.target_tenant.project_id in projects
                    or policy.target_tenant.project.customer_id in customers
                ]
        return NetworkRBACPolicySerializer(
            policies, many=True, context=self.context
        ).data

    def _connected_scopes(self, user):
        """Ids of the customers and projects the user has a role on, per request."""
        key = "_rbac_policy_viewer_scopes"
        if key not in self.context:
            self.context[key] = (
                set(get_connected_customers(user)),
                set(get_connected_projects(user)),
            )
        return self.context[key]


class SetMtuSerializer(serializers.Serializer):
    mtu = serializers.IntegerField()

    def update(self, network, validated_data):
        network.mtu = validated_data["mtu"]
        network.save(update_fields=["mtu"])
        return network


@extend_schema_field(serializers.ListField(child=serializers.IPAddressField()))
class DnsNameserversField(serializers.JSONField):
    pass


def _ip_version_of(value):
    """4 or 6 for an IP address, None for anything that is not one."""
    try:
        return ip_address(value).version
    except ValueError:
        return None


class OpenStackSubNetSerializer(structure_serializers.BaseResourceActionSerializer):
    cidr = serializers.CharField(
        required=False,
        initial="192.168.42.0/24",
        label="CIDR",
    )
    allocation_pools = OpenStackSubNetAllocationPoolField(required=False)
    # Declared rather than derived, so a bad address gets one message rather
    # than one from the field and another from the model's validator. Either
    # family is accepted here; whether it matches the subnet's is checked
    # against the CIDR in _validate_address_family.
    gateway_ip = serializers.IPAddressField(
        required=False,
        allow_null=True,
        help_text=_("IP address of the gateway for this subnet"),
    )
    # Declared so that "unset" has one spelling, null, rather than also the
    # empty string the model's blank=True would let through.
    ipv6_ra_mode = serializers.ChoiceField(
        choices=models.SubNet.Ipv6Modes.choices,
        required=False,
        allow_null=True,
        help_text=_(
            "How the router advertises an IPv6 subnet. Set at creation only; "
            "null for an IPv4 subnet."
        ),
    )
    ipv6_address_mode = serializers.ChoiceField(
        choices=models.SubNet.Ipv6Modes.choices,
        required=False,
        allow_null=True,
        help_text=_(
            "How instances on an IPv6 subnet get their address. Set at creation "
            "only; null for an IPv4 subnet."
        ),
    )
    network_name = serializers.CharField(source="network.name", read_only=True)
    tenant = serializers.HyperlinkedRelatedField(
        source="network.tenant",
        view_name="openstack-tenant-detail",
        read_only=True,
        lookup_field="uuid",
    )
    tenant_name = serializers.CharField(source="network.tenant.name", read_only=True)
    tenant_is_managed = serializers.BooleanField(
        source="network.tenant.is_managed",
        read_only=True,
        help_text=_(
            "False when the subnet's network belongs to an OpenStack project that "
            "Waldur does not manage and only reaches tenants through an RBAC share."
        ),
    )
    dns_nameservers = DnsNameserversField(required=False)
    host_routes = OpenStackStaticRouteSerializer(many=True, required=False)
    # Projected from the parent Network; Neutron owns this flag at the network level.
    port_security_enabled = serializers.BooleanField(
        source="network.port_security_enabled", read_only=True
    )
    router = serializers.HyperlinkedRelatedField(
        view_name="openstack-router-detail",
        lookup_field="uuid",
        queryset=models.Router.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "Router to attach the subnet to. Optional: when omitted Waldur picks "
            "a router of the tenant itself. Cannot be changed here afterwards -- "
            "use the router's add/remove interface actions."
        ),
    )
    # allow_null keeps the keys present (and nullable in the OpenAPI schema) for a
    # subnet with no router; without it DRF raises SkipField and drops them.
    skip_router_connection = serializers.BooleanField(
        default=False,
        write_only=True,
        help_text=_(
            "Create the subnet without attaching it to a router. Off by default, "
            "so an omitted field behaves exactly as before: Waldur attaches the "
            "subnet to a router of the tenant."
        ),
    )
    router_name = serializers.CharField(
        source="router.name", read_only=True, allow_null=True
    )
    router_uuid = serializers.UUIDField(
        source="router.uuid", read_only=True, allow_null=True
    )

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.SubNet
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_is_managed",
            "network",
            "network_name",
            "cidr",
            "gateway_ip",
            "disable_gateway",
            "allocation_pools",
            "ip_version",
            "ipv6_ra_mode",
            "ipv6_address_mode",
            "enable_dhcp",
            "dns_nameservers",
            "host_routes",
            "is_connected",
            "port_security_enabled",
            "router",
            "router_name",
            "router_uuid",
            "skip_router_connection",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "tenant",
                "network",
                "ip_version",
                "enable_dhcp",
                "service_settings",
                "project",
                "is_connected",
            )
        )
        extra_kwargs = dict(
            network={"lookup_field": "uuid", "view_name": "openstack-network-detail"},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def get_fields(self):
        fields = super().get_fields()

        # The CIDR, and with it the address family, is fixed at creation, and
        # Neutron does not allow changing the IPv6 modes afterwards either.
        if self.instance:
            for name in ("cidr", "ipv6_ra_mode", "ipv6_address_mode"):
                if name in fields:
                    fields[name].read_only = True

        # Re-targeting an existing subnet is a router-interface operation, not a
        # subnet update: writing the field here would change what the API reports
        # without moving the interface in Neutron.
        if self.instance and "router" in fields:
            fields["router"].read_only = True

        return fields

    def validate(self, attrs):
        if attrs.get("disable_gateway") and attrs.get("gateway_ip"):
            raise serializers.ValidationError(
                _(
                    "These parameters are mutually exclusive: disable_gateway and gateway_ip."
                )
            )

        if attrs.get("disable_gateway"):
            # clean the gateway ip
            attrs["gateway_ip"] = None

        if "cidr" not in attrs:
            if self.instance and self.instance.cidr:
                attrs["cidr"] = self.instance.cidr
            elif attrs.get("ipv6_ra_mode") or attrs.get("ipv6_address_mode"):
                raise serializers.ValidationError(
                    {
                        "cidr": _(
                            "An IPv6 subnet needs a CIDR: the default is IPv4 "
                            "(192.168.42.0/24)."
                        )
                    }
                )
            else:
                attrs["cidr"] = "192.168.42.0/24"

        cidr = attrs["cidr"]
        try:
            subnet_network = parse_subnet_cidr(cidr)
        except serializers.ValidationError as error:
            if self.instance is None:
                raise serializers.ValidationError({"cidr": error.detail})
            # A stored CIDR Waldur cannot parse came from the backend; do not
            # make every later rename of that subnet fail on it.
            subnet_network = None
        if subnet_network is not None:
            self._validate_address_family(attrs, subnet_network.version)
            if self.instance is None:
                attrs["ip_version"] = subnet_network.version
                self._validate_ipv6_modes(attrs, subnet_network)
        allocation_pools = attrs.get("allocation_pools")

        if allocation_pools:
            # Check that each individual allocation pool is valid
            for allocation_pool in allocation_pools:
                ip_start = ip_address(allocation_pool["start"])
                ip_end = ip_address(allocation_pool["end"])
                if ip_start > ip_end:
                    raise serializers.ValidationError(
                        _("End IP must be larger than Start IP.")
                    )
                if ip_start not in ip_network(cidr, strict=False):
                    raise serializers.ValidationError(
                        _("Allocation pool does not match CIDR.")
                    )
                if ip_end not in ip_network(cidr, strict=False):
                    raise serializers.ValidationError(
                        _("Allocation pool does not match CIDR.")
                    )

            # Check for overlaps between allocation pools
            self.check_allocation_pools_overlap(allocation_pools)

        network = self.context["view"].get_object()

        # Only check CIDR overlap during subnet creation
        if self.instance is None:
            self.check_cidr_overlap(network.tenant, cidr)

            attrs["network"] = network
            attrs["tenant"] = network.tenant
            if network.subnets.count() >= 1:
                raise serializers.ValidationError(
                    _("Internal network cannot have more than one subnet.")
                )

            if models.SubNet.objects.filter(
                cidr=cidr, network__tenant=network.tenant
            ).exists():
                raise serializers.ValidationError(
                    _('Subnet with cidr "%s" is already registered') % cidr
                )

            attrs["service_settings"] = network.service_settings
            attrs["project"] = network.project
            options = network.service_settings.options
            # The defaults are usually IPv4 resolvers. Neutron rejects a
            # nameserver of the other family, so an IPv6 subnet created with
            # them would end up ERRED instead of simply having none.
            attrs.setdefault(
                "dns_nameservers",
                [
                    nameserver
                    for nameserver in options.get("dns_nameservers", [])
                    if _ip_version_of(nameserver) == attrs.get("ip_version", 4)
                ],
            )
            if attrs.get("skip_router_connection") and attrs.get("router"):
                raise serializers.ValidationError(
                    {
                        "router": _(
                            "A router cannot be chosen for a subnet that is "
                            "created without a router connection."
                        )
                    }
                )
            self.validate_router_choice(
                network.tenant, attrs.get("router"), attrs.get("disable_gateway")
            )
        return attrs

    def _validate_address_family(self, attrs, version):
        """Neutron rejects a gateway or nameserver of the other family; say so
        here with a 400 rather than leave an ERRED subnet behind."""
        gateway_ip = attrs.get("gateway_ip")
        if gateway_ip and _ip_version_of(gateway_ip) != version:
            raise serializers.ValidationError(
                {
                    "gateway_ip": _(
                        "The gateway must be an IPv%(version)s address, like the "
                        "subnet's CIDR."
                    )
                    % {"version": version}
                }
            )
        nameservers = attrs.get("dns_nameservers")
        if isinstance(nameservers, list):
            for nameserver in nameservers:
                if _ip_version_of(nameserver) != version:
                    raise serializers.ValidationError(
                        {
                            "dns_nameservers": _(
                                "%(nameserver)s is not an IPv%(version)s address, "
                                "like the subnet's CIDR."
                            )
                            % {"nameserver": nameserver, "version": version}
                        }
                    )

    def _validate_ipv6_modes(self, attrs, subnet_network):
        ra_mode = attrs.get("ipv6_ra_mode")
        address_mode = attrs.get("ipv6_address_mode")
        if subnet_network.version == 4:
            for name, value in (
                ("ipv6_ra_mode", ra_mode),
                ("ipv6_address_mode", address_mode),
            ):
                if value:
                    raise serializers.ValidationError(
                        {name: _("Only an IPv6 subnet has an address mode.")}
                    )
            return
        if ra_mode and address_mode and ra_mode != address_mode:
            raise serializers.ValidationError(
                {
                    "ipv6_address_mode": _(
                        "When both modes are set, ipv6_ra_mode and "
                        "ipv6_address_mode must be the same."
                    )
                }
            )
        from_prefix = PREFIX_BASED_IPV6_MODES
        if (
            ra_mode in from_prefix or address_mode in from_prefix
        ) and subnet_network.prefixlen != 64:
            raise serializers.ValidationError(
                {
                    "cidr": _(
                        "SLAAC and stateless DHCPv6 need a /64 prefix, because "
                        "instances build their address from it."
                    )
                }
            )

    def create(self, validated_data):
        # Not a model field: it tells the executor what to do, and the view
        # reads it off validated_data before this pops it.
        validated_data.pop("skip_router_connection", None)
        return super().create(validated_data)

    def validate_router_choice(self, tenant, router, disable_gateway=False):
        """A named router must be one this subnet can actually be attached to.

        The field is a plain hyperlink, so the caller can name any router they
        can resolve; without this check a router of another tenant would reach
        the backend and Neutron would refuse the attachment there, turning a
        400 into an ERRED subnet.
        """
        if router is None:
            return
        if tenant.skip_creation_of_default_router:
            # The two settings contradict each other: the tenant has opted out
            # of Waldur attaching subnets to routers at all, so naming one here
            # would be silently ignored by connect_subnet. Say so instead.
            raise serializers.ValidationError(
                {
                    "router": _(
                        "Tenant is configured to skip connecting subnets to a router, "
                        "so a router cannot be chosen for its subnets."
                    )
                }
            )
        if router.tenant_id != tenant.id:
            raise serializers.ValidationError(
                {
                    "router": _(
                        "Router does not belong to the same tenant as the subnet."
                    )
                }
            )
        if router.state != CoreStates.OK:
            raise serializers.ValidationError(
                {"router": _("Router is not in a valid state for connecting a subnet.")}
            )
        if not router.backend_id:
            # connect_subnet reads backend_id to address the router; an empty one
            # is falsy, so the implicit resolution would quietly attach the
            # subnet elsewhere while the API kept reporting this choice.
            raise serializers.ValidationError(
                {"router": _("Router does not exist in the backend yet.")}
            )
        if disable_gateway:
            # Neutron refuses a router interface on a subnet with no gateway IP,
            # and _connect_network_to_router returns early for exactly that, so
            # the subnet would report a router it was never attached to.
            raise serializers.ValidationError(
                {
                    "router": _(
                        "A subnet without a gateway IP cannot be attached to a router."
                    )
                }
            )

    # Keep the previously defined methods below
    def check_cidr_overlap(self, tenant, new_cidr):
        """
        Check if the new CIDR overlaps with existing CIDRs.
        This is only used during subnet creation since CIDR cannot be updated.
        """
        # Get all subnets in the same tenant
        subnet_cidrs = models.SubNet.objects.filter(network__tenant=tenant).exclude(
            cidr=""
        )

        # Check each CIDR for overlap
        for subnet in subnet_cidrs:
            old_cidr = subnet.cidr
            try:
                old_ipnet = IPNetwork(old_cidr)
                new_ipnet = IPNetwork(new_cidr)

                # Check if either network contains the other
                if all_matching_cidrs(new_ipnet, [old_cidr]) or all_matching_cidrs(
                    old_ipnet, [new_cidr]
                ):
                    raise serializers.ValidationError(
                        _("CIDR %(new_cidr)s overlaps with CIDR %(old_cidr)s")
                        % dict(new_cidr=new_cidr, old_cidr=old_cidr)
                    )
            except (AddrFormatError, ValueError):
                # Skip invalid CIDRs
                continue

    def check_allocation_pools_overlap(self, allocation_pools):
        """
        Check if any of the allocation pools overlap with each other.

        Args:
            allocation_pools: List of dictionaries with 'start' and 'end' IP addresses

        Raises:
            ValidationError: If any allocation pools overlap
        """
        if not allocation_pools or len(allocation_pools) <= 1:
            return

        # Sort pools for easier comparison
        sorted_pools = sorted(allocation_pools, key=lambda p: ip_address(p["start"]))

        # Check for overlaps between adjacent pools
        for i in range(len(sorted_pools) - 1):
            current_end = ip_address(sorted_pools[i]["end"])
            next_start = ip_address(sorted_pools[i + 1]["start"])

            # If the end of the current pool is greater than or equal to the start of the next pool,
            # they overlap
            if current_end >= next_start:
                raise serializers.ValidationError(
                    _("Allocation pools overlap: %(pool1)s and %(pool2)s")
                    % {"pool1": sorted_pools[i], "pool2": sorted_pools[i + 1]}
                )

    def update(self, instance, validated_data):
        host_routes = validated_data.pop("host_routes", [])
        instance = super().update(instance, validated_data)
        instance.host_routes = host_routes
        instance.save()
        return instance


def _generate_subnet_allocation_pool(cidr):
    network = ip_network(cidr, strict=False)
    first_host = network.network_address + 2
    last_host = network.broadcast_address - 1
    return [
        {
            "start": str(first_host),
            "end": str(last_host),
        }
    ]


class OpenStackTenantChangePasswordSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Tenant  # ty: ignore[incompatible-mutable-override]

    user_password = serializers.CharField(
        max_length=50,
        allow_blank=True,
        validators=[password_validation.validate_password],
        help_text=_("New tenant user password."),
    )

    def validate_user_password(self, user_password):
        if self.instance.user_password == user_password:
            raise serializers.ValidationError(
                _("New password cannot match the old password.")
            )

        return user_password

    def update(self, tenant, validated_data):
        tenant.user_password = validated_data["user_password"]
        tenant.save(update_fields=["user_password"])
        return tenant


class OpenStackNestedPortSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-port-detail", lookup_field="uuid"
    )
    allowed_address_pairs = OpenStackAllowedAddressPairField(read_only=True)
    fixed_ips = OpenStackFixedIpField(required=False)
    security_groups = OpenStackSecurityGroupSerializer(
        read_only=True,
        many=True,
    )

    class Meta:
        model = models.Port
        fields = (
            "url",
            "fixed_ips",
            "mac_address",
            "subnet",
            "subnet_uuid",
            "subnet_name",
            "subnet_description",
            "subnet_cidr",
            "allowed_address_pairs",
            "device_id",
            "device_owner",
            "security_groups",
        )
        read_only_fields = (
            "mac_address",
            "subnet_uuid",
            "subnet_name",
            "subnet_description",
            "subnet_cidr",
            "allowed_address_pairs",
            "device_id",
            "device_owner",
        )
        related_paths = {
            "subnet": ("uuid", "name", "description", "cidr"),
        }
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "openstack-port-detail"},
            "subnet": {
                "lookup_field": "uuid",
                "view_name": "openstack-subnet-detail",
            },
        }


def _get_new_port_subnet(port_data) -> models.SubNet:
    """The subnet of a port entry that does not refer to an existing port."""
    subnet = port_data.get("subnet")
    if subnet is None:
        raise serializers.ValidationError(
            {"subnet": [_("Either a subnet or an existing port is required.")]}
        )
    return subnet


class OpenStackCreatePortSerializer(serializers.HyperlinkedModelSerializer):
    fixed_ips = OpenStackFixedIpField(required=False)
    port = serializers.HyperlinkedRelatedField(
        view_name="openstack-port-detail",
        lookup_field="uuid",
        queryset=models.Port.objects.all(),
        required=False,
    )
    tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        queryset=models.Tenant.objects.filter(
            state=CoreStates.OK, is_managed=True
        ).all(),
        write_only=True,
        required=False,
        help_text="Target tenant for port creation. If not specified, uses subnet's tenant.",
    )

    class Meta:
        model = models.Port
        fields = (
            "fixed_ips",
            "subnet",
            "port",
            "tenant",
        )
        extra_kwargs = {
            "subnet": {
                "lookup_field": "uuid",
                "view_name": "openstack-subnet-detail",
            },
        }

    def validate_fixed_ips(self, value):
        OpenStackFixedIpSerializer(data=value, many=True).is_valid(raise_exception=True)
        return value

    def to_internal_value(self, data):
        internal_value = super().to_internal_value(data)
        port: models.Port | None = internal_value.get("port")

        if port:
            return port

        subnet = _get_new_port_subnet(internal_value)
        fixed_ips = internal_value.get("fixed_ips")

        # For instance creation, we need to determine the correct tenant
        # The tenant should be set by the parent instance serializer context
        # If not available, fall back to subnet.tenant (original behavior)
        instance_tenant = None
        if hasattr(self, "context") and self.context:
            # Try to get instance tenant from parent serializer context
            parent_serializer = self.context.get("parent_serializer")
            if parent_serializer and hasattr(parent_serializer, "validated_data"):
                instance_tenant = parent_serializer.validated_data.get("tenant")

        # Use instance tenant if available, otherwise fall back to subnet tenant
        port_tenant = instance_tenant if instance_tenant else subnet.tenant
        port_project = instance_tenant.project if instance_tenant else subnet.project

        return models.Port(
            subnet=subnet,
            network=subnet.network,
            tenant=port_tenant,
            project=port_project,
            service_settings=subnet.service_settings,
            fixed_ips=fixed_ips,
        )


class OpenStackCreateInstancePortSerializer(serializers.HyperlinkedModelSerializer):
    """
    Port serializer specifically for instance creation that handles shared networks correctly.
    Always assigns ports to the instance's tenant, not the network's tenant.
    """

    fixed_ips = OpenStackFixedIpField(required=False)
    port = serializers.HyperlinkedRelatedField(
        view_name="openstack-port-detail",
        lookup_field="uuid",
        queryset=models.Port.objects.all(),
        required=False,
    )

    class Meta:
        model = models.Port
        fields = (
            "fixed_ips",
            "subnet",
            "port",
            "port_security_enabled",
        )
        extra_kwargs = {
            "subnet": {
                "lookup_field": "uuid",
                "view_name": "openstack-subnet-detail",
            },
        }

    def validate_fixed_ips(self, value):
        OpenStackFixedIpSerializer(data=value, many=True).is_valid(raise_exception=True)
        return value

    def to_internal_value(self, data):
        internal_value = super().to_internal_value(data)
        port: models.Port | None = internal_value.get("port")

        if port:
            return port

        subnet = _get_new_port_subnet(internal_value)
        fixed_ips = internal_value.get("fixed_ips")
        port_security_enabled = internal_value.get("port_security_enabled", True)

        # For instance creation, initially set to subnet's tenant
        # This will be corrected to instance's tenant during instance creation
        return models.Port(
            subnet=subnet,
            network=subnet.network,
            tenant=subnet.tenant,  # Initially use subnet's tenant (will be corrected later)
            project=subnet.project,  # Initially use subnet's project (will be corrected later)
            service_settings=subnet.service_settings,
            fixed_ips=fixed_ips,
            port_security_enabled=port_security_enabled,
        )


class OpenStackRouterSerializer(structure_serializers.BaseResourceSerializer):
    routes = OpenStackStaticRouteSerializer(many=True)
    tenant_name = serializers.CharField(source="tenant.name", read_only=True)
    tenant_uuid = serializers.UUIDField(source="tenant.uuid", read_only=True)
    fixed_ips = OpenStackFixedIpField(read_only=True)
    ports = OpenStackNestedPortSerializer(many=True, read_only=True)
    has_external_gateway = serializers.BooleanField(read_only=True)
    external_network_uuid = serializers.UUIDField(
        source="external_network_ref.uuid", read_only=True, allow_null=True
    )
    external_network_name = serializers.CharField(
        source="external_network_ref.name", read_only=True, allow_null=True
    )
    external_fixed_ips = serializers.JSONField(read_only=True)

    class Meta:
        model = models.Router
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "routes",
            "fixed_ips",
            "ports",
            "external_network_id",
            "external_network_uuid",
            "external_network_name",
            "has_external_gateway",
            "enable_snat",
            "external_fixed_ips",
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openstack-router-detail"},
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
        )


class OpenStackLoadBalancerVIPSecurityGroupSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    url = serializers.URLField()


class OpenStackLoadBalancerSerializer(structure_serializers.BaseResourceSerializer):
    tenant_name = serializers.CharField(source="tenant.name", read_only=True)
    tenant_uuid = serializers.UUIDField(source="tenant.uuid", read_only=True)
    vip_address = serializers.IPAddressField(read_only=True)
    vip_subnet = serializers.HyperlinkedRelatedField(
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        read_only=True,
        allow_null=True,
    )
    vip_port = serializers.HyperlinkedRelatedField(
        view_name="openstack-port-detail",
        lookup_field="uuid",
        read_only=True,
        allow_null=True,
    )
    provider = serializers.CharField(read_only=True)
    provisioning_status = serializers.CharField(read_only=True)
    operating_status = serializers.CharField(read_only=True)
    vip_security_groups = serializers.SerializerMethodField()

    @extend_schema_field(
        OpenStackLoadBalancerVIPSecurityGroupSerializer(
            many=True,
            help_text="Security groups assigned to the VIP port.",
        )
    )
    def get_vip_security_groups(self, obj):
        if not obj.vip_port:
            return []
        return [
            {
                "uuid": str(sg.uuid),
                "name": sg.name,
                "url": reverse(
                    "openstack-sgp-detail",
                    kwargs={"uuid": sg.uuid},
                    request=self.context.get("request"),
                ),
            }
            for sg in obj.vip_port.security_groups.all()
        ]

    class Meta:
        model = models.LoadBalancer
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "tenant",
            "tenant_name",
            "tenant_uuid",
            "vip_address",
            "vip_subnet",
            "vip_port",
            "attached_floating_ip",
            "provider",
            "provisioning_status",
            "operating_status",
            "vip_security_groups",
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openstack-loadbalancer-detail"},
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
            attached_floating_ip={
                "lookup_field": "uuid",
                "view_name": "openstack-fip-detail",
            },
        )


class LoadBalancerAttachFloatingIPSerializer(serializers.Serializer):
    floating_ip = serializers.HyperlinkedRelatedField(
        view_name="openstack-fip-detail",
        lookup_field="uuid",
        queryset=models.FloatingIP.objects.all(),
    )


class LoadBalancerSetSecurityGroupsSerializer(serializers.Serializer):
    security_groups = serializers.ListField(
        child=serializers.HyperlinkedRelatedField(
            view_name="openstack-sgp-detail",
            lookup_field="uuid",
            queryset=models.SecurityGroup.objects.all(),
        ),
    )


class LoadBalancerWritableSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField()
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-loadbalancer-detail", lookup_field="uuid"
    )

    class Meta:
        model = models.LoadBalancer
        fields = (
            "url",
            "uuid",
            "name",
        )


class UpdateLoadBalancerSerializer(LoadBalancerWritableSerializer):
    pass


# Who the create serializers below let create a router or load balancer
# under a tenant, a pool or listener under a load balancer, and a member or
# health monitor under a pool: staff, an owner of its organization, or an
# administrator or manager of its project. validate_tenant,
# _validate_load_balancer and validate_pool check it; the views declare it.
CREATES_UNDER_TENANT = access.role(
    structure_permissions.PROJECT_ADMIN_ROLES, via="tenant"
)
CREATES_UNDER_LOAD_BALANCER = access.role(
    structure_permissions.PROJECT_ADMIN_ROLES, via="load_balancer"
)
CREATES_UNDER_POOL = access.role(structure_permissions.PROJECT_ADMIN_ROLES, via="pool")


class CreateLoadBalancerSerializer(LoadBalancerWritableSerializer):
    name = serializers.CharField()
    vip_subnet = serializers.HyperlinkedRelatedField(
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        queryset=models.SubNet.objects.all(),
        required=True,
    )
    vip_address = serializers.IPAddressField(
        required=False,
        allow_null=True,
        help_text=_(
            "Virtual IP address to request, IPv4 or IPv6. It must be of the same "
            "family as vip_subnet and lie inside it. Octavia allocates one "
            "from vip_subnet when omitted."
        ),
    )

    class Meta(LoadBalancerWritableSerializer.Meta):
        fields = LoadBalancerWritableSerializer.Meta.fields + (
            "tenant",
            "vip_subnet",
            "vip_address",
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
        )

    def validate_tenant(self, tenant):
        if not can_manage_project(self.context["request"], tenant.project):
            raise serializers.ValidationError(
                "You do not have permission to create load balancer for this tenant."
            )

        if tenant.state != CoreStates.OK:
            raise serializers.ValidationError(
                "Load balancer can be created only for tenant in OK state."
            )

        return tenant

    def validate(self, attrs):
        attrs = super().validate(attrs)
        tenant = attrs.get("tenant")
        subnet = attrs["vip_subnet"]
        if subnet.tenant_id != tenant.id:
            raise serializers.ValidationError(
                {"vip_subnet": _("Subnet must belong to the selected tenant.")}
            )
        if not subnet.backend_id:
            raise serializers.ValidationError(
                {
                    "vip_subnet": _(
                        "Subnet must be provisioned in the backend before creating a load balancer."
                    )
                }
            )
        if attrs.get("vip_address"):
            validate_address_in_subnet(attrs["vip_address"], subnet, "vip_address")
        attrs["project"] = tenant.project
        attrs["service_settings"] = tenant.service_settings
        return attrs


def validate_address_in_subnet(address_text, subnet, field_name):
    """Refuse an address that cannot live on the subnet.

    Octavia accepts such an address and only fails asynchronously, leaving an
    erred load balancer or member behind, so it is refused up front.
    """
    try:
        subnet_network = ip_network(subnet.cidr, strict=False)
    except ValueError:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The address cannot be checked because the CIDR of the "
                    "subnet is unknown."
                )
            }
        )
    address = ip_address(address_text)
    if address.version != subnet_network.version:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "An IPv%(address)s address cannot be placed on an "
                    "IPv%(subnet)s subnet."
                )
                % {"address": address.version, "subnet": subnet_network.version}
            }
        )
    if address not in subnet_network:
        raise serializers.ValidationError(
            {
                field_name: _("Address %(ip)s is not inside subnet %(cidr)s.")
                % {"ip": address_text, "cidr": subnet.cidr}
            }
        )


class OpenStackPoolSerializer(structure_serializers.BaseResourceSerializer):
    load_balancer_name = serializers.CharField(
        source="load_balancer.name", read_only=True
    )
    load_balancer_uuid = serializers.UUIDField(
        source="load_balancer.uuid", read_only=True
    )
    protocol = serializers.CharField(read_only=True)
    lb_algorithm = serializers.CharField(read_only=True)
    provisioning_status = serializers.CharField(read_only=True)
    operating_status = serializers.CharField(read_only=True)

    class Meta:
        model = models.Pool
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "load_balancer",
            "load_balancer_name",
            "load_balancer_uuid",
            "protocol",
            "lb_algorithm",
            "provisioning_status",
            "operating_status",
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openstack-pool-detail"},
            load_balancer={
                "lookup_field": "uuid",
                "view_name": "openstack-loadbalancer-detail",
            },
        )


def _validate_load_balancer(load_balancer, request):
    if not can_manage_project(request, load_balancer.project):
        raise serializers.ValidationError(
            "You do not have permission to create pool for this load balancer."
        )

    if load_balancer.state != CoreStates.OK:
        raise serializers.ValidationError(
            "Pool can be created only for load balancer in OK state."
        )

    if not load_balancer.backend_id:
        raise serializers.ValidationError(
            "Load balancer must be provisioned in the backend before creating a pool."
        )


class PoolWritableSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField()
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-pool-detail", lookup_field="uuid"
    )

    class Meta:
        model = models.Pool
        fields = (
            "url",
            "uuid",
            "name",
        )


class UpdatePoolSerializer(PoolWritableSerializer):
    pass


class CreatePoolSerializer(PoolWritableSerializer):
    protocol = serializers.ChoiceField(choices=LoadBalancerProtocols.choices)
    lb_algorithm = serializers.ChoiceField(
        choices=LoadBalancerAlgorithms.choices,
        default=LoadBalancerAlgorithms.SOURCE_IP_PORT,
        required=False,
    )

    class Meta(PoolWritableSerializer.Meta):
        fields = PoolWritableSerializer.Meta.fields + (
            "load_balancer",
            "protocol",
            "lb_algorithm",
        )
        extra_kwargs = dict(
            load_balancer={
                "lookup_field": "uuid",
                "view_name": "openstack-loadbalancer-detail",
            },
        )

    def validate_load_balancer(self, load_balancer):
        _validate_load_balancer(load_balancer, self.context["request"])
        return load_balancer

    def validate(self, attrs):
        attrs = super().validate(attrs)
        load_balancer = attrs["load_balancer"]
        lb_algorithm = attrs.get("lb_algorithm", "SOURCE_IP_PORT")
        if (
            load_balancer.provider == "ovn"
            and lb_algorithm not in models.OVN_SUPPORTED_LB_ALGORITHMS
        ):
            raise serializers.ValidationError(
                {
                    "lb_algorithm": _(
                        "OVN provider only supports the following algorithms: %s."
                    )
                    % ", ".join(models.OVN_SUPPORTED_LB_ALGORITHMS)
                }
            )
        attrs["project"] = load_balancer.project
        attrs["service_settings"] = load_balancer.service_settings
        return attrs


class OpenStackListenerSerializer(structure_serializers.BaseResourceSerializer):
    load_balancer_name = serializers.CharField(
        source="load_balancer.name", read_only=True
    )
    load_balancer_uuid = serializers.UUIDField(
        source="load_balancer.uuid", read_only=True
    )
    protocol = serializers.CharField(read_only=True)
    protocol_port = serializers.IntegerField(read_only=True)
    provisioning_status = serializers.CharField(read_only=True)
    operating_status = serializers.CharField(read_only=True)

    class Meta:
        model = models.Listener
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "load_balancer",
            "load_balancer_name",
            "load_balancer_uuid",
            "protocol",
            "protocol_port",
            "default_pool",
            "provisioning_status",
            "operating_status",
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "openstack-listener-detail"},
            load_balancer={
                "lookup_field": "uuid",
                "view_name": "openstack-loadbalancer-detail",
            },
            default_pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )


class ListenerWritableSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField(required=False)
    default_pool = serializers.HyperlinkedRelatedField(
        view_name="openstack-pool-detail",
        lookup_field="uuid",
        queryset=models.Pool.objects.all(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = models.Listener
        fields = ("name", "default_pool")
        extra_kwargs = dict(
            default_pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "default_pool" not in attrs:
            return attrs
        default_pool = attrs["default_pool"]

        if default_pool is None:
            return attrs

        if self.instance is not None:
            load_balancer = self.instance.load_balancer
        else:
            load_balancer = attrs.get("load_balancer")

        if default_pool.load_balancer_id != load_balancer.id:
            raise serializers.ValidationError(
                {
                    "default_pool": _(
                        "Default pool must belong to the same load balancer."
                    )
                }
            )

        if not default_pool.backend_id:
            raise serializers.ValidationError(
                {"default_pool": _("Default pool must be provisioned in the backend.")}
            )

        return attrs


class UpdateListenerSerializer(ListenerWritableSerializer):
    pass


class CreateListenerSerializer(ListenerWritableSerializer):
    protocol = serializers.ChoiceField(choices=LoadBalancerProtocols.choices)
    protocol_port = serializers.IntegerField(
        min_value=1, max_value=65535, help_text="Port on which the listener listens"
    )
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-listener-detail", lookup_field="uuid"
    )

    class Meta(ListenerWritableSerializer.Meta):
        fields = ListenerWritableSerializer.Meta.fields + (
            "url",
            "uuid",
            "load_balancer",
            "protocol",
            "protocol_port",
        )

        extra_kwargs = {
            **ListenerWritableSerializer.Meta.extra_kwargs,
            "load_balancer": {
                "lookup_field": "uuid",
                "view_name": "openstack-loadbalancer-detail",
            },
        }

    def validate_load_balancer(self, load_balancer):
        _validate_load_balancer(load_balancer, self.context["request"])
        return load_balancer

    def validate(self, attrs):
        attrs = super().validate(attrs)
        load_balancer = attrs["load_balancer"]
        attrs["project"] = load_balancer.project
        attrs["service_settings"] = load_balancer.service_settings
        return attrs


class OpenStackPoolMemberSerializer(structure_serializers.BaseResourceSerializer):
    pool_name = serializers.CharField(source="pool.name", read_only=True)
    pool_uuid = serializers.UUIDField(source="pool.uuid", read_only=True)
    load_balancer_uuid = serializers.UUIDField(
        source="pool.load_balancer.uuid", read_only=True
    )
    address = serializers.IPAddressField(read_only=True)
    protocol_port = serializers.IntegerField(read_only=True)
    subnet = serializers.HyperlinkedRelatedField(
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        read_only=True,
        allow_null=True,
    )
    weight = serializers.IntegerField(read_only=True)
    provisioning_status = serializers.CharField(read_only=True)
    operating_status = serializers.CharField(read_only=True)

    class Meta:
        model = models.PoolMember
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "pool",
            "pool_name",
            "pool_uuid",
            "load_balancer_uuid",
            "address",
            "protocol_port",
            "subnet",
            "weight",
            "provisioning_status",
            "operating_status",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "openstack-poolmember-detail",
            },
            pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )


class PoolMemberWritingSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField(required=False, allow_blank=True)
    weight = serializers.IntegerField(
        min_value=1, max_value=256, default=1, required=False
    )
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-poolmember-detail", lookup_field="uuid"
    )

    class Meta:
        model = models.PoolMember
        fields = (
            "url",
            "uuid",
            "name",
            "weight",
        )


class UpdatePoolMemberSerializer(PoolMemberWritingSerializer):
    pass


class CreatePoolMemberSerializer(PoolMemberWritingSerializer):
    address = serializers.IPAddressField()
    protocol_port = serializers.IntegerField(
        min_value=1,
        max_value=65535,
        help_text="Port on the backend server",
    )
    subnet = serializers.HyperlinkedRelatedField(
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        queryset=models.SubNet.objects.all(),
        required=True,
    )

    class Meta(PoolMemberWritingSerializer.Meta):
        fields = PoolMemberWritingSerializer.Meta.fields + (
            "pool",
            "address",
            "protocol_port",
            "subnet",
        )
        extra_kwargs = dict(
            pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )

    def validate_pool(self, pool):
        if not can_manage_project(self.context["request"], pool.project):
            raise serializers.ValidationError(
                "You do not have permission to create member for this pool."
            )

        if pool.state != CoreStates.OK:
            raise serializers.ValidationError(
                "Member can be created only for pool in OK state."
            )

        if not pool.backend_id:
            raise serializers.ValidationError(
                "Pool must be provisioned in the backend before creating a member."
            )

        return pool

    def validate_subnet(self, subnet):
        if not subnet.backend_id:
            raise serializers.ValidationError(
                _("Subnet must be provisioned in the backend before creating a member.")
            )
        return subnet

    def validate(self, attrs):
        attrs = super().validate(attrs)
        pool = attrs["pool"]
        subnet = attrs["subnet"]
        if subnet.tenant_id != pool.load_balancer.tenant_id:
            raise serializers.ValidationError(
                {
                    "subnet": _(
                        "Subnet must belong to the same tenant as the load balancer."
                    )
                }
            )
        # Only checked when the CIDR is known, so that a member can still be
        # added on a subnet whose CIDR was never recorded.
        if subnet.cidr:
            validate_address_in_subnet(attrs["address"], subnet, "address")
        load_balancer = pool.load_balancer
        # The OVN provider does not support mixing IPv4 and IPv6 between a load
        # balancer and its members; Octavia accepts such a member and the
        # provider fails it afterwards.
        if (load_balancer.provider or "ovn") == "ovn" and load_balancer.vip_address:
            vip_version = ip_address(load_balancer.vip_address).version
            member_version = ip_address(attrs["address"]).version
            if vip_version != member_version:
                raise serializers.ValidationError(
                    {
                        "address": _(
                            "The OVN load balancer provider does not support "
                            "mixing IP versions: the VIP of this load balancer "
                            "is IPv%(vip)s, the member address is IPv%(member)s."
                        )
                        % {"vip": vip_version, "member": member_version}
                    }
                )
        attrs["project"] = pool.project
        attrs["service_settings"] = pool.service_settings
        return attrs


class OpenStackHealthMonitorSerializer(structure_serializers.BaseResourceSerializer):
    pool_name = serializers.CharField(source="pool.name", read_only=True)
    pool_uuid = serializers.UUIDField(source="pool.uuid", read_only=True)
    load_balancer_uuid = serializers.UUIDField(
        source="pool.load_balancer.uuid", read_only=True
    )
    type = serializers.CharField(source="monitor_type", read_only=True)
    delay = serializers.IntegerField(read_only=True)
    timeout = serializers.IntegerField(read_only=True)
    max_retries = serializers.IntegerField(read_only=True)
    provisioning_status = serializers.CharField(read_only=True)
    operating_status = serializers.CharField(read_only=True)

    class Meta:
        model = models.HealthMonitor
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "pool",
            "pool_name",
            "pool_uuid",
            "load_balancer_uuid",
            "type",
            "delay",
            "timeout",
            "max_retries",
            "provisioning_status",
            "operating_status",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "openstack-healthmonitor-detail",
            },
            pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )


class HealthMonitorWritableSerializer(serializers.HyperlinkedModelSerializer):
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-healthmonitor-detail", lookup_field="uuid"
    )
    name = serializers.CharField(required=False, allow_blank=True)
    delay = serializers.IntegerField(
        min_value=1,
        help_text="Interval between health checks in seconds",
        default=5,
    )
    timeout = serializers.IntegerField(
        min_value=1, help_text="Time in seconds to timeout a health check", default=5
    )
    max_retries = serializers.IntegerField(
        min_value=1,
        max_value=10,
        default=3,
    )
    max_retries_down = serializers.IntegerField(
        min_value=1,
        max_value=10,
        default=3,
    )

    class Meta:
        model = models.HealthMonitor
        fields = (
            "url",
            "uuid",
            "name",
            "delay",
            "timeout",
            "max_retries",
            "max_retries_down",
        )


class UpdateHealthMonitorSerializer(HealthMonitorWritableSerializer):
    pass


class CreateHealthMonitorSerializer(HealthMonitorWritableSerializer):
    type = serializers.ChoiceField(
        choices=HealthMonitorTypes.choices, source="monitor_type"
    )

    class Meta(HealthMonitorWritableSerializer.Meta):
        fields = HealthMonitorWritableSerializer.Meta.fields + (
            "pool",
            "type",
        )
        extra_kwargs = dict(
            pool={
                "lookup_field": "uuid",
                "view_name": "openstack-pool-detail",
            },
        )

    def validate_pool(self, pool):
        if not can_manage_project(self.context["request"], pool.project):
            raise serializers.ValidationError(
                "You do not have permission to create health monitor for this pool."
            )

        if pool.state != CoreStates.OK:
            raise serializers.ValidationError(
                "Health monitor can be created only for pool in OK state."
            )

        if not pool.backend_id:
            raise serializers.ValidationError(
                "Pool must be provisioned in the backend before creating a health monitor."
            )

        if models.HealthMonitor.objects.filter(pool=pool).exists():
            raise serializers.ValidationError("Pool already has a health monitor.")

        return pool

    def validate(self, attrs):
        attrs = super().validate(attrs)
        pool = attrs["pool"]
        attrs["project"] = pool.project
        attrs["service_settings"] = pool.service_settings
        return attrs


class CreateRouterSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField()
    project = serializers.HyperlinkedRelatedField(
        view_name="project-detail",
        lookup_field="uuid",
        read_only=True,
    )
    service_settings = serializers.HyperlinkedRelatedField(
        view_name="servicesettings-detail",
        lookup_field="uuid",
        read_only=True,
    )
    uuid = serializers.UUIDField(read_only=True)
    url = serializers.HyperlinkedIdentityField(
        view_name="openstack-router-detail", lookup_field="uuid"
    )

    class Meta:
        model = models.Router
        fields = (
            "url",
            "uuid",
            "tenant",
            "name",
            "project",
            "service_settings",
        )
        extra_kwargs = dict(
            tenant={"lookup_field": "uuid", "view_name": "openstack-tenant-detail"},
        )

    def validate_tenant(self, tenant):
        if not can_manage_project(self.context["request"], tenant.project):
            raise serializers.ValidationError(
                "You do not have permission to create router for this tenant."
            )

        if tenant.state != CoreStates.OK:
            raise serializers.ValidationError(
                "Router can be created only for tenant in OK state."
            )

        return tenant

    def validate(self, attrs):
        attrs = super().validate(attrs)
        tenant = attrs.get("tenant")
        attrs["project"] = tenant.project
        attrs["service_settings"] = tenant.service_settings
        return attrs


class OpenStackNestedFloatingIPSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    subnet = serializers.HyperlinkedRelatedField(
        queryset=models.SubNet.objects.all(),
        source="port.subnet",
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
    )
    subnet_uuid = serializers.UUIDField(read_only=True, source="port.subnet.uuid")
    subnet_name = serializers.ReadOnlyField(source="port.subnet.name")
    subnet_description = serializers.ReadOnlyField(source="port.subnet.description")
    subnet_cidr = serializers.ReadOnlyField(source="port.subnet.cidr")
    port_fixed_ips = OpenStackFixedIpField(source="port.fixed_ips", read_only=True)

    class Meta:
        model = models.FloatingIP
        fields = (
            "url",
            "uuid",
            "address",
            "port_fixed_ips",
            "port_mac_address",
            "subnet",
            "subnet_uuid",
            "subnet_name",
            "subnet_description",
            "subnet_cidr",
        )
        read_only_fields = (
            "address",
            "port_fixed_ips",
            "port_mac_address",
        )
        related_paths = {"port": ("fixed_ips", "mac_address")}
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "openstack-fip-detail"},
        }


class OpenStackCreateFloatingIPSerializer(serializers.Serializer):
    url = serializers.HyperlinkedRelatedField(
        queryset=models.FloatingIP.objects.all(),
        view_name="openstack-fip-detail",
        lookup_field="uuid",
        required=False,
    )
    ip_address = serializers.IPAddressField(
        required=False,
        help_text="Existing floating IP address in selected OpenStack tenant to be assigned to new virtual machine",
    )
    subnet = serializers.HyperlinkedRelatedField(
        queryset=models.SubNet.objects.all(),
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
    )
    external_network = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text=(
            "Backend ID of the external network a new floating IP is allocated "
            "from. It must be the uplink of a router connected to the subnet. "
            "When omitted, the uplink of the router on the subnet's gateway IP "
            "is used, falling back to the tenant's external network."
        ),
    )

    def to_internal_value(self, data):
        # Run standard field-level validation and conversion first
        validated_data = super().to_internal_value(data)

        # Perform object-level validation that was previously in the `validate` method.
        if validated_data.get("url") and validated_data.get("ip_address"):
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "Please specify floating IP URL or IP address, not both"
                    ]
                }
            )

        # Process the validated data to find the floating IP and subnet
        subnet: models.SubNet = validated_data["subnet"]
        ip_address = validated_data.get("ip_address")

        # After conversion, the HyperlinkedRelatedField stores the object under its field name 'url'.
        floating_ip = validated_data.get("url")

        if not floating_ip and ip_address:
            try:
                floating_ip = models.FloatingIP.objects.get(
                    tenant=subnet.tenant, address=ip_address
                )
            except models.FloatingIP.DoesNotExist:
                # If IP does not exist in the database, a new one should be allocated.
                # We pass here, so `floating_ip` remains None, signaling allocation.
                pass

        external_network_id = validated_data.get("external_network", "")
        if floating_ip and external_network_id:
            raise serializers.ValidationError(
                {
                    "external_network": [
                        gettext(
                            "External network can only be chosen for a new floating IP."
                        )
                    ]
                }
            )

        # The view expects a FloatingIPSpec item
        return (floating_ip, subnet, external_network_id)


class OpenStackUsageStatsSerializer(serializers.Serializer):
    shared = serializers.BooleanField()
    service_provider = serializers.ListField(child=serializers.CharField())


class OpenStackUsageStatsResponseSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    running_instances_count = serializers.IntegerField(read_only=True)
    created_instances_count = serializers.IntegerField(read_only=True)


class BaseAvailabilityZoneSerializer(structure_serializers.BasePropertySerializer):
    settings = serializers.HyperlinkedRelatedField(
        queryset=structure_models.ServiceSettings.objects.all(),
        view_name="servicesettings-detail",
        lookup_field="uuid",
        allow_null=True,
        required=False,
    )

    class Meta(structure_serializers.BasePropertySerializer.Meta):
        fields = ("url", "uuid", "name", "settings", "available")
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "settings": {"lookup_field": "uuid"},
        }


class OpenStackVolumeAvailabilityZoneSerializer(BaseAvailabilityZoneSerializer):
    class Meta(BaseAvailabilityZoneSerializer.Meta):
        model = models.VolumeAvailabilityZone


class OpenStackVolumeSerializer(structure_serializers.BaseResourceSerializer):
    action_details = serializers.JSONField(read_only=True)
    metadata = serializers.JSONField(read_only=True)
    instance_name = serializers.ReadOnlyField(source="instance.name")
    type_name = serializers.CharField(
        source="type.name", read_only=True, allow_null=True
    )
    availability_zone_name = serializers.CharField(
        source="availability_zone.name", read_only=True, allow_null=True
    )
    tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        queryset=models.Tenant.objects.filter(is_managed=True),
    )
    service_settings = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="servicesettings-detail",
        lookup_field="uuid",
    )
    tenant_uuid = serializers.UUIDField(read_only=True, source="tenant.uuid")
    extend_enabled = serializers.BooleanField(read_only=True)

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Volume
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "source_snapshot",
            "size",
            "bootable",
            "metadata",
            "image",
            "image_metadata",
            "image_name",
            "type",
            "type_name",
            "runtime_state",
            "availability_zone",
            "availability_zone_name",
            "device",
            "action",
            "action_details",
            "instance",
            "instance_name",
            "tenant",
            "tenant_uuid",
            "extend_enabled",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "image_metadata",
                "image_name",
                "source_snapshot",
                "runtime_state",
                "device",
                "metadata",
                "action",
                "instance",
            )
        )
        protected_fields = (
            structure_serializers.BaseResourceSerializer.Meta.protected_fields
            + (
                "size",
                "image",
                "type",
                "availability_zone",
                "tenant",
            )
        )
        extra_kwargs = dict(
            instance={
                "lookup_field": "uuid",
                "view_name": "openstack-instance-detail",
            },
            image={"lookup_field": "uuid", "view_name": "openstack-image-detail"},
            source_snapshot={
                "lookup_field": "uuid",
                "view_name": "openstack-snapshot-detail",
            },
            type={
                "lookup_field": "uuid",
                "view_name": "openstack-volume-type-detail",
            },
            availability_zone={
                "lookup_field": "uuid",
                "view_name": "openstack-volume-availability-zone-detail",
            },
            size={"required": False, "allow_null": True},
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)

        if self.instance is None:
            # image validation
            image = attrs.get("image")
            tenant: models.Tenant = attrs["tenant"]
            if image and not is_image_valid_for_tenant(image, tenant):
                raise serializers.ValidationError(
                    {"image": _("Image is not visible in tenant.")}
                )
            # snapshot & size validation
            size = attrs.get("size")
            snapshot = attrs.get("snapshot")
            if not size and not snapshot:
                raise serializers.ValidationError(
                    _("Snapshot or size should be defined")
                )
            if size and snapshot:
                raise serializers.ValidationError(
                    _("It is impossible to define both snapshot and size")
                )
            # image & size validation
            size = size or snapshot.size
            if image and image.min_disk > size:
                raise serializers.ValidationError(
                    {
                        "size": _(
                            "Volume size should be equal or greater than %s for selected image"
                        )
                        % image.min_disk
                    }
                )
            # type validation
            volume_type = attrs.get("type")
            if volume_type and not is_volume_type_valid_for_tenant(volume_type, tenant):
                raise serializers.ValidationError(
                    {"type": _("Volume type is not visible in tenant.")}
                )

            availability_zone = attrs.get("availability_zone")
            if availability_zone and availability_zone.tenant != tenant:
                raise serializers.ValidationError(
                    _("Availability zone must belong to the same tenant.")
                )
            if availability_zone and not availability_zone.available:
                raise serializers.ValidationError(_("Zone is not available."))
            if (
                not availability_zone
                and settings.WALDUR_OPENSTACK["REQUIRE_AVAILABILITY_ZONE"]
            ):
                if (
                    models.VolumeAvailabilityZone.objects.filter(tenant=tenant).count()
                    > 0
                ):
                    raise serializers.ValidationError(
                        _("Availability zone is mandatory.")
                    )

        return attrs

    def create(self, validated_data):
        if not validated_data.get("size"):
            validated_data["size"] = validated_data["snapshot"].size
        if validated_data.get("image"):
            validated_data["image_name"] = validated_data["image"].name
        validated_data["service_settings"] = validated_data["tenant"].service_settings
        return super().create(validated_data)


class OpenStackVolumeExtendSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Volume  # ty: ignore[incompatible-mutable-override]

    disk_size = serializers.IntegerField(min_value=1, label="Disk size")

    def validate_disk_size(self, disk_size):
        if disk_size < self.instance.size + 1024:
            raise serializers.ValidationError(
                _("Disk size should be greater or equal to %s")
                % (self.instance.size + 1024)
            )
        return disk_size

    @transaction.atomic
    def update(self, instance: models.Volume, validated_data):
        new_size = validated_data["disk_size"]

        instance.tenant.add_quota_usage(
            "storage", new_size - instance.size, validate=True
        )
        if instance.type:
            key = volume_type_name_to_quota_name(instance.type.name)
            delta = (new_size - instance.size) / 1024
            instance.tenant.add_quota_usage(key, delta, validate=True)

        instance.size = new_size
        instance.save(update_fields=["size"])
        return instance


class VolumeAttachSerializer(
    structure_serializers.PermissionFieldFilteringMixin,
    serializers.HyperlinkedModelSerializer,
):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Volume  # ty: ignore[incompatible-mutable-override]

    class Meta:
        model = models.Volume
        fields = ["instance"]
        extra_kwargs = dict(
            instance={
                "required": True,
                "allow_null": False,
                "view_name": "openstack-instance-detail",
                "lookup_field": "uuid",
            }
        )

    def get_filtered_field_names(self):
        return ("instance",)

    def validate_instance(self, instance):
        States, RuntimeStates = (
            CoreStates,
            models.Instance.RuntimeStates,
        )
        if instance.state != States.OK or instance.runtime_state not in (
            RuntimeStates.SHUTOFF,
            RuntimeStates.ACTIVE,
        ):
            raise serializers.ValidationError(
                _(
                    "Volume can be attached only to shutoff or active instance in OK state."
                )
            )
        volume = self.instance
        if (
            instance.service_settings != volume.service_settings
            or instance.project != volume.project
        ):
            raise serializers.ValidationError(
                _("Volume and instance should belong to the same service and project.")
            )
        if volume.availability_zone and instance.availability_zone:
            valid_zones = get_valid_availability_zones(volume)
            if (
                valid_zones
                and valid_zones.get(instance.availability_zone.name)
                != volume.availability_zone.name
            ):
                raise serializers.ValidationError(
                    _(
                        "Volume cannot be attached to virtual machine related to the other availability zone."
                    )
                )
        return instance


class OpenStackVolumeRetypeSerializer(serializers.HyperlinkedModelSerializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Volume  # ty: ignore[incompatible-mutable-override]

    class Meta:
        model = models.Volume
        fields = ["type"]

    type = serializers.HyperlinkedRelatedField(
        view_name="openstack-volume-type-detail",
        queryset=models.VolumeType.objects.all(),
        lookup_field="uuid",
        allow_null=False,
        required=True,
    )

    def validate_type(self, volume_type: models.VolumeType):
        volume: models.Volume = self.instance
        if volume_type == volume.type:
            raise serializers.ValidationError(_("Volume already has requested type."))
        if not is_volume_type_valid_for_tenant(volume_type, volume.tenant):
            raise serializers.ValidationError(
                _("Volume type is not visible in tenant.")
            )
        return volume_type

    @transaction.atomic
    def update(self, instance: models.Volume, validated_data):
        old_type = instance.type
        new_type: models.VolumeType = validated_data.get("type")

        if old_type:
            instance.tenant.add_quota_usage(
                volume_type_name_to_quota_name(old_type.name),
                -1 * instance.size / 1024,
                validate=True,
            )
        if new_type:
            instance.tenant.add_quota_usage(
                volume_type_name_to_quota_name(new_type.name),
                instance.size / 1024,
                validate=True,
            )

        return super().update(instance, validated_data)


class OpenStackSnapshotRestorationSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    name = serializers.CharField(write_only=True, help_text=_("New volume name."))
    description = serializers.CharField(
        required=False, help_text=_("New volume description.")
    )
    volume_state = serializers.CharField(
        read_only=True, source="volume.get_state_display"
    )

    class Meta:
        model = models.SnapshotRestoration
        fields = (
            "uuid",
            "created",
            "name",
            "description",
            "volume",
            "volume_name",
            "volume_state",
            "volume_runtime_state",
            "volume_size",
            "volume_device",
        )
        read_only_fields = ("uuid", "created", "volume")
        related_paths = {"volume": ("name", "state", "runtime_state", "size", "device")}
        extra_kwargs = dict(
            volume={
                "lookup_field": "uuid",
                "view_name": "openstack-volume-detail",
            },
        )

    @transaction.atomic
    def create(self, validated_data):
        snapshot = self.context["view"].get_object()
        validated_data["snapshot"] = snapshot
        description = (
            validated_data.pop("description", None)
            or "Restored from snapshot %s" % snapshot.name
        )

        volume = models.Volume(
            source_snapshot=snapshot,
            service_settings=snapshot.service_settings,
            tenant=snapshot.tenant,
            project=snapshot.project,
            name=validated_data.pop("name"),
            description=description,
            size=snapshot.size,
        )

        if snapshot.source_volume:
            volume.type = snapshot.source_volume.type

        volume.save()
        volume.increase_backend_quotas_usage(validate=True)
        validated_data["volume"] = volume

        return super().create(validated_data)


class OpenStackSnapshotBackupSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class OpenStackSnapshotSerializer(structure_serializers.BaseResourceActionSerializer):
    source_volume_name = serializers.ReadOnlyField(source="source_volume.name")
    action_details = serializers.JSONField(read_only=True)
    metadata = serializers.JSONField(required=False)
    restorations = OpenStackSnapshotRestorationSerializer(many=True, read_only=True)
    backups = OpenStackSnapshotBackupSerializer(many=True, read_only=True)

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Snapshot
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "source_volume",
            "size",
            "metadata",
            "runtime_state",
            "source_volume_name",
            "action",
            "action_details",
            "restorations",
            "backups",
            "kept_until",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "size",
                "source_volume",
                "metadata",
                "runtime_state",
                "action",
                "service_settings",
                "project",
            )
        )
        extra_kwargs = dict(
            source_volume={
                "lookup_field": "uuid",
                "view_name": "openstack-volume-detail",
            },
            **structure_serializers.BaseResourceSerializer.Meta.extra_kwargs,
        )

    def validate(self, attrs):
        # Skip validation on update
        if self.instance:
            return attrs

        attrs["source_volume"] = source_volume = self.context["view"].get_object()
        attrs["service_settings"] = source_volume.service_settings
        attrs["tenant"] = source_volume.tenant
        attrs["project"] = source_volume.project
        attrs["size"] = source_volume.size
        return super().validate(attrs)


class OpenStackNestedVolumeSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
    structure_serializers.BasicResourceSerializer,
):
    state = serializers.CharField(read_only=True, source="get_state_display")
    type_name = serializers.CharField(
        source="type.name", read_only=True, allow_null=True
    )

    class Meta:
        model = models.Volume
        fields = (
            "url",
            "uuid",
            "name",
            "image_name",
            "state",
            "bootable",
            "size",
            "device",
            "resource_type",
            "type",
            "type_name",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "type": {
                "lookup_field": "uuid",
                "view_name": "openstack-volume-type-detail",
            },
        }


class NestedSecurityGroupRuleSerializer(BaseSecurityGroupRuleSerializer):
    class Meta(BaseSecurityGroupRuleSerializer.Meta):
        model = models.SecurityGroupRule
        fields = BaseSecurityGroupRuleSerializer.Meta.fields + ("id",)

    def to_internal_value(self, data):
        # Return exist security group as internal value if id is provided
        if "id" in data:
            try:
                return models.SecurityGroupRule.objects.get(id=data["id"])
            except models.SecurityGroup.DoesNotExist:
                raise serializers.ValidationError(
                    _("Security group with id %s does not exist") % data["id"]
                )
        else:
            internal_data = super().to_internal_value(data)
            return models.SecurityGroupRule(**internal_data)


class OpenStackNestedSecurityGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    rules = NestedSecurityGroupRuleSerializer(
        many=True,
        read_only=True,
    )
    state = serializers.CharField(read_only=True, source="get_state_display")

    class Meta:
        model = models.SecurityGroup
        fields = ("url", "name", "rules", "description", "state")
        read_only_fields = ("name", "rules", "description", "state")
        extra_kwargs = {"url": {"lookup_field": "uuid"}}


class OpenStackSecurityGroupHyperlinkSerializer(serializers.Serializer):
    url = serializers.HyperlinkedRelatedField(
        queryset=models.SecurityGroup.objects.all(),
        view_name="openstack-sgp-detail",
        lookup_field="uuid",
    )

    def to_internal_value(self, data):
        return super().to_internal_value(data)["url"]


class OpenStackServerGroupHyperlinkSerializer(serializers.Serializer):
    url = serializers.HyperlinkedRelatedField(
        queryset=models.ServerGroup.objects.all(),
        view_name="openstack-server-group-detail",
        lookup_field="uuid",
    )

    def to_internal_value(self, data):
        return super().to_internal_value(data)["url"]


class OpenStackNestedServerGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    state = serializers.CharField(read_only=True, source="get_state_display")

    class Meta:
        model = models.ServerGroup
        fields = ("url", "name", "policy", "state")
        read_only_fields = ("name", "policy", "state")
        extra_kwargs = {"url": {"lookup_field": "uuid"}}


def _request(serializer):
    """The request the serializer was built with, if any."""
    return serializer.context.get("request") if serializer.context else None


def _request_user(serializer):
    """The requesting user, when the serializer was built with a request."""
    request = _request(serializer)
    return getattr(request, "user", None) if request else None


def _validate_pinned_addresses(ports, tenant, request):
    """Choosing an address on someone else's network requires owning it.

    Neutron's ``create_port:fixed_ips:ip_address`` rule is admin-or-network-owner:
    a tenant handed a network through an RBAC policy may attach to it and may let
    Neutron allocate an address, but may not pick one. Waldur creates every port
    through its admin session, so that restriction is not enforced for us and has
    to be applied here, or a share recipient could claim an address in the
    owner's network.

    Only cross-tenant networks are checked. Pinning inside your own tenant is
    what Neutron already permits to the owner, and is left untouched.
    """
    for port in ports:
        fixed_ips = port.fixed_ips or []
        if not any(fixed_ip.get("ip_address") for fixed_ip in fixed_ips):
            continue
        if port.subnet.tenant_id == tenant.id:
            continue
        network = port.subnet.network
        if can_manage_network_project(request, network):
            continue
        raise serializers.ValidationError(
            {
                "ports": _(
                    "Cannot assign a specific IP address in network %s: it belongs "
                    "to another tenant. Omit ip_address to let OpenStack allocate "
                    "one, or ask an administrator of that network's project."
                )
                % network
            }
        )


def _validate_port_security_of_shared_ports(ports, tenant, request):
    """Turning port security off on someone else's network requires owning it.

    Neutron's ``create_port:port_security_enabled`` rule is admin-or-network-owner,
    like choosing an address (`_validate_pinned_addresses`), and for the same
    reason: without it a tenant on a shared segment could spoof the others.
    """
    for port in ports:
        if port.port_security_enabled is not False:
            continue
        if port.subnet.tenant_id == tenant.id:
            continue
        network = port.subnet.network
        if can_manage_network_project(request, network):
            continue
        raise serializers.ValidationError(
            {
                "ports": _(
                    "Cannot disable port security in network %s: it belongs to "
                    "another tenant. Keep port security on, or ask an "
                    "administrator of that network's project."
                )
                % network
            }
        )


def _validate_instance_ports(ports, tenant, instance=None, request=None):
    """- make sure that ports belong to specified setting;
    - make sure that ports does not connect to the same subnet twice;
    - make sure that referenced existing ports are attachable to the instance;
    - make sure a pinned address is only chosen on a network the user owns.
    """
    if not ports:
        return
    subnets = []
    for port in ports:
        # Only an existing port can lack a subnet. The checks below and the
        # update of the instance's ports both go by the subnet.
        if port.subnet is None:
            raise serializers.ValidationError(
                {"ports": _("Port %s does not have a subnet.") % port}
            )
        subnets.append(port.subnet)
    # An RBAC policy shares one network, not everything its owner happens to own.
    # Collecting the owning tenants instead let a single share widen access to
    # every other network belonging to that tenant, so match on the shared
    # network, the way Tenant.available_subnets already does.
    # Shared as external, a network takes no ports: see Tenant.shared_network_ids.
    shared_network_ids = set(tenant.shared_network_ids)

    def reachable(network_id, owner_tenant_id):
        return owner_tenant_id == tenant.id or network_id in shared_network_ids

    for subnet in subnets:
        if not reachable(subnet.network_id, subnet.tenant_id):
            message = (
                _(
                    "Subnet %s does not belong to the same tenant as instance, "
                    "and its network is not shared with it as access_as_shared."
                )
                % subnet
            )
            raise serializers.ValidationError({"ports": message})

    instance_pk = instance.pk if instance is not None else None
    for port in ports:
        if not port.pk:
            continue
        if not reachable(port.network_id, port.tenant_id):
            raise serializers.ValidationError(
                {
                    "ports": _(
                        "Port %s does not belong to the same tenant as instance, "
                        "and its network is not shared with it as access_as_shared."
                    )
                    % port
                }
            )
        same_instance = instance_pk is not None and port.instance_id == instance_pk
        if port.instance_id and not same_instance:
            raise serializers.ValidationError(
                {"ports": _("Port %s is already attached to another instance.") % port}
            )
        # Skip device_owner check for ports already attached to the same instance —
        # OpenStack assigns device_owner="compute:nova" to attached VM ports, and we
        # want to allow re-referencing them in update_ports.
        if port.device_owner and not same_instance:
            raise serializers.ValidationError(
                {
                    "ports": _(
                        "Port %(port)s cannot be attached because it is owned by %(owner)s."
                    )
                    % {"port": port, "owner": port.device_owner}
                }
            )

    pairs = [(port.subnet, port.backend_id) for port in ports]
    duplicates = [
        subnet for subnet, count in collections.Counter(pairs).items() if count > 1
    ]
    if duplicates:
        raise serializers.ValidationError(
            _("It is impossible to connect to subnet %s twice.") % duplicates[0][0]
        )

    _validate_pinned_addresses(ports, tenant, request)
    _validate_port_security_of_shared_ports(ports, tenant, request)


def _validate_instance_security_groups(security_groups, tenant):
    """Make sure that security_group belong to specific tenant."""
    for security_group in security_groups:
        if security_group.tenant != tenant:
            error = _(
                "Security group %s does not belong to the same tenant as instance."
            )
            raise serializers.ValidationError(
                {"security_groups": error % security_group.name}
            )


def _validate_instance_server_group(server_group, tenant):
    """Make sure that server_group belong to specified tenant."""

    if server_group and server_group.tenant != tenant:
        error = _("Server group %s does not belong to the same tenant as instance.")
        raise serializers.ValidationError({"server_group": error % server_group.name})


def _validate_floating_ip_can_be_allocated(
    tenant: models.Tenant, field=None, external_network_id: str | None = None
):
    """Refuse up front an allocation that Neutron is known to reject later.

    Without this, the request is accepted and the floating IP ends up ERRED.
    The network is `external_network_id` when given, else the tenant's.
    """
    message = get_no_ipv4_external_network_message(tenant, external_network_id)
    if message is None:
        return
    raise serializers.ValidationError({field: message} if field else message)


def _is_external_network_visible(tenant: models.Tenant, external_network_id, request):
    """Whether the caller may have floating IPs allocated from this network.

    Non-shared external networks are provider-internal pools; a consumer must
    not reach one indirectly through a router whose gateway points at it.
    """
    if request is None:
        return False
    if (
        get_tenant_external_networks(tenant, request)
        .filter(backend_id=external_network_id)
        .exists()
    ):
        return True
    return models.Network.objects.filter(
        service_settings=tenant.service_settings,
        backend_id=external_network_id,
        rbac_policies__target_tenant=tenant,
        rbac_policies__policy_type=models.NetworkRBACPolicy.NetworkShareType.EXTERNAL,
    ).exists()


def _offered_external_networks(tenant: models.Tenant):
    """A predicate telling whether the provider has designated a network for
    the tenant's floating IPs: the tenant's own network, the default external
    network of its organization on this cloud (or the cloud's, when the
    organization has none), a network shared with every project, or one
    shared to this tenant as external over RBAC.

    External networks are usually `router:external` without Neutron's
    `shared` flag -- sharing would also let every project put ports on them --
    so the provider's defaults count as designated too. A tenant pinned to a
    network of its own may still use the cloud's default through a router on
    its subnet: that is the provider's general pool, not an internal one.

    The same for every caller, so that the network a subnet's routers lead to
    does not depend on who submits or processes the request -- a marketplace
    order is validated as the consumer but executed as whoever approves it.
    The defaults are resolved once and each answer is cached, since the
    predicate is asked once per candidate router.
    """
    designated = {
        get_tenant_own_external_network_id(tenant),
        get_designated_external_network(tenant)[0],
    } - {""}
    settings = tenant.service_settings
    answers: dict[str, bool] = {}

    def is_offered(external_network_id) -> bool:
        if not external_network_id:
            return False
        if external_network_id in designated:
            return True
        if external_network_id not in answers:
            answers[external_network_id] = (
                models.ExternalNetwork.objects.filter(
                    settings=settings,
                    backend_id=external_network_id,
                    is_shared=True,
                ).exists()
                or models.Network.objects.filter(
                    service_settings=settings,
                    backend_id=external_network_id,
                    rbac_policies__target_tenant=tenant,
                    rbac_policies__policy_type=models.NetworkRBACPolicy.NetworkShareType.EXTERNAL,
                ).exists()
            )
        return answers[external_network_id]

    return is_offered


def _is_external_network_offered(tenant: models.Tenant, external_network_id):
    return _offered_external_networks(tenant)(external_network_id)


def _validate_instance_floating_ips(
    floating_ips_with_subnets: FloatingIPSpec,
    tenant: models.Tenant,
    instance_subnets,
    request=None,
) -> FloatingIPSpec:
    """Validate the requested floating IPs and return them with the external
    network of each new one resolved, so creation uses the network that was
    checked here instead of resolving it again."""
    resolved: FloatingIPSpec = []
    for floating_ip, subnet, requested_network_id in floating_ips_with_subnets:
        if not subnet.is_connected:
            message = gettext("SubNet %s is not connected to router.") % subnet
            raise serializers.ValidationError({"floating_ips": message})
        if subnet not in instance_subnets:
            message = gettext("SubNet %s is not connected to instance.") % subnet
            raise serializers.ValidationError({"floating_ips": message})
        if not floating_ip:
            # Only a new allocation touches the external network; an existing
            # floating IP chosen by URL or address is already allocated. The
            # network is the one the subnet's routers reach, which is the
            # tenant's own unless the subnet sits on a router with another uplink.
            if requested_network_id:
                if requested_network_id not in get_subnet_external_network_ids(
                    subnet, tenant
                ):
                    message = gettext(
                        "External network %(network)s is not the uplink of a "
                        "router connected to subnet %(subnet)s."
                    ) % {"network": requested_network_id, "subnet": subnet}
                    raise serializers.ValidationError({"floating_ips": message})
                if not _is_external_network_offered(
                    tenant, requested_network_id
                ) and not _is_external_network_visible(
                    tenant, requested_network_id, request
                ):
                    message = (
                        gettext(
                            "External network %s is not available to you for "
                            "floating IP allocation."
                        )
                        % requested_network_id
                    )
                    raise serializers.ValidationError({"floating_ips": message})
                external_network_id = requested_network_id
            else:
                # A router whose uplink is not offered to consumers -- a
                # provider-internal pool set as a gateway by the provider, or
                # before such gateways were restricted -- is skipped, so the
                # subnet cannot be used to reach that pool indirectly. Judged
                # the same for every caller: staff who want that pool name it.
                external_network_id = get_subnet_external_network_id(
                    subnet,
                    tenant,
                    is_usable=_offered_external_networks(tenant),
                )
            if not external_network_id:
                raise serializers.ValidationError(
                    gettext(
                        "Please specify tenant external network to perform floating IP operations."
                    )
                )
            _validate_floating_ip_can_be_allocated(
                tenant, field="floating_ips", external_network_id=external_network_id
            )
            resolved.append((None, subnet, external_network_id))
            continue
        if floating_ip.state == CoreStates.CREATION_SCHEDULED:
            message = gettext(
                "Floating IP %s is already booked for another instance creation"
            )
            raise serializers.ValidationError({"floating_ips": message % floating_ip})
        if floating_ip.tenant != tenant:
            message = gettext(
                "Floating IP %s does not belong to the same tenant as instance."
            )
            raise serializers.ValidationError({"floating_ips": message % floating_ip})
        # Whether a router connects the floating IP's network to the subnet is
        # left to Neutron: Waldur's copy of router gateways is only as fresh as
        # the last pull, and refusing on it would block a valid association
        # after a gateway change made outside Waldur.
        resolved.append((floating_ip, subnet, ""))

    subnets = [subnet for _, subnet, _ in floating_ips_with_subnets]
    duplicates = [
        subnet for subnet, count in collections.Counter(subnets).items() if count > 1
    ]
    if duplicates:
        raise serializers.ValidationError(
            gettext("It is impossible to use subnet %s twice.") % duplicates[0]
        )
    return resolved


def _validate_instance_name(data, max_len=255):
    """Copy paste from https://github.com/openstack/neutron-lib/blob/master/neutron_lib/api/validators/dns.py#L23"""

    # allow data to be lowercase. Internally OpenStack allows more flexibility
    # with hostnames as sanitizing happens, but we are more strict and want to preserve name <-> hostname mapping
    # https://github.com/openstack/nova/blob/e80300ac20388890539a7f709e526a0a5ba8e63d/nova/utils.py#L388

    DNS_LABEL_REGEX = "^([a-zA-Z0-9-]{1,63})$"
    try:
        # A trailing period is allowed to indicate that a name is fully
        # qualified per RFC 1034 (page 7).
        trimmed = data[:-1] if data.endswith(".") else data
        if len(trimmed) > max_len:
            raise TypeError(
                _("'%(trimmed)s' exceeds the %(maxlen)s character FQDN limit")
                % {"trimmed": trimmed, "maxlen": max_len}
            )
        labels = trimmed.split(".")
        for label in labels:
            if not label:
                raise TypeError(_("Encountered an empty component"))
            if label.endswith("-") or label.startswith("-"):
                raise TypeError(
                    _("Name '%s' must not start or end with a hyphen") % label
                )
            if not re.match(DNS_LABEL_REGEX, label):
                raise TypeError(
                    _(
                        "Name '%s' must be 1-63 characters long, each of "
                        "which can only be alphanumeric or a hyphen"
                    )
                    % label
                )
        # RFC 1123 hints that a TLD can't be all numeric. last is a TLD if
        # it's an FQDN.
        if len(labels) > 1 and re.match("^[0-9]+$", labels[-1]):
            raise TypeError(_("TLD '%s' must not be all numeric") % labels[-1])
    except TypeError as e:
        msg = _("'%(data)s' not a valid PQDN or FQDN. Reason: %(reason)s") % {
            "data": data,
            "reason": e,
        }
        raise serializers.ValidationError({"name": msg})


def _connect_floating_ip_to_instance(
    floating_ip: models.FloatingIP | None,
    subnet: models.SubNet,
    instance: models.Instance,
    external_network_id: str = "",
):
    """Connect floating IP to instance via specified subnet.
    If floating IP is not defined - take existing free one or create a new one.
    """
    # The floating IP is the instance's, not the subnet's: on a subnet shared
    # over RBAC the subnet belongs to another tenant -- possibly one Waldur does
    # not manage -- while the address is allocated in, and billed to, the project
    # whose port it is associated with.
    if not floating_ip:
        # Only a new allocation needs a network. Validation resolves it from
        # the subnet's routers and passes it in; resolving here is the fallback
        # for callers that skip validation.
        external_network_id = external_network_id or get_subnet_external_network_id(
            subnet,
            instance.tenant,
            is_usable=_offered_external_networks(instance.tenant),
        )
        if not core_utils.is_uuid_like(external_network_id):
            raise serializers.ValidationError(
                gettext(
                    "Service provider does not have valid value of external_network_id"
                )
            )
        floating_ip = (
            models.FloatingIP.objects.filter(
                port__isnull=True,
                tenant=instance.tenant,
                backend_network_id=external_network_id,
            )
            .exclude(backend_id="")
            .first()
        )
        if not floating_ip:
            floating_ip = models.FloatingIP(
                tenant=instance.tenant,
                backend_network_id=external_network_id,
                service_settings=instance.service_settings,
                project=instance.project,
            )
            floating_ip.increase_backend_quotas_usage(validate=True)
    if floating_ip.backend_id:
        floating_ip.state = CoreStates.UPDATE_SCHEDULED
    floating_ip.port = models.Port.objects.filter(
        instance=instance, subnet=subnet
    ).first()
    floating_ip.save()
    return floating_ip


class OpenStackInstanceAvailabilityZoneSerializer(BaseAvailabilityZoneSerializer):
    class Meta(BaseAvailabilityZoneSerializer.Meta):
        model = models.InstanceAvailabilityZone


class OpenStackDataVolumeSerializer(serializers.Serializer):
    size = serializers.IntegerField()
    volume_type = serializers.HyperlinkedRelatedField(
        view_name="openstack-volume-type-detail",
        queryset=models.VolumeType.objects.all(),
        lookup_field="uuid",
        allow_null=True,
        required=False,
    )


# Nova rejects metadata beyond these limits with a 400 of its own; validate
# upfront so the order fails fast with a field-level message instead of erring
# in the middle of provisioning.
NOVA_METADATA_MAX_ENTRIES = 128
NOVA_METADATA_MAX_LENGTH = 255


class NovaMetadataValueField(serializers.CharField):
    """CharField that refuses non-string values and preserves them verbatim.

    DRF's CharField happily coerces numbers and would turn ``{"port": 8080}``
    into ``{"port": "8080"}``. Nova metadata is string-to-string, so reject the
    input instead of silently changing its type. Whitespace trimming is off for
    the same reason: Nova stores the value as given, so a trimmed value would
    read back differently from what the client sent.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("trim_whitespace", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


def validate_nova_metadata(value):
    if len(value) > NOVA_METADATA_MAX_ENTRIES:
        raise serializers.ValidationError(
            _("At most %(limit)s metadata entries are allowed, got %(count)s.")
            % {"limit": NOVA_METADATA_MAX_ENTRIES, "count": len(value)}
        )
    for key in value:
        if not key:
            raise serializers.ValidationError(_("Metadata key must not be empty."))
        if len(key) > NOVA_METADATA_MAX_LENGTH:
            raise serializers.ValidationError(
                _("Metadata key %(key)s exceeds %(limit)s characters.")
                % {"key": key[:50] + "...", "limit": NOVA_METADATA_MAX_LENGTH}
            )


def build_nova_metadata_field(**kwargs):
    kwargs.setdefault(
        "help_text",
        _(
            "Nova instance metadata as string-to-string pairs. "
            "At most %(entries)s entries; keys and values up to %(length)s characters."
        )
        % {
            "entries": NOVA_METADATA_MAX_ENTRIES,
            "length": NOVA_METADATA_MAX_LENGTH,
        },
    )
    return serializers.DictField(
        child=NovaMetadataValueField(
            max_length=NOVA_METADATA_MAX_LENGTH, allow_blank=True
        ),
        validators=[validate_nova_metadata],
        **kwargs,
    )


class OpenStackInstanceSerializer(structure_serializers.VirtualMachineSerializer):
    service_settings = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="servicesettings-detail",
        lookup_field="uuid",
        help_text=_("OpenStack provider settings"),
    )

    tenant = serializers.HyperlinkedRelatedField(
        view_name="openstack-tenant-detail",
        lookup_field="uuid",
        queryset=models.Tenant.objects.filter(is_managed=True),
        help_text=_("The OpenStack tenant to create the instance in"),
    )

    security_groups = OpenStackNestedSecurityGroupSerializer(many=True, required=False)
    server_group = OpenStackNestedServerGroupSerializer(allow_null=True)
    ports = OpenStackNestedPortSerializer(many=True, required=True)
    floating_ips = OpenStackNestedFloatingIPSerializer(
        many=True, read_only=True, source="attached_floating_ips"
    )

    user_data = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_(
            "Cloud-init user data passed to the instance on provisioning. "
            "SECURITY: this value is stored and transmitted in plain text — "
            "it is kept unencrypted in Waldur's database, forwarded to OpenStack "
            "where any process on the instance can read it via the metadata "
            "service, and it may appear in logs. Do NOT put unencrypted secrets "
            "(passwords, private keys, API tokens) here; reference a secrets "
            "manager or inject them through an encrypted channel instead."
        ),
    )

    volumes = OpenStackNestedVolumeSerializer(
        many=True,
        required=False,
        read_only=True,
        help_text=_("List of volumes attached to the instance"),
    )
    action_details = serializers.JSONField(
        read_only=True, help_text=_("Details about ongoing or completed actions")
    )

    availability_zone_name = serializers.CharField(
        source="availability_zone.name",
        read_only=True,
        allow_null=True,
        help_text=_("Name of the availability zone where instance is located"),
    )
    tenant_uuid = serializers.UUIDField(
        read_only=True,
        source="tenant.uuid",
        help_text=_("UUID of the OpenStack tenant"),
    )

    metadata = build_nova_metadata_field(required=False)

    class Meta(structure_serializers.VirtualMachineSerializer.Meta):
        model = models.Instance
        fields = structure_serializers.VirtualMachineSerializer.Meta.fields + (
            "flavor_disk",
            "flavor_name",
            "volumes",
            "security_groups",
            "server_group",
            "floating_ips",
            "ports",
            "availability_zone",
            "availability_zone_name",
            "connect_directly_to_external_network",
            "config_drive",
            "runtime_state",
            "action",
            "action_details",
            "tenant_uuid",
            "hypervisor_hostname",
            "tenant",
            "external_address",
            "metadata",
        )
        protected_fields = (
            structure_serializers.VirtualMachineSerializer.Meta.protected_fields
            + (
                "floating_ips",
                "security_groups",
                "server_group",
                "ports",
                "availability_zone",
                "connect_directly_to_external_network",
                "config_drive",
                "tenant",
                "metadata",
            )
        )
        read_only_fields = (
            structure_serializers.VirtualMachineSerializer.Meta.read_only_fields
            + (
                "flavor_disk",
                "runtime_state",
                "flavor_name",
                "action",
                "hypervisor_hostname",
                "service_settings",
            )
        )
        extra_kwargs = dict(
            availability_zone={
                "lookup_field": "uuid",
                "view_name": "openstack-instance-availability-zone-detail",
            },
            **structure_serializers.VirtualMachineSerializer.Meta.extra_kwargs,
        )

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        user = self.context["request"].user

        if user.is_authenticated and not user.is_staff and not user.is_support:
            if "hypervisor_hostname" in fields:
                del fields["hypervisor_hostname"]

        return fields

    def validate_name(self, name):
        _validate_instance_name(name)
        return name


class OpenStackInstanceCreateSerializer(OpenStackInstanceSerializer):
    class Meta(OpenStackInstanceSerializer.Meta):
        fields = OpenStackInstanceSerializer.Meta.fields + (
            "image",
            "flavor",
            "system_volume_size",
            "system_volume_type",
            "data_volume_size",
            "data_volume_type",
            "data_volumes",
        )

    server_group = OpenStackServerGroupHyperlinkSerializer(
        required=False,
        write_only=True,
        help_text=_("Server group for instance scheduling policy"),
    )
    ports = OpenStackCreateInstancePortSerializer(
        many=True,
        required=True,
        help_text=_("Network ports to attach to the instance"),
        write_only=True,
    )
    security_groups = OpenStackSecurityGroupHyperlinkSerializer(
        many=True,
        required=False,
        help_text=_("List of security groups to apply to the instance"),
        write_only=True,
    )
    floating_ips = OpenStackCreateFloatingIPSerializer(
        many=True,
        required=False,
        help_text=_("Floating IPs to assign to the instance"),
        write_only=True,
    )
    flavor = serializers.HyperlinkedRelatedField(
        view_name="openstack-flavor-detail",
        lookup_field="uuid",
        queryset=models.Flavor.objects.all().select_related("settings"),
        write_only=True,
        help_text=_("The flavor to use for the instance"),
    )

    image = serializers.HyperlinkedRelatedField(
        view_name="openstack-image-detail",
        lookup_field="uuid",
        # Exclude rescue-tagged images: an image with hw_rescue_device or
        # hw_rescue_bus is meant for Nova rescue mode and is typically an
        # ISO that won't boot a usable system disk. The HyperlinkedRelatedField
        # will report it as not-found if a client tries to pass one.
        queryset=models.Image.objects.filter(
            hw_rescue_device="", hw_rescue_bus=""
        ).select_related("settings"),
        write_only=True,
        help_text=_("The OS image to use for the instance"),
    )
    system_volume_size = serializers.IntegerField(
        min_value=1024,
        write_only=True,
        help_text=_(
            "Size of the system volume in MiB. Minimum size is 1024 MiB (1 GiB)"
        ),
    )
    system_volume_type = serializers.HyperlinkedRelatedField(
        view_name="openstack-volume-type-detail",
        queryset=models.VolumeType.objects.all(),
        lookup_field="uuid",
        allow_null=True,
        required=False,
        write_only=True,
        help_text=_("Volume type for the system volume"),
    )
    data_volume_size = serializers.IntegerField(
        min_value=1024,
        required=False,
        write_only=True,
        help_text=_("Size of the data volume in MiB. Minimum size is 1024 MiB (1 GiB)"),
    )
    data_volume_type = serializers.HyperlinkedRelatedField(
        view_name="openstack-volume-type-detail",
        queryset=models.VolumeType.objects.all(),
        lookup_field="uuid",
        allow_null=True,
        required=False,
        write_only=True,
        help_text=_("Volume type for the data volume"),
    )
    data_volumes = OpenStackDataVolumeSerializer(
        many=True,
        required=False,
        write_only=True,
        help_text=_("Additional data volumes to attach to the instance"),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)

        # skip validation on object update
        if self.instance is not None:
            return attrs

        tenant: models.Tenant = attrs["tenant"]
        flavor: models.Flavor = attrs["flavor"]
        image: models.Image = attrs["image"]
        system_volume_type: models.VolumeType | None = attrs.get("system_volume_type")
        data_volume_type: models.VolumeType | None = attrs.get("data_volume_type")

        if not is_flavor_valid_for_tenant(flavor, tenant):
            raise serializers.ValidationError(_("Flavor is not visible in tenant."))

        if not is_image_valid_for_tenant(image, tenant):
            raise serializers.ValidationError(_("Image is not visible in tenant."))

        if system_volume_type and not is_volume_type_valid_for_tenant(
            system_volume_type, tenant
        ):
            raise serializers.ValidationError(
                _("System volume type is not visible in tenant.")
            )

        if data_volume_type and not is_volume_type_valid_for_tenant(
            data_volume_type, tenant
        ):
            raise serializers.ValidationError(
                _("Data volume type is not visible in tenant.")
            )

        if image.min_ram > flavor.ram:
            raise serializers.ValidationError(
                {
                    "flavor": _("RAM of flavor is not enough for selected image %s")
                    % image.min_ram
                }
            )

        if image.min_disk > attrs["system_volume_size"]:
            raise serializers.ValidationError(
                {
                    "system_volume_size": _(
                        "System volume size has to be greater than %s MiB"
                    )
                    % image.min_disk
                }
            )
        if (
            attrs.get("connect_directly_to_external_network", False)
            and "external_network_id" not in tenant.service_settings.options
        ):
            raise serializers.ValidationError(
                gettext(
                    "Please specify tenant external network to request direct connection to external network."
                )
            )

        ports = attrs.get("ports", [])
        if len(ports) == 0:
            raise serializers.ValidationError(
                gettext("Please specify at least one network.")
            )

        security_groups = attrs.get("security_groups", [])
        has_port_security_disabled = any(
            not port.port_security_enabled for port in ports
        )
        if has_port_security_disabled and security_groups:
            raise serializers.ValidationError(
                _("Security groups cannot be assigned when port security is disabled.")
            )

        _validate_instance_security_groups(security_groups, tenant)
        _validate_instance_server_group(attrs.get("server_group"), tenant)
        _validate_instance_ports(ports, tenant, request=_request(self))
        subnets = [port.subnet for port in ports]
        floating_ips = cast(FloatingIPSpec, attrs.get("floating_ips", []))
        resolved_floating_ips = _validate_instance_floating_ips(
            floating_ips, tenant, subnets, request=_request(self)
        )
        if "floating_ips" in attrs:
            attrs["floating_ips"] = resolved_floating_ips

        availability_zone: models.InstanceAvailabilityZone | None = attrs.get(
            "availability_zone"
        )
        if availability_zone and availability_zone.tenant != tenant:
            raise serializers.ValidationError(
                _(
                    "Instance and availability zone must belong to the same tenant as instance."
                )
            )
        if availability_zone and not availability_zone.available:
            raise serializers.ValidationError(_("Zone is not available."))

        if (
            not availability_zone
            and settings.WALDUR_OPENSTACK["REQUIRE_AVAILABILITY_ZONE"]
        ):
            if (
                models.InstanceAvailabilityZone.objects.filter(tenant=tenant).count()
                > 0
            ):
                raise serializers.ValidationError(_("Availability zone is mandatory."))

        self.validate_quotas(attrs)
        return attrs

    def validate_quotas(self, attrs):
        parts: list[SharedQuotaMixin] = []

        tenant: models.Tenant = attrs["tenant"]
        flavor: models.Flavor = attrs["flavor"]
        system_volume_size = attrs["system_volume_size"]
        data_volume_size = attrs.get("data_volume_size", 0)
        data_volumes = attrs.get("data_volumes", [])

        instance = models.Instance(cores=flavor.cores, ram=flavor.ram)
        parts.append(instance)

        system_volume = models.Volume(
            size=system_volume_size,
            type=attrs.get("system_volume_type"),
        )
        parts.append(system_volume)

        if data_volume_size:
            data_volume = models.Volume(
                size=data_volume_size,
                type=attrs.get("data_volume_type"),
            )
            parts.append(data_volume)

        for volume in data_volumes:
            data_volume = models.Volume(
                size=volume["size"],
                type=volume.get("volume_type"),
            )
            parts.append(data_volume)

        quota_deltas = {}
        for part in parts:
            for quota, delta in part.get_quota_deltas().items():
                quota_deltas.setdefault(quota, 0)
                quota_deltas[quota] += delta

        tenant.validate_quota_change(quota_deltas)

    def _find_volume_availability_zone(self, instance: models.Instance):
        # Find volume AZ using instance AZ. It is assumed that user can't select arbitrary
        # combination of volume and instance AZ. Once instance AZ is selected,
        # volume AZ is taken from settings.

        volume_availability_zone = None
        valid_zones = get_valid_availability_zones(instance)
        if instance.availability_zone and valid_zones:
            volume_availability_zone_name = valid_zones.get(
                instance.availability_zone.name
            )
            if volume_availability_zone_name:
                try:
                    volume_availability_zone = (
                        models.VolumeAvailabilityZone.objects.get(
                            name=volume_availability_zone_name,
                            settings=instance.service_settings,
                            available=True,
                        )
                    )
                except models.VolumeAvailabilityZone.DoesNotExist:
                    pass
        return volume_availability_zone

    @transaction.atomic
    def create(self, validated_data):
        """Store flavor, ssh_key and image details into instance model.
        Create volumes and security groups for instance.
        """
        security_groups = validated_data.pop("security_groups", [])
        server_group = validated_data.get("server_group")
        ports = validated_data.pop("ports", [])
        floating_ips_with_subnets = cast(
            FloatingIPSpec, validated_data.pop("floating_ips", [])
        )
        tenant: models.Tenant = validated_data["tenant"]
        service_settings = tenant.service_settings
        validated_data["service_settings"] = service_settings
        project = validated_data["project"]
        ssh_key: core_models.SshPublicKey = validated_data.get("ssh_public_key")
        if ssh_key:
            # We want names to be human readable in backend.
            # OpenStack only allows latin letters, digits, dashes, underscores and spaces
            # as key names, thus we mangle the original name.
            safe_name = re.sub(r"[^-a-zA-Z0-9 _]+", "_", ssh_key.name)[:17]
            validated_data["key_name"] = f"{ssh_key.uuid.hex}-{safe_name}"
            validated_data["key_fingerprint"] = ssh_key.fingerprint_md5

        flavor: models.Flavor = validated_data["flavor"]
        validated_data["flavor_name"] = flavor.name
        validated_data["cores"] = flavor.cores
        validated_data["ram"] = flavor.ram
        validated_data["flavor_disk"] = flavor.disk

        image: models.Image = validated_data["image"]
        validated_data["image_name"] = image.name
        validated_data["min_disk"] = image.min_disk
        validated_data["min_ram"] = image.min_ram

        system_volume_size = validated_data["system_volume_size"]
        data_volume_size = validated_data.get("data_volume_size", 0)
        total_disk = data_volume_size + system_volume_size

        data_volumes = validated_data.get("data_volumes", [])
        if data_volumes:
            total_disk += sum(volume["size"] for volume in data_volumes)

        validated_data["disk"] = total_disk

        instance = super().create(validated_data)

        instance.security_groups.add(*security_groups)
        instance.server_group = server_group
        for port in ports:
            port.backend_id = None
            port.instance = instance
            # For shared networks: always assign port to instance's tenant
            # This ensures ports belong to the instance tenant, not the network owner
            try:
                # Check if network is shared (different from instance tenant)
                if port.network.tenant != tenant:
                    port.tenant = tenant
                    port.project = project
            except Exception:
                # If there's any issue accessing port.tenant, set it to instance tenant
                port.tenant = tenant
                port.project = project
            port.save()
        for floating_ip, subnet, external_network_id in floating_ips_with_subnets:
            _connect_floating_ip_to_instance(
                floating_ip, subnet, instance, external_network_id
            )

        volume_availability_zone = self._find_volume_availability_zone(instance)

        # volumes
        volumes: list[models.Volume] = []
        system_volume = models.Volume.objects.create(
            name=f"{instance.name[:143]}-system",  # volume name cannot be longer than 150 symbols
            service_settings=service_settings,
            tenant=tenant,
            project=project,
            size=system_volume_size,
            image=image,
            image_name=image.name,
            bootable=True,
            availability_zone=volume_availability_zone,
            type=validated_data.get("system_volume_type"),
        )
        volumes.append(system_volume)

        if data_volume_size:
            data_volume = models.Volume.objects.create(
                name=f"{instance.name[:145]}-data",  # volume name cannot be longer than 150 symbols
                service_settings=service_settings,
                tenant=tenant,
                project=project,
                size=data_volume_size,
                availability_zone=volume_availability_zone,
                type=validated_data.get("data_volume_type"),
            )
            volumes.append(data_volume)

        for index, volume in enumerate(data_volumes):
            data_volume = models.Volume.objects.create(
                name=f"{instance.name[:140]}-data-{index + 2}",  # volume name cannot be longer than 150 symbols
                service_settings=service_settings,
                tenant=tenant,
                project=project,
                size=volume["size"],
                availability_zone=volume_availability_zone,
                type=volume.get("volume_type"),
            )
            volumes.append(data_volume)

        for volume in volumes:
            volume.increase_backend_quotas_usage(validate=True)

        instance.volumes.add(*volumes)
        return instance


class InstanceSetMetadataSerializer(serializers.Serializer):
    """Input serializer for the set_metadata action.

    The payload replaces the instance metadata wholesale: keys missing from it
    are removed from Nova as well.
    """

    metadata = build_nova_metadata_field()


class InstanceRescueSerializer(serializers.Serializer):
    """Input serializer for the rescue action.

    For volume-backed instances, both an explicit `rescue_image` and the
    "stable device rescue" Glance properties are required — Nova will leave
    a BFV instance in an unrecoverable ERROR state otherwise (per
    https://specs.openstack.org/openstack/nova-specs/specs/ussuri/implemented/virt-bfv-instance-rescue.html).
    """

    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Instance  # ty: ignore[incompatible-mutable-override]

    rescue_image = serializers.HyperlinkedRelatedField(
        view_name="openstack-image-detail",
        lookup_field="uuid",
        queryset=models.Image.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "Optional rescue image. Required for volume-backed instances; "
            "must be a Glance image with hw_rescue_device or hw_rescue_bus "
            "set (a 'stable device rescue' image)."
        ),
    )

    def validate(self, attrs):
        instance: models.Instance = self.instance
        rescue_image: models.Image | None = attrs.get("rescue_image")

        # Cross-tenant: rescue image must be visible to the instance's tenant.
        if rescue_image is not None:
            tenant: models.Tenant = instance.tenant
            if not rescue_image.tenants.filter(pk=tenant.pk).exists():
                raise serializers.ValidationError(
                    {
                        "rescue_image": _(
                            "Rescue image is not visible to the instance's tenant."
                        )
                    }
                )

        # Volume-backed instance safety: BFV rescue requires an explicit
        # stable-device rescue image.
        is_volume_backed = instance.volumes.filter(bootable=True).exists()
        if is_volume_backed:
            if rescue_image is None:
                raise serializers.ValidationError(
                    {
                        "rescue_image": _(
                            "Volume-backed instances require an explicit rescue image."
                        )
                    }
                )
            if not rescue_image.is_rescue_image:
                raise serializers.ValidationError(
                    {
                        "rescue_image": _(
                            "Selected image is not a stable-device rescue image. "
                            "Volume-backed instances require an image tagged with "
                            "hw_rescue_device or hw_rescue_bus, otherwise the rescue "
                            "will fail and leave the instance in an unrecoverable state."
                        )
                    }
                )

        return attrs


class InstanceFlavorChangeSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Instance  # ty: ignore[incompatible-mutable-override]

    flavor = serializers.HyperlinkedRelatedField(
        view_name="openstack-flavor-detail",
        lookup_field="uuid",
        queryset=models.Flavor.objects.all(),
        help_text=_(
            "The new flavor to use for the instance. Flavor change can only be done when instance is stopped."
        ),
    )

    def validate_flavor(self, flavor: models.Flavor):
        if flavor is not None:
            if flavor.name == self.instance.flavor_name:
                raise serializers.ValidationError(
                    _("New flavor is the same as current.")
                )

            tenant: models.Tenant = self.instance.tenant

            if not is_flavor_valid_for_tenant(flavor, tenant):
                raise serializers.ValidationError(
                    _("New flavor is not visible in tenant.")
                )

        return flavor

    @transaction.atomic
    def update(self, instance: models.Instance, validated_data):
        flavor = validated_data.get("flavor")

        # We should update tenant quotas.
        # Otherwise stale quotas would be used for quota validation during instance provisioning.
        # Note that all tenant quotas are injected to service settings when application is bootstrapped.

        for quota_holder in (instance.service_settings, instance.tenant):
            quota_holder.add_quota_usage(
                "ram", flavor.ram - instance.ram, validate=True
            )
            quota_holder.add_quota_usage(
                "vcpu", flavor.cores - instance.cores, validate=True
            )

        instance.ram = flavor.ram
        instance.cores = flavor.cores
        instance.flavor_disk = flavor.disk
        instance.flavor_name = flavor.name
        instance.save(update_fields=["ram", "cores", "flavor_name", "flavor_disk"])
        return instance


class OpenStackInstanceSecurityGroupsUpdateSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Instance | models.Port  # ty: ignore[incompatible-mutable-override]

    security_groups = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="openstack-sgp-detail",
        lookup_field="uuid",
        queryset=models.SecurityGroup.objects.all(),
        help_text=_("List of security groups to be assigned to the instance."),
    )

    def validate_security_groups(self, security_groups):
        for security_group in security_groups:
            if security_group.tenant != self.instance.tenant:
                raise serializers.ValidationError(
                    _("Security group %s is not within the same tenant")
                    % security_group.name
                )

        return security_groups

    @transaction.atomic
    def update(self, instance, validated_data):
        security_groups = validated_data.pop("security_groups", None)
        if security_groups is not None:
            instance.security_groups.clear()
            instance.security_groups.add(*security_groups)

        return instance


class OpenStackInstanceAllowedAddressPairsUpdateSerializer(serializers.Serializer):
    subnet = serializers.HyperlinkedRelatedField(
        queryset=models.SubNet.objects.all(),
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        write_only=True,
        help_text=_("The subnet to update allowed address pairs for."),
    )

    allowed_address_pairs = OpenStackAllowedAddressPairField(
        help_text=_(
            "List of allowed address pairs to set on the port. Each pair should contain 'ip_address' and optional 'mac_address'."
        )
    )

    def validate_allowed_address_pairs(self, value):
        # The same per-entry and list rules as the port action; the field stays
        # a JSON field so the schema, and every generated client, is unchanged.
        entries = AllowedAddressPairEntrySerializer(
            data=value, many=True, allow_empty=True
        )
        if not entries.is_valid():
            raise serializers.ValidationError(entries.errors)
        return validate_address_pair_list(entries.validated_data)

    def validate(self, attrs):
        port = models.Port.objects.filter(
            instance=self.instance, subnet=attrs["subnet"]
        ).first()
        validate_pairs_for_port(attrs["allowed_address_pairs"], port)
        return attrs

    @transaction.atomic
    def update(self, instance, validated_data):
        subnet = validated_data["subnet"]
        try:
            port = models.Port.objects.get(instance=instance, subnet=subnet)
        except models.Port.DoesNotExist:
            raise serializers.ValidationError(
                _('Instance is not connected to subnet "%s" yet.') % subnet
            )

        port.allowed_address_pairs = validated_data["allowed_address_pairs"]
        port.save(update_fields=["allowed_address_pairs"])
        return instance


class OpenStackInstancePortsUpdateSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Instance  # ty: ignore[incompatible-mutable-override]

    ports = OpenStackCreatePortSerializer(many=True)

    @staticmethod
    def _address_changed(existing: models.Port, requested: models.Port) -> bool:
        """Does the declaration ask for a different address than the row holds?

        Only an explicit request counts. A declaration that names no fixed_ips
        is asking the backend to allocate, which an already-allocated port
        already satisfies -- treating that as a change would recreate every
        unpinned port on every update.
        """
        wanted = requested.fixed_ips or []
        if not wanted:
            return False

        def pairs(fixed_ips):
            return {
                (ip.get("subnet_id"), ip.get("ip_address"))
                for ip in fixed_ips or []
                if ip.get("ip_address")
            }

        return pairs(wanted) != pairs(existing.fixed_ips)

    def validate_ports(self, ports):
        _validate_instance_ports(
            ports,
            self.instance.tenant,
            instance=self.instance,
            request=_request(self),
        )
        return ports

    @transaction.atomic
    def update(self, instance, validated_data):
        ports = validated_data["ports"]
        new_subnets = [ip.subnet for ip in ports]
        # delete stale ports
        models.Port.objects.filter(instance=instance, network__isnull=False).exclude(
            subnet__in=new_subnets
        ).delete()
        # create or attach ports
        for port in ports:
            if port.pk:
                # Existing port returned by serializer — attach it to the instance
                port.instance = instance
                port.save(update_fields=["instance"])
            else:
                match = models.Port.objects.filter(
                    instance=instance, subnet=port.subnet
                ).first()
                if match and self._address_changed(match, port):
                    # The row is matched on (instance, subnet) alone, so a
                    # re-declaration that keeps the subnet but names a different
                    # address used to land here and be dropped: the caller got a
                    # success and the old address stayed. Declarative callers
                    # cannot see that their change did nothing.
                    #
                    # Editing the row in place would not work either — the
                    # backend port still holds the old address, and
                    # push_instance_ports skips rows whose backend_id is already
                    # attached, so the database would simply start lying.
                    # Dropping the row instead lets the push delete the stale
                    # backend port (it deletes attached ports no local row
                    # claims) before creating the replacement below, which is
                    # what actually moves the address.
                    match.delete()
                    match = None
                if not match:
                    # The port belongs to the instance's tenant, never to the
                    # subnet's. push_instance_ports creates it in Neutron under
                    # this tenant and then attaches it with a session scoped to
                    # the instance's tenant, so on an RBAC-shared network — where
                    # the subnet belongs to the network owner and validation
                    # deliberately allows it — the subnet's tenant would put the
                    # port in a project nova cannot see, and the attach 404s.
                    # Instance creation already assigns ownership this way.
                    models.Port.objects.create(
                        instance=instance,
                        subnet=port.subnet,
                        network=port.subnet.network,
                        tenant=instance.tenant,
                        project=instance.project,
                        service_settings=port.subnet.service_settings,
                        fixed_ips=port.fixed_ips or [],
                    )

        return instance


class OpenStackInstanceFloatingIPsUpdateSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # The view passes the object the action is on.
        instance: models.Instance  # ty: ignore[incompatible-mutable-override]

    floating_ips = OpenStackCreateFloatingIPSerializer(many=True, required=False)

    def validate(self, attrs):
        subnets = self.instance.subnets.all()
        floating_ips = cast(FloatingIPSpec, attrs.get("floating_ips", []))
        resolved_floating_ips = _validate_instance_floating_ips(
            floating_ips, self.instance.tenant, subnets, request=_request(self)
        )
        if "floating_ips" in attrs:
            attrs["floating_ips"] = resolved_floating_ips
        return attrs

    def update(self, instance, validated_data):
        floating_ips_with_subnets = cast(
            FloatingIPSpec, validated_data.get("floating_ips")
        )
        floating_ips_to_disconnect = list(self.instance.floating_ips)

        # Store both old and new floating IP addresses for action event logger
        new_floating_ips = [
            floating_ip
            for (floating_ip, _subnet, _network) in floating_ips_with_subnets
            if floating_ip
        ]
        instance._old_floating_ips = [
            floating_ip.address for floating_ip in floating_ips_to_disconnect
        ]
        instance._new_floating_ips = [
            floating_ip.address for floating_ip in new_floating_ips
        ]

        for floating_ip, subnet, external_network_id in floating_ips_with_subnets:
            if floating_ip in floating_ips_to_disconnect:
                floating_ips_to_disconnect.remove(floating_ip)
                continue
            _connect_floating_ip_to_instance(
                floating_ip, subnet, instance, external_network_id
            )
        for floating_ip in floating_ips_to_disconnect:
            floating_ip.port = None
            floating_ip.save()
        return instance


class OpenStackBackupRestorationSerializer(serializers.HyperlinkedModelSerializer):
    name = serializers.CharField(
        required=False,
        help_text=_("New instance name. Leave blank to use source instance name."),
    )
    security_groups = OpenStackNestedSecurityGroupSerializer(
        many=True, source="instance.security_groups"
    )
    ports = OpenStackNestedPortSerializer(many=True, source="instance.ports")
    floating_ips = OpenStackNestedFloatingIPSerializer(
        many=True, source="instance.floating_ips"
    )

    class Meta:
        model = models.BackupRestoration
        fields = (
            "uuid",
            "instance",
            "created",
            "flavor",
            "name",
            "floating_ips",
            "security_groups",
            "ports",
        )
        read_only_fields = ("url", "uuid", "instance", "created", "backup")
        extra_kwargs = dict(
            instance={
                "lookup_field": "uuid",
                "view_name": "openstack-instance-detail",
            },
            flavor={
                "lookup_field": "uuid",
                "view_name": "openstack-flavor-detail",
                "allow_null": False,
                "required": True,
            },
        )


class OpenStackBackupRestorationCreateSerializer(OpenStackBackupRestorationSerializer):
    security_groups = OpenStackSecurityGroupHyperlinkSerializer(
        many=True,
        required=False,
        help_text=_("Security groups that will be assigned to the restored instance"),
    )
    ports = OpenStackCreatePortSerializer(
        many=True,
        required=False,
        help_text=_("Network ports that will be attached to the restored instance"),
    )
    floating_ips = OpenStackCreateFloatingIPSerializer(
        many=True,
        required=False,
        help_text=_("Floating IPs that will be assigned to the restored instance"),
    )

    def validate(self, attrs):
        flavor = attrs["flavor"]
        backup: models.Backup = self.context["view"].get_object()
        bootable_volumes_count = backup.instance.volumes.filter(bootable=True).count()
        if bootable_volumes_count == 0:
            raise serializers.ValidationError(
                _("OpenStack instance should have bootable volume.")
            )
        elif bootable_volumes_count > 1:
            raise serializers.ValidationError(
                _(
                    "OpenStack instance should have exactly one bootable volume, found {}."
                ).format(bootable_volumes_count)
            )

        tenant = backup.instance.tenant

        if not is_flavor_valid_for_tenant(flavor, tenant):
            raise serializers.ValidationError(
                {"flavor": _("Flavor is not visible in tenant.")}
            )

        _validate_instance_security_groups(attrs.get("security_groups", []), tenant)

        ports = attrs.get("ports", [])
        _validate_instance_ports(ports, tenant, request=_request(self))

        subnets = [port.subnet for port in ports]
        floating_ips = cast(FloatingIPSpec, attrs.get("floating_ips", []))
        resolved_floating_ips = _validate_instance_floating_ips(
            floating_ips, backup.tenant, subnets, request=_request(self)
        )
        if "floating_ips" in attrs:
            attrs["floating_ips"] = resolved_floating_ips

        return attrs

    @transaction.atomic
    def update(self, backup_instance: models.Backup, validated_data):
        flavor: models.Flavor = validated_data["flavor"]
        validated_data["backup"] = backup = backup_instance
        source_instance = backup.instance
        # instance that will be restored
        metadata = backup.metadata or {}
        instance = models.Instance.objects.create(
            name=validated_data.pop("name", None)
            or metadata.get("name", source_instance.name),
            description=metadata.get("description", ""),
            service_settings=backup.service_settings,
            tenant=backup.tenant,
            project=backup.project,
            flavor_disk=flavor.disk,
            flavor_name=flavor.name,
            key_name=source_instance.key_name,
            key_fingerprint=source_instance.key_fingerprint,
            cores=flavor.cores,
            ram=flavor.ram,
            min_ram=metadata.get("min_ram", 0),
            min_disk=metadata.get("min_disk", 0),
            image_name=metadata.get("image_name", ""),
            user_data=metadata.get("user_data", ""),
            disk=sum([snapshot.size for snapshot in backup.snapshots.all()]),
        )

        instance.ports.add(*validated_data.pop("ports", []), bulk=False)
        instance.security_groups.add(*validated_data.pop("security_groups", []))

        for floating_ip, subnet, external_network_id in cast(
            FloatingIPSpec, validated_data.pop("floating_ips", [])
        ):
            _connect_floating_ip_to_instance(
                floating_ip, subnet, instance, external_network_id
            )

        instance.increase_backend_quotas_usage(validate=True)
        validated_data["instance"] = instance
        backup_restoration = super().create(validated_data)
        # restoration for each instance volume from snapshot.
        for snapshot in backup.snapshots.all():
            # The restored volume inherits the bootable flag of the volume the
            # snapshot was taken from, the same way Cinder does it. Without it
            # the restored instance has no system volume and create_instance
            # fails its `volumes.get(bootable=True)` guard.
            bootable = bool(snapshot.source_volume and snapshot.source_volume.bootable)
            volume = models.Volume(
                source_snapshot=snapshot,
                service_settings=snapshot.service_settings,
                tenant=snapshot.tenant,
                project=snapshot.project,
                name=f"{instance.name[:143]}-volume",
                description="Restored from backup %s" % backup.uuid.hex,
                size=snapshot.size,
                bootable=bootable,
            )
            volume.save()
            volume.increase_backend_quotas_usage(validate=True)
            instance.volumes.add(volume)
        return backup_restoration


class OpenStackBackupSerializer(structure_serializers.BaseResourceActionSerializer):
    metadata = serializers.JSONField(read_only=True)
    instance_name = serializers.ReadOnlyField(source="instance.name")
    instance_security_groups = OpenStackNestedSecurityGroupSerializer(
        read_only=True, many=True, source="instance.security_groups"
    )
    instance_ports = OpenStackNestedPortSerializer(
        read_only=True, many=True, source="instance.ports"
    )
    instance_floating_ips = OpenStackNestedFloatingIPSerializer(
        read_only=True, many=True, source="instance.floating_ips"
    )

    restorations = OpenStackBackupRestorationSerializer(many=True, read_only=True)
    tenant_uuid = serializers.UUIDField(read_only=True, source="tenant.uuid")

    class Meta(structure_serializers.BaseResourceSerializer.Meta):
        model = models.Backup
        fields = structure_serializers.BaseResourceSerializer.Meta.fields + (
            "kept_until",
            "metadata",
            "instance",
            "instance_name",
            "restorations",
            "instance_security_groups",
            "instance_ports",
            "instance_floating_ips",
            "tenant_uuid",
        )
        read_only_fields = (
            structure_serializers.BaseResourceSerializer.Meta.read_only_fields
            + (
                "instance",
                "service_settings",
                "project",
            )
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "instance": {
                "lookup_field": "uuid",
                "view_name": "openstack-instance-detail",
            },
        }

    def validate(self, attrs):
        # Skip validation on update
        if self.instance:
            return attrs

        attrs["instance"] = instance = self.context["view"].get_object()
        attrs["service_settings"] = instance.service_settings
        attrs["tenant"] = instance.tenant
        attrs["project"] = instance.project
        attrs["metadata"] = self.get_backup_metadata(instance)
        return super().validate(attrs)

    @transaction.atomic
    def create(self, validated_data):
        backup = super().create(validated_data)
        self.create_backup_snapshots(backup)
        return backup

    @staticmethod
    def get_backup_metadata(instance):
        return {
            "name": instance.name,
            "description": instance.description,
            "min_ram": instance.min_ram,
            "min_disk": instance.min_disk,
            "size": instance.size,
            "key_name": instance.key_name,
            "key_fingerprint": instance.key_fingerprint,
            "user_data": instance.user_data,
            "flavor_name": instance.flavor_name,
            "image_name": instance.image_name,
        }

    @staticmethod
    def create_backup_snapshots(backup):
        for volume in backup.instance.volumes.all():
            snapshot = models.Snapshot.objects.create(
                name=f"Part of backup: {backup.name[:60]} (volume: {volume.name[:60]})",
                service_settings=backup.service_settings,
                tenant=backup.tenant,
                project=backup.project,
                size=volume.size,
                source_volume=volume,
                description=f"Part of backup {backup.name} (UUID: {backup.uuid.hex})",
            )
            snapshot.increase_backend_quotas_usage(validate=True)
            backup.snapshots.add(snapshot)


def load_floating_ip_instances(floating_ips, ctx) -> dict[int, dict]:
    """The instance each floating IP is attached to, through the port of the
    floating IP with the same backend id and address, in one query."""
    wanted = [fip for fip in floating_ips if fip.backend_id and fip.address]
    attached = collections.defaultdict(list)
    for fip in (
        models.FloatingIP.objects.exclude(port__isnull=True)
        .filter(
            backend_id__in={fip.backend_id for fip in wanted},
            address__in={fip.address for fip in wanted},
        )
        .select_related("port__instance")
    ):
        attached[fip.backend_id, fip.address].append(fip)
    instances = {}
    for fip in wanted:
        matches = attached.get((fip.backend_id, fip.address), [])
        instance = getattr(matches[0].port, "instance", None) if matches else None
        if len(matches) == 1 and instance is not None:
            instances[fip.pk] = {
                "uuid": instance.uuid,
                "name": instance.name,
                "url": reverse(
                    "openstack-instance-detail",
                    kwargs={"uuid": instance.uuid.hex},
                    request=ctx.request,
                ),
            }
    return instances


def _instance_field(key: str) -> contributions.Projection[dict]:
    return contributions.Projection(
        serializers.CharField(read_only=True, allow_null=True),
        get=lambda instance: instance[key],
    )


FLOATING_IP_INSTANCE = contributions.Contribution(
    key="openstack.floating_ip_instance",
    load=load_floating_ip_instances,
    fields={
        "instance_uuid": contributions.Projection(
            contributions.ValueField(schema=serializers.CharField(allow_null=True)),
            get=lambda instance: instance["uuid"],
        ),
        "instance_name": _instance_field("name"),
        "instance_url": _instance_field("url"),
    },
)


class OpenStackConsoleLogSerializer(serializers.Serializer):
    length = serializers.IntegerField(required=False)


class OpenStackBackendInstanceSerializer(serializers.ModelSerializer):
    availability_zone = serializers.ReadOnlyField(source="availability_zone.name")
    state = serializers.CharField(read_only=True, source="get_state_display")

    class Meta:
        model = models.Instance
        fields = (
            "name",
            "key_name",
            "start_time",
            "state",
            "runtime_state",
            "created",
            "backend_id",
            "availability_zone",
            "hypervisor_hostname",
        )


class OpenStackBackendVolumesSerializer(serializers.ModelSerializer):
    availability_zone = serializers.ReadOnlyField(source="availability_zone.name")
    state = serializers.CharField(read_only=True, source="get_state_display")
    type = serializers.ReadOnlyField(source="type.name")

    class Meta:
        model = models.Volume
        fields = (
            "name",
            "description",
            "size",
            "metadata",
            "backend_id",
            "type",
            "bootable",
            "runtime_state",
            "state",
            "availability_zone",
        )


class OpenStackInstanceFloatingIpsSerializer(serializers.ListSerializer):
    child = OpenStackNestedFloatingIPSerializer(read_only=True)


class OpenStackPortIPUpdateSerializer(serializers.Serializer):
    subnet = serializers.HyperlinkedRelatedField(
        queryset=models.SubNet.objects.all(),
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        write_only=True,
        help_text=_("The subnet where the new IP address will be allocated"),
    )
    ip_address = serializers.IPAddressField(
        help_text=_("The IP address to assign within the subnet"),
    )

    def validate(self, attrs):
        subnet = attrs.get("subnet")
        ip = attrs.get("ip_address")

        port = self.context.get("port")
        if port and subnet.network_id != port.network_id:
            raise serializers.ValidationError(
                {"subnet": "Subnet does not belong to the same network as the port."}
            )

        # Neutron refuses a fixed address on such a subnet, so this would only
        # come back from the backend as an error.
        from_prefix = PREFIX_BASED_IPV6_MODES
        if (
            subnet.ipv6_ra_mode in from_prefix
            or subnet.ipv6_address_mode in from_prefix
        ):
            raise serializers.ValidationError(
                {
                    "subnet": _(
                        "Addresses on a SLAAC or stateless DHCPv6 subnet are "
                        "derived from the prefix, so a fixed address cannot be "
                        "assigned there."
                    )
                }
            )

        ip_addr = ip_address(ip)
        try:
            subnet_network = ip_network(subnet.cidr, strict=False)
        except ValueError:
            subnet_network = None
        version = subnet_network.version if subnet_network else subnet.ip_version
        if ip_addr.version != version:
            raise serializers.ValidationError(
                {
                    "ip_address": _(
                        "The address must be an IPv%(version)s address, like the "
                        "subnet."
                    )
                    % {"version": version}
                }
            )
        if subnet_network and ip_addr not in subnet_network:
            raise serializers.ValidationError(
                {
                    "ip_address": _("The address is outside of the subnet %(cidr)s.")
                    % {"cidr": subnet.cidr}
                }
            )

        if subnet.allocation_pools:
            in_pool = False
            for pool in subnet.allocation_pools:
                start_ip = ip_address(pool["start"])
                end_ip = ip_address(pool["end"])
                if start_ip <= ip_addr and ip_addr <= end_ip:
                    in_pool = True
                    break
            if not in_pool:
                raise serializers.ValidationError(
                    {"ip_address": "IP address is outside of allocation pools."}
                )
        return attrs


class OpenStackRouterInterfaceSerializer(serializers.Serializer):
    subnet = serializers.HyperlinkedRelatedField(
        queryset=models.SubNet.objects.all(),
        view_name="openstack-subnet-detail",
        lookup_field="uuid",
        required=False,
        help_text=_(
            "The subnet to connect to the router. Either subnet or port must be specified, but not both."
        ),
    )
    port = serializers.HyperlinkedRelatedField(
        queryset=models.Port.objects.all(),
        view_name="openstack-port-detail",
        lookup_field="uuid",
        required=False,
        help_text=_(
            "The port to connect to the router. Either subnet or port must be specified, but not both."
        ),
    )

    def validate(self, attrs):
        if not attrs.get("subnet") and not attrs.get("port"):
            raise serializers.ValidationError("Either subnet or port must be provided.")
        if attrs.get("subnet") and attrs.get("port"):
            raise serializers.ValidationError(
                "Only one of subnet or port can be provided."
            )
        if isinstance(self.context, dict) and "view" in self.context:
            view = self.context["view"]
            router: models.Router = view.get_object()
            tenant = router.tenant
            # Taking an interface off needs only that the tenant sees it: one
            # left on a network shared only as external, or no longer shared,
            # must still come off.
            removing = getattr(view, "action", None) == "remove_router_interface"
            if attrs.get("subnet"):
                subnet: models.SubNet = attrs["subnet"]
                # Visibility, not ownership. A network shared as access_as_shared
                # is routed by the tenant that consumes it: Neutron accepts the
                # attachment and puts the interface port in the *router's*
                # project, which is exactly how a shared network is handed over.
                # A share as external is for gateways and floating IPs and takes
                # no interface (`Tenant.shared_network_ids`); a tenant with no
                # share is refused too.
                if removing:
                    # The router's own interface comes off even after the share
                    # that let it on is gone.
                    allowed = (
                        subnet.router_id == router.id
                        or tenant.available_subnets.filter(pk=subnet.pk).exists()
                    )
                else:
                    allowed = tenant.attachable_subnets.filter(pk=subnet.pk).exists()
                if not allowed:
                    raise serializers.ValidationError(
                        "Subnet must belong to the router's tenant, or be shared "
                        "with it as access_as_shared."
                    )
            if attrs.get("port"):
                port: models.Port = attrs["port"]

                if port.tenant != tenant:
                    raise serializers.ValidationError(
                        "Port must belong to the same tenant as the router."
                    )
                # The port connects the router to its network, so the network
                # must be one the tenant may put ports on, as for a subnet: a
                # port left on a network shared only as external, or no longer
                # shared, must not wire the router into it.
                # A pull leaves the network empty when Waldur does not mirror
                # it, as after a share is gone; then the subnet names it, and a
                # port on a network known by neither is refused.
                network_id = port.network_id or (
                    port.subnet.network_id if port.subnet else None
                )
                if not removing and (
                    network_id is None or not tenant.may_put_ports_on(network_id)
                ):
                    raise serializers.ValidationError(
                        "Port must be on a network of the router's tenant, or one "
                        "shared with it as access_as_shared."
                    )

        return attrs
