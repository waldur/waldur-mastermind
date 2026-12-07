import logging
import uuid
from ipaddress import ip_network

from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _

from waldur_core.core import exceptions as core_exceptions
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.utils import stable_topological_sort
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions import utils as permissions_utils
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.utils import check_pat_binding_on_path
from waldur_openstack.models import (
    CustomerOpenStack,
    ExternalNetwork,
    ExternalSubnet,
    Flavor,
    Image,
    Instance,
    Network,
    Router,
    SecurityGroup,
    SecurityGroupRule,
    SubNet,
    Tenant,
    VolumeType,
)


def is_flavor_valid_for_tenant(flavor: Flavor, tenant: Tenant):
    return Flavor.objects.filter(tenants=tenant, id=flavor.id).exists()


def is_image_valid_for_tenant(image: Image, tenant: Tenant):
    return Image.objects.filter(tenants=tenant, id=image.id).exists()


def is_volume_type_valid_for_tenant(volume_type: VolumeType, tenant: Tenant):
    return VolumeType.objects.filter(tenants=tenant, id=volume_type.id).exists()


def volume_type_name_to_quota_name(volume_type_name):
    return f"gigabytes_{volume_type_name}"


def is_valid_volume_type_name(name):
    return name.startswith("gigabytes_")


def get_valid_availability_zones(instance):
    """
    Fetch valid availability zones for instance or volume from shared settings.
    """
    return (
        instance.tenant.service_settings.options.get("valid_availability_zones") or {}
    )


def provider_binding_path(customer) -> list:
    """The objects a personal access token may be bound to, to act as the
    provider ``customer``: its service provider, or the organization or a scope
    above it."""
    if customer is None:
        return []
    return [getattr(customer, "serviceprovider", None), customer]


def within_provider_bindings(request, customer, staff, target=None) -> bool:
    """Whether a personal access token lets the request act as the provider
    ``customer``.

    A role held on the provider counts only where a binding reaches the
    provider, so a token bound to a consumer project does not use its user's
    provider role there. Staff hold their role everywhere, so for them a
    binding that reaches ``target``, the project acted in, also does.
    Requests without a token, and tokens without bindings, always pass.
    """
    if check_pat_binding_on_path(request, provider_binding_path(customer)):
        return True
    return bool(
        staff and target is not None and check_pat_binding_on_path(request, [target])
    )


def is_openstack_service_provider(request, service_settings, target=None) -> bool:
    """The request acts as staff or as an owner of the customer that owns the
    OpenStack service settings.

    Provider users can manage provider-internal resources (non-shared externals,
    advanced gateway options); consumer-side users may not. A personal access
    token acts as the provider only within its bindings
    (``within_provider_bindings``); ``target`` is the project acted in.
    """
    customer = service_settings.customer
    staff = has_staff_access(request)
    if not staff and not (
        customer is not None and customer.has_user(request.user, CustomerRole.OWNER)
    ):
        return False
    return within_provider_bindings(request, customer, staff, target)


def get_tenant_external_networks(tenant: Tenant, request):
    """Global ExternalNetwork rows usable as gateway by `request` on routers in `tenant`.

    Non-shared external networks are provider-internal (e.g. management or
    upstream-peering pools) and must not be exposed to consumer-side users, even
    if Neutron has synced them into the deployment-wide catalog. Providers
    (staff or service settings customer owners) still see the full set.
    """
    qs = ExternalNetwork.objects.filter(settings=tenant.service_settings)
    if not is_openstack_service_provider(
        request, tenant.service_settings, target=tenant.project
    ):
        qs = qs.filter(is_shared=True)
    return qs


def get_external_network(tenant: Tenant) -> ExternalNetwork | None:
    """
    Fetch ExternalNetwork instance for a tenant.
    Priority order:
    1. Tenant's external_network_ref FK (if set)
    2. CustomerOpenStack external_network_ref FK (if exists)
    3. Lookup by service settings external_network_id option
    Falls back to string-based lookup if FK is not set.
    """
    # Priority 1: tenant's own FK
    if tenant.external_network_ref_id:
        return tenant.external_network_ref

    service_settings = tenant.service_settings
    customer = tenant.project.customer

    # Priority 2: CustomerOpenStack FK
    try:
        customer_openstack = CustomerOpenStack.objects.get(
            settings=service_settings, customer=customer
        )
        if customer_openstack.external_network_ref_id:
            return customer_openstack.external_network_ref
    except CustomerOpenStack.DoesNotExist:
        pass

    # Priority 3: fall back to string-based lookup via service settings option
    external_network_id = service_settings.get_option("external_network_id")
    if external_network_id:
        return ExternalNetwork.objects.filter(
            settings=service_settings, backend_id=external_network_id
        ).first()

    return None


def get_external_network_id(tenant: Tenant):
    """
    Fetch external network ID from tenant, service settings or customer settings.
    Priority order:
    1. Tenant's external_network_ref FK backend_id (if set)
    2. Tenant's external_network_id field (if set, legacy)
    3. CustomerOpenStack external_network_id (if exists)
    4. Service settings external_network_id option
    """
    # Try FK-based resolution first
    ext_net = get_external_network(tenant)
    if ext_net:
        return ext_net.backend_id

    # Legacy fallback: direct string fields
    if tenant.external_network_id:
        return tenant.external_network_id

    service_settings = tenant.service_settings
    customer = tenant.project.customer
    external_network_id = service_settings.get_option("external_network_id")

    try:
        customer_openstack = CustomerOpenStack.objects.get(
            settings=service_settings, customer=customer
        )
        external_network_id = customer_openstack.external_network_id
    except CustomerOpenStack.DoesNotExist:
        pass
    return external_network_id


def get_tenant_own_external_network_id(tenant: Tenant) -> str:
    """The external network stored on the tenant itself -- its catalog
    reference, else its legacy id -- without the organization and cloud
    fallbacks get_external_network_id adds."""
    if tenant.external_network_ref_id:
        return tenant.external_network_ref.backend_id
    return tenant.external_network_id or ""


def get_designated_external_network(tenant: Tenant) -> tuple[str, str | None]:
    """The provider's default external network for the tenant's organization
    on this cloud, and where it comes from: the organization's own default
    ("organization"), which replaces the cloud's as in get_external_network,
    else the cloud's ("cloud"); ("", None) when neither is set."""
    settings = tenant.service_settings
    customer_default = (
        CustomerOpenStack.objects.filter(
            settings=settings, customer=tenant.project.customer
        )
        .select_related("external_network_ref")
        .first()
    )
    if customer_default:
        if customer_default.external_network_ref_id:
            return customer_default.external_network_ref.backend_id, "organization"
        if customer_default.external_network_id:
            return customer_default.external_network_id, "organization"
    network_id = settings.get_option("external_network_id") or ""
    return network_id, "cloud" if network_id else None


def holds_subnet_gateway(fixed_ips, subnet_backend_id: str, gateway_ip) -> bool:
    """Whether a router interface's fixed IPs include the subnet's gateway IP.

    The router on the gateway IP carries the default route of every instance on
    the subnet, so it is the one replies from a floating IP leave through. A
    second router on another address of the same subnet only reaches what is
    routed to it explicitly.
    """
    if not gateway_ip:
        return False
    return any(
        fixed_ip.get("subnet_id") == subnet_backend_id
        and fixed_ip.get("ip_address") == gateway_ip
        for fixed_ip in fixed_ips or []
    )


def get_subnet_gateway_routers(subnet: SubNet, tenant: Tenant) -> list[Router]:
    """The tenant's routers with an interface on `subnet` and an external gateway.

    Only routers of `tenant`: a floating IP is allocated in the tenant that
    owns the port, and on a subnet shared over RBAC that tenant routes the
    subnet with its own router.
    """
    routers = (
        Router.objects.filter(tenant=tenant)
        .exclude(external_network_id="")
        .prefetch_related("ports")
        .order_by("backend_id")
    )
    return [
        router
        for router in routers
        if any(
            fixed_ip.get("subnet_id") == subnet.backend_id
            for port in router.ports.all()
            for fixed_ip in port.fixed_ips or []
        )
    ]


def pick_subnet_gateway_router(
    subnet: SubNet, routers: list[Router], preferred_network_id: str = ""
) -> Router | None:
    """Choose the router a subnet's floating IPs should be reachable through.

    In order: the router holding the subnet's gateway IP; a router on
    `preferred_network_id`; the router recorded on the subnet; the router with
    the lowest backend id, so the answer does not depend on listing order.
    """
    if not routers:
        return None
    for router in routers:
        if any(
            holds_subnet_gateway(port.fixed_ips, subnet.backend_id, subnet.gateway_ip)
            for port in router.ports.all()
        ):
            return router
    if preferred_network_id:
        for router in routers:
            if router.external_network_id == preferred_network_id:
                return router
    for router in routers:
        if router.id == subnet.router_id:
            return router
    return min(routers, key=lambda router: router.backend_id or "")


def get_subnet_external_network_id(
    subnet: SubNet, tenant: Tenant, is_usable=None
) -> str:
    """The external network a floating IP for a port on `subnet` comes from.

    A tenant stores one external network, but a subnet can sit on several
    routers with different uplinks. Neutron associates a floating IP only
    through a router that connects its network to the port's subnet, and the
    instance answers only through the router on the subnet's gateway IP, so the
    subnet's routers decide. The tenant's network is the answer when none of
    them has a gateway, which keeps single-router tenants as they were.

    `is_usable(network_id)` narrows the routers to those whose uplink the
    caller may allocate from; the tenant's own network is always usable, since
    the provider assigned it.
    """
    tenant_network_id = get_external_network_id(tenant) or ""
    routers = get_subnet_gateway_routers(subnet, tenant)
    if is_usable is not None:
        routers = [
            router for router in routers if is_usable(router.external_network_id)
        ]
    router = pick_subnet_gateway_router(subnet, routers, tenant_network_id)
    if router is None:
        return tenant_network_id
    return router.external_network_id


def get_subnet_external_network_ids(subnet: SubNet, tenant: Tenant) -> set[str]:
    """Every external network a floating IP on `subnet` can be associated from."""
    return {
        router.external_network_id
        for router in get_subnet_gateway_routers(subnet, tenant)
    }


def get_external_network_without_ipv4(
    tenant: Tenant, external_network_id: str | None = None
) -> ExternalNetwork | None:
    """Return the external network if it is known to have no IPv4 subnet.

    The network is `external_network_id` when given, else the tenant's.

    Neutron allocates floating IPs from IPv4 subnets only, so on such a network
    every allocation is accepted by the API and then fails in the backend.
    Returns None whenever the answer is unknown -- the network, or its subnets,
    have not been imported -- so that an incomplete catalog never blocks a
    request which might succeed.
    """
    if external_network_id is None:
        external_network_id = get_external_network_id(tenant)
    if not external_network_id:
        return None
    network = ExternalNetwork.objects.filter(
        settings=tenant.service_settings, backend_id=external_network_id
    ).first()
    if network is None:
        return None
    ip_versions = set(network.subnets.values_list("ip_version", flat=True))
    if not ip_versions or 4 in ip_versions:
        return None
    return network


def get_no_ipv4_external_network_message(
    tenant: Tenant, external_network_id: str | None = None
):
    """Why a floating IP cannot be allocated for this tenant, or None when it can.

    Shared so that the API and the admin action refuse in the same words.
    """
    network = get_external_network_without_ipv4(tenant, external_network_id)
    if network is None:
        return None
    return _(
        "External network %s has no IPv4 subnet, so no floating IP can be "
        "allocated from it. Floating IPs are IPv4 only: IPv6 addresses are "
        "routed rather than floating, so reach the instance on its own IPv6 "
        "address instead."
    ) % (network.name or network.backend_id)


def _is_ipv6(ip_version: int, cidr: str) -> bool:
    # A subnet created by Waldur keeps the default ip_version of 4 until it is
    # pulled from Neutron, so the CIDR decides as well.
    if ip_version == 6:
        return True
    try:
        return ip_network(cidr, strict=False).version == 6
    except ValueError:
        return False


def tenant_has_ipv6(tenant: Tenant) -> bool:
    """
    Whether the tenant has IPv6: one of its subnets has an IPv6 CIDR, or the
    external network it uses has an IPv6 subnet. When no external network is
    resolved for the tenant, any external network of its service settings
    counts. A tenant whose external subnets were never pulled counts as
    IPv4-only.
    """
    subnets = SubNet.objects.filter(tenant=tenant)
    if any(
        _is_ipv6(ip_version, cidr)
        for ip_version, cidr in subnets.values_list("ip_version", "cidr")
    ):
        return True

    external_subnets = ExternalSubnet.objects.filter(
        network__settings=tenant.service_settings
    )
    external_network_id = get_external_network_id(tenant)
    if external_network_id:
        external_subnets = external_subnets.filter(
            network__backend_id=external_network_id
        )
    return any(
        _is_ipv6(ip_version, cidr)
        for ip_version, cidr in external_subnets.values_list("ip_version", "cidr")
    )


def check_volume_resize_enabled(volume):
    if volume.live_resize_enabled:
        return

    if volume.bootable:
        raise core_exceptions.IncorrectStateException(_("Volume cannot be bootable."))

    if (
        volume.instance
        and volume.instance.runtime_state != Instance.RuntimeStates.SHUTOFF
    ):
        raise core_exceptions.IncorrectStateException(
            _("Volume instance should be in shutoff state.")
        )


def build_security_groups_dependency_graph(
    security_groups: list[SecurityGroup],
) -> dict[int, set[int]]:
    graph = {sg.id: set() for sg in security_groups}

    rules = SecurityGroupRule.objects.filter(
        security_group__in=security_groups, remote_group__isnull=False
    )
    for rule in rules:
        if rule.remote_group_id != rule.security_group_id:
            graph[rule.security_group_id].add(rule.remote_group_id)

    return graph


def reorder_security_groups_topologically(security_groups: list[SecurityGroup]):
    sg_by_id = {sg.id: sg for sg in security_groups}
    ids = list(sg_by_id.keys())
    graph = build_security_groups_dependency_graph(security_groups)
    sorted_ids = stable_topological_sort(ids, graph)
    return [sg_by_id[i] for i in sorted_ids]


logger = logging.getLogger(__name__)


def drop_unshared_networks_of_unmanaged_owners(settings_id):
    """Forget what an unmanaged project no longer shares with any tenant.

    Only the local rows go: the network belongs to that project, not to
    Waldur. A network that still has ports is kept: Neutron refuses to drop
    a share while the target has ports on it, so local ports mean the share
    is only missing from a listing, and deleting the network would take the
    consumer's port rows with it.
    """
    unshared_networks = Network.objects.filter(
        service_settings_id=settings_id,
        tenant__is_managed=False,
        rbac_policies__isnull=True,
        ports__isnull=True,
    )
    for network in unshared_networks:
        event_logger.emit(
            "Network %s has been cleaned from cache."
            % event_logger.literal(network.name),
            event_type=EventType.OPENSTACK_NETWORK_CLEANED,
            event_context={"network": network},
            scopes=[network, network.tenant],
        )
        network.delete()

    for owner in Tenant.objects.filter(
        service_settings_id=settings_id, is_managed=False, networks__isnull=True
    ):
        try:
            with transaction.atomic():
                owner.delete()
        except IntegrityError:
            # A tenant's pull has just imported a network for it.
            logger.info(
                "Keeping unmanaged tenant %s: it shares a network again.", owner
            )


FEDERATED_ADMIN_ROLES = frozenset({RoleEnum.PROJECT_ADMIN, RoleEnum.PROJECT_MANAGER})
# Project roles that map to OpenStack access, directly or as the template of a
# custom role. Other custom roles may be view-only, so they grant nothing.
FEDERATED_MEMBER_ROLES = FEDERATED_ADMIN_ROLES | {RoleEnum.PROJECT_MEMBER}

# Waldur user fields that can identify a user in the federated Keystone domain.
# preferred_username is not a User field: it is the identity provider's claim,
# persisted to User.details when listed in the provider's extra_fields.
FEDERATED_USER_PREFERRED_USERNAME = "preferred_username"
FEDERATED_USER_FIELDS = (
    "username",
    "email",
    "civil_number",
    FEDERATED_USER_PREFERRED_USERNAME,
)
FEDERATED_OPTION_NAMES = (
    "federated_user_domain",
    "federated_member_role",
    "federated_admin_role",
    "federated_user_field",
    "federated_user_match",
    "federated_registration_method",
    "federated_idp_id",
    "federated_protocol_id",
)
FEDERATED_USER_MATCH_ID = "id"
FEDERATED_USER_MATCH_NAME = "name"
FEDERATED_USER_MATCH_FEDERATION = "federation"
FEDERATED_USER_MATCHES = (
    FEDERATED_USER_MATCH_ID,
    FEDERATED_USER_MATCH_NAME,
    FEDERATED_USER_MATCH_FEDERATION,
)


def get_federated_user_identifier(user, settings) -> str | None:
    """Value of the configured Waldur user field that identifies the user in
    the federated Keystone domain, or None if the user has none.

    When matched by ID, a UUID is returned without dashes: users registered
    through an identity provider have its subject UUID as their Waldur
    username, and the third-party vexxhost keystone-keycloak-backend identity
    driver uses it in that form as the user ID. Keystone federation keeps the
    subject as sent, so it is returned unchanged for the other matches.

    With federated_registration_method set, only users who registered through
    that identity provider have one: local accounts and users of other
    providers have no Keystone user to find.
    """
    registration_method = settings.get_option("federated_registration_method")
    if registration_method and user.registration_method != registration_method:
        return None
    field = settings.get_option("federated_user_field")
    if field == FEDERATED_USER_PREFERRED_USERNAME:
        value = (user.details or {}).get(field)
    else:
        value = getattr(user, field, None)
    if not value:
        return None
    if settings.get_option("federated_user_match") == FEDERATED_USER_MATCH_ID:
        try:
            return uuid.UUID(value).hex
        except ValueError:
            pass
    return value


def get_federated_project_roles(tenant: Tenant, user) -> frozenset[str]:
    """Keystone roles a Waldur user should hold on a tenant's project.

    Only project membership counts: customer roles do not grant access, and
    of the project roles only the known ones (FEDERATED_MEMBER_ROLES), or
    custom roles cloned from them. Admins and managers get the admin role
    besides the member role, not instead of it: services check role:member
    literally, and the admin role implies member only on clouds bootstrapped
    since 2023.2. Empty if the user holds no such role on the project.
    """
    role_names = set()
    for permission in permissions_utils.get_permissions(tenant.project, user):
        role_names.add(permission.role.name)
        if permission.role.template_id:
            role_names.add(permission.role.template.name)
    if not role_names & FEDERATED_MEMBER_ROLES:
        return frozenset()
    settings = tenant.service_settings
    keystone_roles = {settings.get_option("federated_member_role")}
    if role_names & FEDERATED_ADMIN_ROLES:
        keystone_roles.add(settings.get_option("federated_admin_role"))
    return frozenset(keystone_roles)
