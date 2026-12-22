"""What a personal access token bound to entities sees in the public catalog.

A binding narrows where a token acts. In the public catalog a bound token
sees, besides the offerings its binding reaches, the shared offerings and the
plans that the organizations it is bound to could see (#1705). Organization
groups count only through those organizations, never through the user's
other ones, and an offering restricted to roles needs one of them held where
the token can order, or a resource of it there.

These rules narrow only the public catalog's views (``pat_public_catalog``),
and never a staff or support user, whom the catalog does not restrict.
"""

import dataclasses
from collections.abc import Callable

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.configuration import config
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.pat_filtering import pat_bindings
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import get_organization_groups
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OfferingVisibilityModes

# RESTRICTED_OFFERING_VISIBILITY_MODE values in which a shared offering
# restricted to organization groups, or with no plan of the caller's groups,
# is hidden from callers outside them. In the others every caller, anonymous
# ones included, sees it, and only its plans are restricted. Mirrors
# OfferingQuerySet.filter_by_ordering_availability_for_user: change the two
# together.
GROUP_HIDING_MODES = (
    OfferingVisibilityModes.HIDE_INACCESSIBLE,
    OfferingVisibilityModes.REQUIRE_MEMBERSHIP,
)
DEFAULT_VISIBILITY_MODE = OfferingVisibilityModes.SHOW_ALL


@dataclasses.dataclass(frozen=True)
class BoundScopes:
    """Where a token's bindings let it browse and order.

    ``customer_ids``: the organizations bound, those of bound projects and
    those of bound service providers. Their organization groups count.
    ``project_ids``: the projects the token can order in: bound projects, and
    every project of an organization bound directly or through a service
    provider. An organization reached only through a bound project does not
    lend its other projects.
    ``whole_customer_ids``: the organizations bound directly or through a
    service provider, which the token reaches whole, projects or not.
    """

    customer_ids: frozenset[int]
    project_ids: frozenset[int]
    whole_customer_ids: frozenset[int]

    @classmethod
    def of(cls, ids: dict[str, set[int]]) -> "BoundScopes":
        whole_customers = set(ids.get("customer", ()))
        if ids.get("service_provider"):
            whole_customers |= set(
                catalog_models.ServiceProvider.objects.filter(
                    id__in=ids["service_provider"]
                ).values_list("customer_id", flat=True)
            )
        bound_projects = structure_models.Project.available_objects.filter(
            id__in=ids.get("project", ())
        ).values_list("id", "customer_id")
        project_ids = {project_id for project_id, _ in bound_projects}
        project_ids |= set(
            structure_models.Project.available_objects.filter(
                customer_id__in=whole_customers
            ).values_list("id", flat=True)
        )
        customer_ids = whole_customers | {c for _, c in bound_projects}
        return cls(
            frozenset(customer_ids),
            frozenset(project_ids),
            frozenset(whole_customers),
        )

    def organization_groups(self, user) -> set[int]:
        """Ids of the bound organizations' groups that are also the user's:
        the binding only narrows what the user may see."""
        return set(
            structure_models.OrganizationGroup.objects.filter(
                customers__in=self.customer_ids
            )
            .filter(id__in=get_organization_groups(user))
            .values_list("id", flat=True)
        )

    def role_names(self, user) -> set[str]:
        """Names of the active roles the user holds where the token can order:
        on one of its projects or on that project's organization, as
        ``user_holds_role_in_project_scope`` checks an order, and on an
        organization bound whole even before it has a project, so its owner
        can find what to order into the first one."""
        customer_ids = set(self.whole_customer_ids) | set(
            structure_models.Project.available_objects.filter(
                id__in=self.project_ids
            ).values_list("customer_id", flat=True)
        )
        return set(
            UserRole.objects.filter(is_active=True, user=user)
            .filter(
                Q(
                    content_type=ContentType.objects.get_for_model(
                        structure_models.Customer
                    ),
                    object_id__in=customer_ids,
                )
                | Q(
                    content_type=ContentType.objects.get_for_model(
                        structure_models.Project
                    ),
                    object_id__in=self.project_ids,
                )
            )
            .values_list("role__name", flat=True)
        )


def _is_unrestricted(user) -> bool:
    return user.is_staff or user.is_support


def _plans_q(groups: set[int]) -> Q:
    return Q(organization_groups__isnull=True) | Q(organization_groups__in=groups)


def shared_offerings_q(
    ids: dict[str, set[int]],
    user,
    consumed_offering_ids: Callable[[frozenset[int]], object],
) -> Q:
    """The shared offerings the public catalog shows a bound token beyond what
    its binding reaches. The view's queryset is already limited to what the
    user may see, so this only narrows it.

    ``consumed_offering_ids(project_ids)`` returns the ids of the offerings
    with a resource in those projects, as a subquery: the resources context
    answers it, which catalog does not import.
    """
    if _is_unrestricted(user):
        return Q(shared=True)
    scopes = BoundScopes.of(ids)
    q = Q(shared=True)

    # Restricted to roles: kept with a listed role where the token can order,
    # or with a resource of it there, as the session keeps it with a resource
    # in a project of the user's.
    unrestricted = (
        ~Q(plugin_options__has_key="restricted_to_roles")
        | Q(plugin_options__restricted_to_roles=[])
        | Q(plugin_options__restricted_to_roles=None)
    )
    role_names = scopes.role_names(user)
    if role_names:
        unrestricted |= Q(
            plugin_options__restricted_to_roles__has_any_keys=sorted(role_names)
        )
    if scopes.project_ids:
        unrestricted |= Q(id__in=consumed_offering_ids(scopes.project_ids))
    q &= unrestricted

    mode = getattr(
        config, "RESTRICTED_OFFERING_VISIBILITY_MODE", DEFAULT_VISIBILITY_MODE
    )
    if mode in GROUP_HIDING_MODES:
        groups = scopes.organization_groups(user)
        plans = catalog_models.Plan.objects.filter(archived=False).filter(
            _plans_q(groups)
        )
        q &= _plans_q(groups) & (Q(plans__in=plans) | Q(parent__plans__in=plans))
    return q


_CACHE_ATTR = "_pat_plan_organization_groups"


def plan_organization_groups(request, view):
    """The organization groups whose plans the public catalog shows the
    caller, or None to use the user's own: always outside the catalog's views
    (``pat_public_catalog``), for staff and support, and for a request not
    made with a bound token. For a bound token: the bound organizations'
    groups among the user's. Worked out once per request: serializers call it
    for every offering of a list."""
    if not getattr(view, "pat_public_catalog", False):
        return None
    if not hasattr(request, _CACHE_ATTR):
        ids = pat_bindings(request)
        user = request.user
        groups = (
            None
            if ids is None or _is_unrestricted(user)
            else BoundScopes.of(ids).organization_groups(user)
        )
        setattr(request, _CACHE_ATTR, groups)
    return getattr(request, _CACHE_ATTR)
