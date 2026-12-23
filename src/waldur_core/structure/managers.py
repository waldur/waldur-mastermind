from typing import TypeVar

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Model, QuerySet

from waldur_core.core import utils as core_utils
from waldur_core.core.managers import GenericKeyMixin, get_active_tokens  # noqa: F401
from waldur_core.core.models import User
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.permissions.pat_filtering import combine_or, ids_q
from waldur_core.permissions.utils import (
    get_scope_ids,
    get_user_ids,
    global_grant_sees_all,
)
from waldur_core.structure import hooks as structure_hooks
from waldur_core.structure import models as structure_models


def build_filter(path, ids):
    if path == "self":
        path = "id"
    return models.Q(**{f"{path}__in": ids})


T = TypeVar("T", bound=Model)


def filter_queryset_for_user[T: Model](
    queryset: QuerySet[T],
    user: User,
    read_only: bool = False,
    *,
    sees_all: bool | None = None,
) -> QuerySet[T]:
    """Narrow ``queryset`` to the objects ``user`` may see.

    ``sees_all`` says whether the caller reaches every row instead. It
    defaults to the user's staff or support flag; a write path passes
    ``has_staff_or_support_read_access(request)``, so that support, which
    only reads, and a token without the staff or support scope reach only
    what the user's roles do.

    ``read_only`` additionally lets through the projects an app grants
    read-only access to (see ``register_read_only_project_provider``) and,
    for models declaring ``Permissions.read_only_resource_path``, whatever
    belongs to the resources an app grants read-only access to (see
    ``register_read_only_resource_provider``). A project grant opens the
    project itself, never everything in it. Pass ``read_only`` only from read
    paths: those grants carry no permission, so any other action must keep
    seeing the plain role-based queryset.
    """

    def get_customer_subquery(path):
        if list_permission:
            connected_customers = get_connected_customers_by_permission(
                user, list_permission
            )
        else:
            connected_customers = get_connected_customers(user)
        return build_filter(path, connected_customers)

    def get_project_subquery(path):
        if list_permission:
            connected_projects = get_connected_projects_by_permission(
                user, list_permission
            )
        else:
            connected_projects = get_connected_projects(user)
        query = build_filter(path, connected_projects)
        if read_only and path == "self":
            query |= get_read_only_project_q(user)
        return query

    if queryset is None:
        return queryset

    if user is None or not user.is_authenticated or not user.is_active:
        return queryset.none()

    if sees_all is None:
        sees_all = user.is_staff or user.is_support
    if sees_all:
        return queryset

    try:
        # Models that filter by role declare it; the others are handled below.
        permissions = queryset.model.Permissions  # ty: ignore[invalid-attribute-access]
    except AttributeError:
        return queryset

    list_permission = getattr(permissions, "list_permission", None)

    # A site-wide grant of this model's list permission is the whole table.
    # An action permission is not. is_support remains the blanket read above.
    if global_grant_sees_all(user, list_permission):
        return queryset

    subquery = models.Q()

    customer_path = getattr(permissions, "customer_path", None)
    project_path = getattr(permissions, "project_path", None)

    if customer_path:
        if isinstance(customer_path, list | tuple):
            for p in customer_path:
                subquery |= get_customer_subquery(p)
        else:
            subquery |= get_customer_subquery(customer_path)

    if project_path:
        if isinstance(project_path, list | tuple):
            for p in project_path:
                subquery |= get_project_subquery(p)
        else:
            subquery |= get_project_subquery(project_path)

    read_only_resource_path = getattr(permissions, "read_only_resource_path", None)
    if read_only and read_only_resource_path:
        subquery |= get_read_only_resource_q(user, read_only_resource_path)

    build_query = getattr(permissions, "build_query", None)
    if build_query:
        subquery |= build_query(user)

    if issubclass(queryset.model, PermissionMixin) and issubclass(
        queryset.model, Model
    ):
        content_type = ContentType.objects.get_for_model(queryset.model)
        subquery |= models.Q(id__in=get_scope_ids(user, content_type))

    # Resource and ResourceProject UserRoles confer read-only visibility of
    # the parent project / customer so role-holders can render the UI. The
    # helpers return lazy QuerySets — the lookup folds into the outer SQL
    # as a subquery without an extra round-trip.
    if queryset.model is structure_models.Project:
        rp_project_qs = _get_resource_role_project_ids_qs(user)
        if rp_project_qs is not None:
            subquery |= models.Q(id__in=rp_project_qs)
    elif queryset.model is structure_models.Customer:
        rp_customer_qs = _get_resource_role_customer_ids_qs(user)
        if rp_customer_qs is not None:
            subquery |= models.Q(id__in=rp_customer_qs)

    if not subquery:
        return queryset

    return queryset.filter(subquery).distinct()


_read_only_project_providers: list = []
_read_only_resource_providers: list = []


def register_read_only_project_provider(provider) -> None:
    """Register ``provider(user)``, returning a lazy QuerySet of the ids of
    projects ``user`` may read without holding any role on them.

    This is how an app outside structure grants read-only project access
    without core importing it. The grant is visibility only: it confers no
    permission, so every write and every permission-checked action still
    refuses the user. It opens the project record, not its contents: the
    resources in it are granted separately, one by one, through
    ``register_read_only_resource_provider``.
    """
    if provider not in _read_only_project_providers:
        _read_only_project_providers.append(provider)


def register_read_only_resource_provider(provider) -> None:
    """Register ``provider(user)``, returning a lazy QuerySet of the ids of
    marketplace resources ``user`` may read without holding any role on them
    or on their project. Visibility only, as for project grants."""
    if provider not in _read_only_resource_providers:
        _read_only_resource_providers.append(provider)


def _read_only_q(providers, user, path: str) -> models.Q:
    q = models.Q()
    if user is None or not user.is_authenticated:
        return q
    for provider in providers:
        q |= models.Q(**{f"{path}__in": provider(user)})
    return q


def get_read_only_project_q(user, path: str = "id") -> models.Q:
    """``Q`` matching ``path`` against the read-only project grants of
    ``user``; empty when no provider grants anything. The provider querysets
    stay lazy and fold into the caller's SQL as subqueries."""
    return _read_only_q(_read_only_project_providers, user, path)


def get_read_only_resource_q(user, path: str = "id") -> models.Q:
    """``Q`` matching ``path`` against the read-only resource grants of
    ``user``; empty when no provider grants anything. Lazy, as above."""
    return _read_only_q(_read_only_resource_providers, user, path)


def get_read_only_only_project_ids(user, project_ids=None) -> set:
    """Subset of ``project_ids`` (all projects when ``None``) that ``user``
    reaches solely through a read-only grant, i.e. not through any role.
    Serializers use it to keep financial figures and backend details away
    from such readers.

    For users without any grant this costs one query that returns nothing.
    """
    if not user or not user.is_authenticated or user.is_staff or user.is_support:
        return set()
    read_only_q = get_read_only_project_q(user)
    if not read_only_q:
        return set()
    granted_qs = structure_models.Project.objects.filter(read_only_q)
    if project_ids is not None:
        granted_qs = granted_qs.filter(id__in=project_ids)
    granted = set(granted_qs.order_by().values_list("id", flat=True))
    if not granted:
        return set()
    otherwise_visible = filter_queryset_for_user(
        structure_models.Project.objects.filter(id__in=granted), user
    ).values_list("id", flat=True)
    return granted - set(otherwise_visible)


def _projects_with_visible(
    user, open_levels
) -> "QuerySet[structure_models.Project, int]":
    """Ids of the projects the user holds a role on whose organization's
    project_billing_visibility is one of ``open_levels``, or ``managers`` with
    the user a manager or administrator of the project."""
    visibility = structure_models.ProjectBillingVisibility
    managed = get_connected_projects(
        user, list(structure_models.PROJECT_BILLING_MANAGER_ROLES)
    )
    return (
        structure_models.Project.objects.filter(
            models.Q(
                customer__project_billing_visibility__in=open_levels,
                id__in=get_connected_projects(user),
            )
            | models.Q(
                customer__project_billing_visibility=visibility.MANAGERS,
                id__in=managed,
            )
        )
        .order_by()
        .values_list("id", flat=True)
    )


def get_projects_with_visible_billing(
    user,
) -> "QuerySet[structure_models.Project, int]":
    """Ids of the projects whose costs ``user`` sees through a role on the
    project itself, as each organization's ``project_billing_visibility``
    allows. Roles on the organization are not considered here: callers check
    them on their own terms."""
    return _projects_with_visible(user, [structure_models.ProjectBillingVisibility.ALL])


def get_projects_with_visible_credit(user) -> "QuerySet[structure_models.Project, int]":
    """Ids of the projects whose credit ``user`` sees through a role on the
    project itself. Credit stays open to every project role unless the
    organization shows project billing to managers only: hiding costs from a
    project (``none``) never hid its credit."""
    visibility = structure_models.ProjectBillingVisibility
    return _projects_with_visible(user, [visibility.ALL, visibility.NONE])


def project_billing_q(user, path: str = "project") -> models.Q:
    """``Q`` letting project roles reach rows whose project is at ``path`` as
    far as the organization shows them the project's costs. For
    ``Permissions.build_query``."""
    return models.Q(**{f"{path}__in": get_projects_with_visible_billing(user)})


def project_credit_q(user, path: str = "project") -> models.Q:
    """As :func:`project_billing_q`, for a project's credit."""
    return models.Q(**{f"{path}__in": get_projects_with_visible_credit(user)})


def _billing_concealment_candidates(user, project_ids, levels):
    """Of ``project_ids``, the projects of organizations at one of ``levels``
    on which ``user`` holds no organization role. Staff and support see every
    project's costs."""
    if not user or not user.is_authenticated or user.is_staff or user.is_support:
        return None
    return (
        structure_models.Project.objects.filter(
            id__in=project_ids, customer__project_billing_visibility__in=levels
        )
        .exclude(customer__in=get_connected_customers(user))
        .order_by()
    )


def get_billing_concealed_project_ids(user, project_ids) -> set:
    """Subset of ``project_ids`` whose costs are kept from ``user``: projects
    of organizations that do not show costs to everyone in the project, which
    the user reaches without a project role that the organization's
    ``project_billing_visibility`` covers and without an organization role.
    That includes users who reach the project only through a resource."""
    visibility = structure_models.ProjectBillingVisibility
    candidates = _billing_concealment_candidates(
        user, project_ids, [visibility.MANAGERS, visibility.NONE]
    )
    if candidates is None:
        return set()
    return set(
        candidates.exclude(id__in=get_projects_with_visible_billing(user)).values_list(
            "id", flat=True
        )
    )


def get_credit_concealed_project_ids(user, project_ids) -> set:
    """Subset of ``project_ids`` whose credit is kept from ``user``: projects
    of organizations that show billing to managers only, which the user
    reaches without being their manager or administrator and without an
    organization role."""
    candidates = _billing_concealment_candidates(
        user, project_ids, [structure_models.ProjectBillingVisibility.MANAGERS]
    )
    if candidates is None:
        return set()
    return set(
        candidates.exclude(id__in=get_projects_with_visible_credit(user)).values_list(
            "id", flat=True
        )
    )


def _get_resource_role_project_ids_qs(user):
    """Lazy QuerySet of structure Project IDs reachable via the user's
    Resource / ResourceProject UserRoles.

    Returns ``None`` when the marketplace module is not installed.
    """
    return structure_hooks.get_resource_role_project_ids(user)


def _get_resource_role_customer_ids_qs(user):
    """Lazy QuerySet of Customer IDs reachable via the user's Resource /
    ResourceProject UserRoles. See ``_get_resource_role_project_ids_qs``."""
    return structure_hooks.get_resource_role_customer_ids(user)


def get_service_provider_manager_customer_ids_qs(user):
    """Lazy QuerySet of Customer IDs whose ServiceProvider the user has a role on.

    Unlike resource roles, this is deliberately kept out of
    ``filter_queryset_for_user``: it only makes the organization listable and
    readable through ``/api/customers/``, never visible to the many other
    callers (invoices, credits, chat tools) that scope by customer.

    Returns ``None`` when the marketplace module is not installed.
    """
    return structure_hooks.get_service_provider_manager_customer_ids(user)


def get_service_provider_manager_only_customer_ids(user, customer_ids=None) -> set:
    """Subset of ``customer_ids`` (all organizations when ``None``) the user
    reaches solely through a service provider role, i.e. not visible via
    ``filter_queryset_for_user``.

    This is the single definition of "manager only". Note that an offering
    role on one of the provider's offerings does not confer customer
    visibility in ``filter_queryset_for_user``, so such a user is still
    "manager only" here; clients must not infer otherwise from the
    ``customer_uuid`` on offering permissions."""
    if not user.is_authenticated or user.is_staff or user.is_support:
        return set()
    managed_qs = get_service_provider_manager_customer_ids_qs(user)
    if managed_qs is None:
        return set()
    if customer_ids is not None:
        managed_qs = managed_qs.filter(customer_id__in=customer_ids)
    managed_ids = set(managed_qs)
    if not managed_ids:
        return set()
    otherwise_visible = filter_queryset_for_user(
        structure_models.Customer.objects.filter(id__in=managed_ids), user
    ).values_list("id", flat=True)
    return managed_ids - set(otherwise_visible)


def filter_customer_by_ip_address(ip_address):
    """Customers the given address may act on behalf of.

    Only subnets the organization marked as applying to portal sign-in count
    here. An entry added to reach a resource of some offering must never
    restrict who can sign in, so it is excluded — that separation is the whole
    reason the scope flag exists.

    A customer with no portal-scoped subnets is unrestricted. An address of
    None, one that could not be determined, is outside every subnet: only the
    unrestricted customers are returned. ``Exists`` rather
    than a join: the join form matched "has a row whose inet is null", which
    cannot express "has no portal-scoped rows at all", and duplicated customer
    ids once several subnets matched.
    """
    portal_subnets = structure_models.AccessSubnet.objects.filter(
        customer=models.OuterRef("pk"),
        applies_to_portal=True,
        inet__isnull=False,
    )
    customers = structure_models.Customer.objects.annotate(
        has_portal_subnets=models.Exists(portal_subnets)
    )
    if not ip_address:
        return customers.filter(has_portal_subnets=False).values_list("id", flat=True)
    return (
        customers.annotate(
            address_allowed=models.Exists(
                portal_subnets.filter(inet__net_contains_or_equals=ip_address)
            ),
        )
        .filter(models.Q(has_portal_subnets=False) | models.Q(address_allowed=True))
        .values_list("id", flat=True)
    )


def filter_queryset_by_user_ip(queryset, request):
    user = request.user
    # Already normalised, so never an unparseable value that would 500 the
    # inet lookup. None, an address that could not be determined, keeps the
    # restriction: such a caller sees what a caller outside every subnet sees.
    user_ip = core_utils.get_ip_address(request)

    if queryset is None:
        return queryset

    if user is None or not user.is_authenticated:
        return queryset.none()

    if user.is_staff or user.is_support:
        return queryset

    try:
        permissions = queryset.model.Permissions
    except AttributeError:
        return queryset

    customer_path = getattr(permissions, "customer_path", None)
    if not customer_path:
        return queryset

    subquery = models.Q()

    def get_subquery(c_path):
        if c_path == "self":
            path = "id__in"
            none_path = "id"
        else:
            path = c_path + "__id__in"
            none_path = c_path + "_id"

        customers_ids = filter_customer_by_ip_address(user_ip)
        return models.Q(**{path: customers_ids}) | models.Q(**{none_path: None})

    if isinstance(customer_path, list | tuple):
        for p in customer_path:
            subquery |= get_subquery(p)
    else:
        subquery |= get_subquery(customer_path)

    return queryset.filter(subquery)


class ServiceSettingsManager(GenericKeyMixin, models.Manager):
    """Allows to filter and get service settings by generic key"""


class SharedServiceSettingsManager(ServiceSettingsManager):
    def get_queryset(self):
        return super().get_queryset().filter(shared=True)


class PrivateServiceSettingsManager(ServiceSettingsManager):
    def get_queryset(self):
        return super().get_queryset().filter(shared=False)


def pat_filter_customers(ids):
    """The organizations a personal access token's bindings reach."""
    return ids_q("id", ids.get("customer"))


def pat_filter_projects(ids):
    """The projects a token's bindings reach: directly bound or under a bound organization."""
    return combine_or(
        ids_q("id", ids.get("project")),
        ids_q("customer_id", ids.get("customer")),
    )


def pat_filter_access_subnets(ids):
    """The access subnets a personal access token's bindings reach.

    An access subnet belongs to an organization, so only a binding on that
    organization reaches it: a binding on one of its projects or offerings
    does not reach the organization, and so not its subnets either.
    """
    return ids_q("customer_id", ids.get("customer"))


def pat_filter_end_date_change_requests(ids):
    """The project end date change requests a token's bindings reach: those
    of a project it is bound to, or of a project of an organization it is."""
    return combine_or(
        ids_q("project_id", ids.get("project")),
        ids_q("project__customer_id", ids.get("customer")),
    )


def get_connected_customers(user, role=None) -> QuerySet[Model, int]:
    """Customer **ids** the user holds a role on, despite the name.

    Use ``filter(customer__in=...)``; a membership test needs
    ``Customer.objects.filter(pk=..., id__in=...).exists()``.
    """
    ctype = ContentType.objects.get_for_model(structure_models.Customer)
    return get_scope_ids(user, ctype, role)


def get_connected_projects(user, role=None) -> QuerySet[Model, int]:
    """Project **ids** the user holds a role on, despite the name.

    Use ``filter(project__in=...)``; a membership test needs
    ``Project.objects.filter(pk=..., id__in=...).exists()``.
    """
    ctype = ContentType.objects.get_for_model(structure_models.Project)
    return get_scope_ids(user, ctype, role)


def get_connected_customers_by_permission(user, permission) -> QuerySet[Model, int]:
    """Customer **ids** on which the user holds ``permission``.

    Each grant is matched on its own role's permissions, as ``has_permission``
    does. Matching role names instead would let an organization clone that
    staff narrowed keep a permission its template still holds. A disabled role
    still counts: disabling only stops new assignments.
    """
    ctype = ContentType.objects.get_for_model(structure_models.Customer)
    return get_scope_ids(user, ctype, permission=permission)


def get_connected_projects_by_permission(user, permission) -> QuerySet[Model, int]:
    """Project **ids** on which the user holds ``permission``.

    Matched on each grant's own role permissions, as for
    :func:`get_connected_customers_by_permission`.
    """
    ctype = ContentType.objects.get_for_model(structure_models.Project)
    return get_scope_ids(user, ctype, permission=permission)


def get_customer_users(scope_ids, role=None):
    ctype = ContentType.objects.get_for_model(structure_models.Customer)
    return get_user_ids(ctype, scope_ids, role)


def get_project_users(scope_ids, role=None):
    ctype = ContentType.objects.get_for_model(structure_models.Project)
    return get_user_ids(ctype, scope_ids, role)


def get_visible_users(user):
    customer_users = get_customer_users(get_visible_customers(user))
    project_users = get_project_users(get_visible_projects(user))
    return customer_users.union(project_users)


def get_nested_customer_users(customer):
    customer_users = get_customer_users(customer.id)
    project_ids = structure_models.Project.available_objects.filter(
        customer=customer
    ).values_list("id", flat=True)
    project_users = get_project_users(project_ids)
    return customer_users.union(project_users)


def count_customer_users(customer):
    return get_nested_customer_users(customer).count()


def get_visible_customers(user):
    direct_projects = get_connected_projects(user)
    direct_customers = get_connected_customers(user)
    indirect_customers = structure_models.Project.available_objects.filter(
        id__in=direct_projects
    ).values_list("customer_id", flat=True)

    result = direct_customers.union(indirect_customers)
    for extra_qs in structure_hooks.iter_visible_customer_ids_querysets(user):
        result = result.union(extra_qs)
    return result


def get_visible_projects(user):
    direct_customers = get_connected_customers(user)
    direct_projects = get_connected_projects(user)
    indirect_projects = structure_models.Project.available_objects.filter(
        customer_id__in=direct_customers
    ).values_list("id", flat=True)
    return direct_projects.union(indirect_projects)


def get_organization_groups(user):
    return (
        structure_models.Customer.objects.filter(id__in=get_visible_customers(user))
        .values_list("organization_groups__id", flat=True)
        .distinct()
    )
