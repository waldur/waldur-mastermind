from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import models as django_models
from django.db.models import Exists, OuterRef, Q

from waldur_core.configuration import config
from waldur_core.core import managers as core_managers
from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_scope_ids, global_grant_sees_all
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_customers_by_permission,
    get_connected_projects,
    get_connected_projects_by_permission,
    get_organization_groups,
    get_read_only_resource_q,
)
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
)


def _model(name: str):
    """A marketplace model, read from the app registry when a query runs.

    The domains' models modules import this module while they load, so it
    cannot import them back: the module that loaded first would still be
    half-defined.
    """
    return apps.get_model("marketplace", name)


# The offering types that have aggregates: a child of one of these with no
# scope stands for its siblings in the catalog. Any other scopeless child is an
# offering of its own. Mirrors marketplace_openstack.utils.is_aggregate_offering.
AGGREGATED_OFFERING_TYPES = (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
AGGREGATE = Q(
    type__in=AGGREGATED_OFFERING_TYPES, parent__isnull=False, object_id__isnull=True
)


class MixinManager(core_managers.GenericKeyMixin, django_models.Manager):
    pass


class OfferingQuerySet(django_models.QuerySet):
    # What filter_for_user leaves. Change the two together.
    USER_VISIBILITY = (
        "Offerings of organizations where the caller holds a role, of service "
        "providers they hold a role on and of projects they hold a role in, and "
        "offerings they hold a role on. Staff, support and holders of "
        f"{PermissionEnum.LIST_OFFERINGS.value} site-wide see all."
    )

    def filter_for_user(self, user):
        """Returns offerings related to user."""

        if user.is_anonymous:
            return self.none()

        if user.is_staff or user.is_support:
            return self

        # A site-wide OFFERING.LIST grant is every offering on this management
        # list. A role on the customer, project, offering, or service provider
        # still reaches the offerings that connection already includes.
        # The public catalog does not use this queryset.
        if global_grant_sees_all(user, PermissionEnum.LIST_OFFERINGS):
            return self

        connected_customers = get_connected_customers(user)
        connected_projects = get_connected_projects(user)
        connected_offerings = get_connected_offerings(user)
        # A service provider manager holds their role on the ServiceProvider,
        # not on its customer, so the customer clause alone misses them.
        connected_service_providers = get_connected_serviceproviders(user)

        return self.filter(
            Q(customer__in=connected_customers)
            | Q(customer__serviceprovider__in=connected_service_providers)
            | Q(project__in=connected_projects)
            | Q(id__in=connected_offerings)
        ).distinct()

    @staticmethod
    def _restricted_forbidden_ids(queryset, user):
        """Ids of offerings in queryset that restrict access via
        plugin_options['restricted_to_roles'] to roles the user does not hold.
        Empty for staff and support, who are not subject to the restriction.
        The check is coarse (role held in any scope); precise per-project
        authorization happens at order creation."""
        # Staff and support outrank offering-level role restrictions, exactly as
        # they do in filter_by_ordering_availability_for_user. Without this the
        # `accessible` filter hides restricted offerings from staff, who then
        # cannot reach them in the catalog to order from at all.
        if not user.is_anonymous and (user.is_staff or user.is_support):
            return set()

        restricted = queryset.filter(
            plugin_options__has_key="restricted_to_roles"
        ).values_list("id", "plugin_options")

        if user.is_anonymous:
            user_role_names = set()
        else:
            user_role_names = set(
                UserRole.objects.filter(is_active=True, user=user).values_list(
                    "role__name", flat=True
                )
            )

        return {
            offering_id
            for offering_id, plugin_options in restricted
            if plugin_options.get("restricted_to_roles")
            and not set(plugin_options["restricted_to_roles"]) & user_role_names
        }

    def _exclude_restricted_offerings(self, queryset, user):
        """Hide offerings that restrict access via
        plugin_options['restricted_to_roles'] from users who do not hold one of
        the listed roles, except offerings the user already consumes resources
        from. Catalog visibility is coarse (role held in any scope); precise
        per-project authorization happens at order creation."""
        forbidden_ids = self._restricted_forbidden_ids(queryset, user)
        if not forbidden_ids:
            return queryset
        if not user.is_anonymous:
            # Keep offerings the user already consumes resources from.
            connected = (
                _model("Resource")
                .objects.filter(
                    project__in=get_connected_projects(user),
                    offering_id__in=forbidden_ids,
                )
                .values_list("offering_id", flat=True)
            )
            forbidden_ids -= set(connected)
        return queryset.exclude(id__in=forbidden_ids)

    def exclude_aggregated(self):
        """Leave out child offerings an aggregate in this queryset stands for.

        An aggregate is a child offering with no scope (for example the one VM
        entry for every tenant of an OpenStack cloud). A child of the same
        parent and type that has a scope is represented by it, and left out --
        but only by an aggregate this queryset itself holds. Filtered to what a
        caller may see, the queryset has no aggregate of an archived cloud, or
        of one restricted to organization groups the caller is not in, and the
        caller's own tenant offerings of such a cloud must stay.
        """
        aggregates = self.filter(AGGREGATE)
        aggregate = _model("Offering").objects.filter(
            id__in=aggregates.values("id"),
            parent_id=OuterRef("parent_id"),
            type=OuterRef("type"),
        )
        return self.filter(
            Q(parent__isnull=True)
            | Q(object_id__isnull=True)
            | ~Q(type__in=AGGREGATED_OFFERING_TYPES)
            | ~Exists(aggregate)
        )

    def exclude_aggregates(self):
        """Leave out the aggregates themselves: VM and volume children with no scope.

        They exist for the catalog. Lists that do not ask for it see exactly
        the offerings they saw before aggregates existed, so a client looking
        a cloud up by name ("name" is a substring match, and an aggregate's
        name contains its cloud's) still finds one offering.
        """
        return self.exclude(AGGREGATE)

    def filter_accessible_for_user(self, user):
        """Drop restricted offerings the user is not allowed to order.

        Unlike the catalog default (filter_by_ordering_availability_for_user),
        this does NOT keep offerings the user merely consumes a resource from:
        it returns only offerings the user could actually order. Backs the
        `accessible` query filter so the marketplace catalog can request only
        orderable offerings while resource-driven detail/retrieve keeps showing
        the rest."""
        return self.exclude(id__in=self._restricted_forbidden_ids(self, user))

    # What filter_by_ordering_availability_for_user leaves. Change the two
    # together.
    ORDERING_AVAILABILITY = (
        "Active and paused offerings: shared ones, and those of organizations, "
        "projects and offerings where the caller holds a role that have an "
        "unarchived plan with no organization groups or one of the caller's. In "
        "the "
        "hide_inaccessible and require_membership modes of "
        "RESTRICTED_OFFERING_VISIBILITY_MODE a shared offering also needs such a "
        "plan and no organization groups or one of the caller's, and "
        "require_membership shows nothing to a caller without a role. An offering "
        "restricted to some roles is hidden from a caller holding none of them, "
        "unless they already have a resource of it in a project where they hold "
        "a role. Anonymous callers see the shared offerings, while "
        "ANONYMOUS_USER_CAN_VIEW_OFFERINGS is on; staff and support see the "
        "shared offerings and every offering with an unarchived plan."
    )

    def filter_by_ordering_availability_for_user(self, user):
        """Returns offerings available to the user to create an order"""

        queryset = self.filter(state__in=[OfferingStates.ACTIVE, OfferingStates.PAUSED])

        if user.is_anonymous:
            if not config.ANONYMOUS_USER_CAN_VIEW_OFFERINGS:
                return self.none()
            else:
                return self._exclude_restricted_offerings(
                    queryset.filter(shared=True), user
                )

        # Staff/support ALWAYS see all offerings regardless of visibility setting
        if user.is_staff or user.is_support:
            plans = _model("Plan").objects.filter(archived=False)
            return queryset.filter(
                Q(shared=True) | Q(plans__in=plans) | Q(parent__plans__in=plans)
            ).distinct()

        # Get user's organization groups
        user_organization_groups = get_organization_groups(user)

        # Filter plans by user's organization groups
        accessible_plans = (
            _model("Plan")
            .objects.filter(
                Q(organization_groups__isnull=True)
                | Q(organization_groups__in=user_organization_groups)
            )
            .filter(archived=False)
        )

        # Get user connections
        connected_projects = get_connected_projects(user)
        connected_customers = get_connected_customers(user)
        connected_offerings = get_connected_offerings(user)

        # catalog.pat_catalog.shared_offerings_q narrows this for a token
        # bound to organizations by the same modes: change the two together.
        visibility_mode = getattr(
            config, "RESTRICTED_OFFERING_VISIBILITY_MODE", "show_all"
        )

        # require_membership: user must belong to at least one org/project
        if visibility_mode == "require_membership":
            has_membership = (
                connected_customers.exists()
                or connected_projects.exists()
                or connected_offerings.exists()
            )
            if not has_membership:
                return self.none()
            # Fall through to hide_inaccessible logic for members
            visibility_mode = "hide_inaccessible"

        if visibility_mode == "hide_inaccessible":
            # Shared offerings: must match org groups AND have accessible plans
            shared_filter = (
                Q(shared=True, organization_groups__isnull=True)
                | Q(shared=True, organization_groups__in=user_organization_groups)
            ) & (Q(plans__in=accessible_plans) | Q(parent__plans__in=accessible_plans))

            # Private offerings: user connected AND has plan access
            private_filter = (
                Q(customer__in=connected_customers)
                | Q(project__in=connected_projects)
                | Q(id__in=connected_offerings)
            ) & (Q(plans__in=accessible_plans) | Q(parent__plans__in=accessible_plans))

            return self._exclude_restricted_offerings(
                queryset.filter(shared_filter | private_filter).distinct(), user
            )
        else:
            # "show_all" or "show_restricted_disabled" - return all shared offerings
            # (show_restricted_disabled is handled by frontend marking)
            return self._exclude_restricted_offerings(
                queryset.filter(
                    Q(shared=True)
                    | (
                        (
                            Q(customer__in=connected_customers)
                            | Q(project__in=connected_projects)
                            | Q(id__in=connected_offerings)
                        )
                        & (
                            Q(plans__in=accessible_plans)
                            | Q(parent__plans__in=accessible_plans)
                        )
                    )
                ).distinct(),
                user,
            )

    def filter_for_customer(self, value):
        if not is_uuid_like(value):
            return self.none()
        try:
            customer = structure_models.Customer.objects.get(uuid=value)
        except structure_models.Customer.DoesNotExist:
            return self.none()

        # Subqueries, not a join through the groups: an offering would be
        # listed once per group it has, or per group it shares with the
        # customer. A choice filter's DISTINCT used to hide that.
        grouped = self.model.objects.filter(organization_groups__isnull=False)
        shared_with_customer = self.model.objects.filter(
            organization_groups__in=customer.organization_groups.all()
        )
        return self.filter(
            Q(shared=True) & ~Q(pk__in=grouped.values("pk"))
            | Q(shared=True, pk__in=shared_with_customer.values("pk"))
            | Q(customer__uuid=value)
        )

    def filter_for_service_manager(self, value):
        if not is_uuid_like(value):
            return self.none()

        try:
            user = User.objects.get(uuid=value)
        except User.DoesNotExist:
            return self.none()

        return self.filter(shared=True, id__in=get_connected_offerings(user))

    def filter_for_project(self, value):
        if not is_uuid_like(value):
            return self.none()
        return self.filter(Q(shared=True) | Q(project__uuid=value))

    def filter_importable(self, user):
        # Import is limited to staff for shared offerings and to staff/owners for private offerings

        if user.is_staff:
            return self

        return self.filter(
            shared=False,
            customer__in=get_connected_customers(user, RoleEnum.CUSTOMER_OWNER),
        )


class OfferingManager(MixinManager):
    def get_queryset(self) -> OfferingQuerySet:
        return OfferingQuerySet(self.model, using=self._db)


class ResourceQuerySet(django_models.QuerySet["models.Resource"]):
    # What filter_for_service_consumer leaves. Change the two together.
    CONSUMER_VISIBILITY = (
        f"Resources of projects where the caller holds "
        f"{PermissionEnum.LIST_RESOURCES.value} on the project or its "
        "organization, and resources they hold a role on, directly or on one "
        "of their resource projects. Staff, support and holders of "
        f"{PermissionEnum.LIST_RESOURCES.value} site-wide see all."
    )

    def filter_for_service_consumer(self, user, read_only=False):
        """Resources ``user`` reaches as a consumer. ``read_only`` also lets
        through the resources an app grants read-only access to, one by one
        (not everything in a project it grants); pass it only from list and
        retrieve paths, as those grants carry no permission."""
        if user.is_anonymous or user.is_staff or user.is_support:
            return self

        if global_grant_sees_all(user, PermissionEnum.LIST_RESOURCES):
            return self

        connected_projects = get_connected_projects_by_permission(
            user, PermissionEnum.LIST_RESOURCES
        )
        connected_customers = get_connected_customers_by_permission(
            user, PermissionEnum.LIST_RESOURCES
        )
        # Direct UserRole on Resource or ResourceProject grants read-only
        # visibility of the parent Resource regardless of the LIST_RESOURCES
        # permission on the project / customer chain.
        direct_resource_ids = get_user_direct_resource_ids(user)
        rp_resource_ids = get_user_resource_project_resource_ids(user)
        query = (
            Q(project__in=connected_projects)
            | Q(project__customer__in=connected_customers)
            | Q(id__in=direct_resource_ids)
            | Q(id__in=rp_resource_ids)
        )
        if read_only:
            query |= get_read_only_resource_q(user)
        return self.filter(query).distinct()

    # What filter_for_service_provider leaves. Change the two together.
    PROVIDER_VISIBILITY = (
        "Resources of offerings of organizations where the caller holds any "
        "role, of offerings of a service provider they hold a role on, and of "
        "offerings they hold a role on. Staff, support and holders of "
        f"{PermissionEnum.LIST_RESOURCES.value} site-wide see all."
    )

    def filter_for_service_provider(self, user):
        if user.is_staff or user.is_support:
            return self

        if global_grant_sees_all(user, PermissionEnum.LIST_RESOURCES):
            return self

        connected_customers = get_connected_customers(user)
        connected_service_providers = get_connected_serviceproviders(user)
        connected_offerings = get_connected_offerings(user)

        return self.filter(
            Q(offering__customer__in=connected_customers)
            | Q(offering__customer__serviceprovider__in=connected_service_providers)
            | Q(offering__in=connected_offerings)
        ).distinct()

    def filter_for_user(self, user, via_resource_projects=True):
        """Resources ``user`` holds any role on or above. With
        ``via_resource_projects=False`` a role held only on one of a
        resource's resource projects does not count: what is left are the
        resources whose every resource project the user may see."""
        if user.is_staff or user.is_support:
            return self
        if global_grant_sees_all(user, PermissionEnum.LIST_RESOURCES):
            return self
        query = (
            Q(project__in=get_connected_projects(user))
            | Q(project__customer__in=get_connected_customers(user))
            | Q(id__in=get_user_direct_resource_ids(user))
        )
        if via_resource_projects:
            query |= Q(id__in=get_user_resource_project_resource_ids(user))
        return self.filter(query).distinct()


def get_user_direct_resource_ids(user):
    """IDs of Resources where the user has a direct UserRole."""
    resource_ct = ContentType.objects.get_for_model(_model("Resource"))
    return get_scope_ids(user, resource_ct)


def get_user_resource_project_ids(user):
    """IDs of ResourceProjects where the user has a direct UserRole."""
    rp_ct = ContentType.objects.get_for_model(_model("ResourceProject"))
    return get_scope_ids(user, rp_ct)


def get_user_resource_project_resource_ids(user):
    """IDs of Resources whose ResourceProjects the user has a UserRole on."""
    return (
        _model("ResourceProject")
        .available_objects.filter(id__in=get_user_resource_project_ids(user))
        .values_list("resource_id", flat=True)
    )


def _user_resource_descended_resource_ids_qs(user):
    """Lazy QuerySet of Resource IDs reachable via the user's Resource OR
    ResourceProject UserRoles. Filters by content-type app_label/model
    directly to avoid a per-call ``ContentType.objects.get_for_model`` round
    trip — the join folds into the outer SQL as a subquery."""
    direct_role_ids = UserRole.objects.filter(
        user=user,
        is_active=True,
        content_type__app_label="marketplace",
        content_type__model="resource",
    ).values_list("object_id", flat=True)
    rp_role_ids = UserRole.objects.filter(
        user=user,
        is_active=True,
        content_type__app_label="marketplace",
        content_type__model="resourceproject",
    ).values_list("object_id", flat=True)
    rp_resource_ids = (
        _model("ResourceProject")
        .available_objects.filter(id__in=rp_role_ids)
        .values_list("resource_id", flat=True)
    )
    return _model("Resource").objects.filter(
        Q(id__in=direct_role_ids) | Q(id__in=rp_resource_ids)
    )


def get_user_resource_descended_project_ids(user):
    """Lazy QuerySet of structure Project IDs reachable via the user's
    Resource or ResourceProject UserRoles. Returned as a single QuerySet so
    callers can fold it into ``Q(id__in=...)`` as a SQL subquery without
    forcing evaluation."""
    return _user_resource_descended_resource_ids_qs(user).values_list(
        "project_id", flat=True
    )


def get_user_resource_descended_customer_ids(user):
    """Lazy QuerySet of Customer IDs reachable via the user's Resource or
    ResourceProject UserRoles. See ``get_user_resource_descended_project_ids``."""
    return _user_resource_descended_resource_ids_qs(user).values_list(
        "project__customer_id", flat=True
    )


def get_user_managed_service_provider_customer_ids(user):
    """Lazy QuerySet of Customer IDs whose ServiceProvider the user holds any
    active role on. The role sits on the provider, not on its customer, so
    ``get_connected_customers`` never sees it; it lets the user find the
    organization in the portal, nothing more. Uses the same notion of a
    provider-side role as ``OfferingQuerySet.filter_for_user``."""
    return (
        _model("ServiceProvider")
        .objects.filter(id__in=get_connected_serviceproviders(user))
        .values_list("customer_id", flat=True)
    )


class ResourceManager(MixinManager):
    def get_queryset(self) -> ResourceQuerySet:
        return ResourceQuerySet(self.model, using=self._db)


class PlanQuerySet(django_models.QuerySet):
    def filter_for_customer(self, value):
        customer = structure_models.Customer.objects.get(uuid=value)
        return self.filter(
            Q(organization_groups__isnull=True)
            | Q(
                organization_groups__isnull=False,
                organization_groups__in=customer.organization_groups.all(),
            )
        )

    # TODO: Remove after migration of clients to a new endpoint
    def filter_by_plan_availability_for_user(self, user):
        queryset = self.filter(
            offering__state__in=(
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
            ),
            archived=False,
        )

        if user.is_anonymous:
            if not config.ANONYMOUS_USER_CAN_VIEW_PLANS:
                return self.none()
            else:
                return queryset.filter(offering__shared=True)

        connected_projects = get_connected_projects(user)
        connected_customers = get_connected_customers(user)
        connected_offerings = get_connected_offerings(user)

        q1 = Q(organization_groups__isnull=True) | Q(
            organization_groups__in=get_organization_groups(user)
        )
        q2 = (
            Q(offering__customer__in=connected_customers)
            | Q(offering__project__in=connected_projects)
            | Q(offering__in=connected_offerings)
        )
        q3 = Q(offering__shared=True)
        return queryset.filter(q3 | (q2 & q1)).distinct()


class PlanManager(MixinManager):
    def get_queryset(self):
        return PlanQuerySet(self.model, using=self._db)


def get_connected_offerings(user, role=None):
    """Ids of the offerings the user acts on as their provider.

    ``role`` narrows the grants to that role (by name or template). Without
    it, a grant counts only when its role grants something: the offering
    manager role, or any role that carries a permission. A role on the
    offering with no permissions at all -- one a deployment defines to name
    people for work elsewhere, such as technical reviewers of proposals --
    opens nothing on the provider side: not the offering, its plans nor its
    resources.
    """
    content_type = ContentType.objects.get_for_model(_model("Offering"))
    if role:
        return get_scope_ids(user, content_type, role)
    return (
        UserRole.objects.filter(is_active=True, user=user, content_type=content_type)
        .filter(
            Q(role__name=RoleEnum.OFFERING_MANAGER)
            | Q(role__template__name=RoleEnum.OFFERING_MANAGER)
            | Q(role__permissions__isnull=False)
        )
        .order_by()
        .values_list("object_id", flat=True)
        .distinct()
    )


def get_connected_offerings_by_permission(
    user, permission
) -> django_models.QuerySet[int]:
    """Offering ids on which the user holds ``permission``.

    Matched on each grant's own role permissions, as ``has_permission`` does,
    rather than on the names of roles that hold the permission.
    """
    content_type = ContentType.objects.get_for_model(_model("Offering"))
    return get_scope_ids(user, content_type, permission=permission)


# What filter_orders_for_user leaves. Change the two together.
ORDERS_VISIBLE_TO_USER = (
    f"Orders of projects where the caller holds {PermissionEnum.LIST_ORDERS.value} "
    "on the project or its organization, and orders for offerings where they "
    "hold it on the offering, on the offering's organization or on its service "
    "provider. Staff, support and holders of it site-wide see all."
)


def filter_orders_for_user(queryset, user):
    """Restrict an Order queryset to the rows the user is allowed to list.

    Orders are visible to both the service consumer and the service provider.
    Shared by OrderViewSet and by the media access rule for order attachments,
    so a download cannot outlive the permission that the API itself enforces.
    """
    if not user.is_authenticated:
        return queryset.none()

    if user.is_staff or user.is_support:
        return queryset

    if global_grant_sees_all(user, PermissionEnum.LIST_ORDERS):
        return queryset

    connected_projects = get_connected_projects_by_permission(
        user, PermissionEnum.LIST_ORDERS
    )
    connected_customers = get_connected_customers_by_permission(
        user, PermissionEnum.LIST_ORDERS
    )
    # A ServiceProvider-scoped grant counts for the provider side only, never
    # for orders the provider organization places as a consumer.
    provider_customers = get_connected_provider_customers_by_permission(
        user, PermissionEnum.LIST_ORDERS
    )
    connected_offerings = get_connected_offerings_by_permission(
        user, PermissionEnum.LIST_ORDERS
    )
    return queryset.filter(
        Q(project__in=connected_projects)
        | Q(project__customer__in=connected_customers)
        | Q(offering__customer__in=provider_customers)
        | Q(offering__in=connected_offerings)
    )


def get_connected_serviceproviders(user, role=None):
    content_type = ContentType.objects.get_for_model(_model("ServiceProvider"))
    return get_scope_ids(user, content_type, role)


def get_connected_provider_customers_by_permission(user, permission):
    """Ids of the provider organizations on which the user holds ``permission``.

    A provider-side right can come from a role on the organization (an owner,
    or a custom least-privilege provider role) or from a role on its
    ServiceProvider (a service provider manager), so both are collected.

    Each grant is matched on its own role's permissions, as ``has_permission``
    does. Matching role names instead would let an organization clone that
    staff narrowed keep a permission its template still holds.
    """
    customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
    provider_ct = ContentType.objects.get_for_model(_model("ServiceProvider"))
    return structure_models.Customer.objects.filter(
        Q(id__in=get_scope_ids(user, customer_ct, permission=permission))
        | Q(serviceprovider__in=get_scope_ids(user, provider_ct, permission=permission))
    ).values_list("id", flat=True)


# What filter_offering_permissions leaves. Change the two together.
OFFERING_PERMISSIONS_VISIBILITY = (
    "offering manager roles held by the caller, and those on offerings of "
    "organizations where the caller holds a role. Staff and support see all."
)


def filter_offering_permissions(user, is_active=True):
    if user.is_anonymous:
        return UserRole.objects.none()

    queryset = UserRole.objects.filter(
        content_type=ContentType.objects.get_for_model(_model("Offering")),
        role__name=RoleEnum.OFFERING_MANAGER,
        is_active=is_active,
    ).order_by("-created")

    if not (user.is_staff or user.is_support):
        visible_offerings = _model("Offering").objects.filter(
            customer__in=get_connected_customers(user)
        )
        queryset = queryset.filter(
            Q(user=user) | Q(object_id__in=visible_offerings)
        ).distinct()

    return queryset
