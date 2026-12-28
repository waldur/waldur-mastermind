"""Which project teams a user may list, as a queryset condition.

Mirrors ``ProjectViewSet.can_view_scope_team`` for a whole list of projects at
once, so a filter or a batch-loaded field asks the database once rather than
once per project.
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.permissions.enums import TEAM_VIEW_PERMISSIONS, TYPE_MAP
from waldur_core.permissions.models import RolePermission, UserRole
from waldur_core.structure import managers, models


def _roles_viewing_team(user, scope_type):
    return UserRole.objects.filter(
        user=user,
        is_active=True,
        content_type=ContentType.objects.get_by_natural_key(*scope_type),
        role_id__in=RolePermission.objects.filter(
            permission=TEAM_VIEW_PERMISSIONS[scope_type].value
        ).values("role_id"),
    ).values("object_id")


def get_team_visible_project_q(request) -> Q | None:
    """``Q`` on Project for the projects whose team the request's user may
    list; None when that is every project the view lists.

    A view listing projects for a role of its own, such as a service
    provider's, gives its rule with ``get_team_visible_project_q()``.
    """
    view = (getattr(request, "parser_context", None) or {}).get("view")
    view_rule = getattr(view, "get_team_visible_project_q", None)
    if view_rule is not None:
        return view_rule()
    return get_user_team_visible_project_q(request.user)


def get_user_team_visible_project_q(user) -> Q | None:
    """``Q`` on Project for the projects whose team ``user`` may list through
    their own roles; None when that is every project (staff and support)."""
    if user.is_staff or user.is_support:
        return None
    projects_with_team_role = models.Project.objects.filter(
        id__in=_roles_viewing_team(user, TYPE_MAP["project"])
    ).values("customer_id")
    q = Q(customer_id__in=_roles_viewing_team(user, TYPE_MAP["customer"])) | Q(
        customer_id__in=projects_with_team_role
    )
    read_only_q = managers.get_read_only_project_q(user)
    if read_only_q:
        q |= read_only_q
    return q
