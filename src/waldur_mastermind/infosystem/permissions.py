"""Where a permission on an infosystem may be held: on the infosystem itself
(its team) or on its organization."""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from waldur_core.core import access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    has_permission,
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure import models as structure_models

from . import models

# Paths from an infosystem, and from a row that belongs to one.
SOURCES = ["*", "customer"]
CHILD_SOURCES = ["environment", "environment.customer"]


def can(request, permission: PermissionEnum, environment) -> bool:
    """Whether the caller holds ``permission`` on the infosystem or on its
    organization."""
    return has_permission_on_any_source(request, permission, environment, SOURCES)


def on_environment(permission: PermissionEnum):
    return [permission_factory(permission, SOURCES)]


def on_parent_environment(permission: PermissionEnum):
    return [permission_factory(permission, CHILD_SOURCES)]


def declared(permission: PermissionEnum, path: str = ""):
    """The access declaration of a check made in a serializer, on the
    infosystem at ``path`` (the object itself when empty)."""
    prefix = f"{path}." if path else ""
    return access.permission(permission, [path or "*", f"{prefix}customer"])


def environment_content_type():
    return ContentType.objects.get_for_model(models.InfosystemEnvironment)


def roles_granting(environment, permission: PermissionEnum):
    """The active roles on the infosystem itself that grant ``permission``:
    a role held on the organization does not count."""
    return (
        UserRole.objects.filter(
            content_type=environment_content_type(),
            object_id=environment.pk,
            is_active=True,
            user__is_active=True,
            role__is_active=True,
            role__permissions__permission=permission.value,
        )
        .filter(Q(expiration_time=None) | Q(expiration_time__gte=timezone.now()))
        .select_related("user", "role")
        .distinct()
    )


def dr_service_roles(environment):
    """The active roles on the infosystem itself that let their holders act
    as its DR service."""
    return roles_granting(environment, PermissionEnum.EXECUTE_DR_OPERATION)


def is_dr_service(request, environment) -> bool:
    """Whether the caller is a DR service of the infosystem: their own role
    on it grants EXECUTE_DR_OPERATION, and their token, if any, allows it
    there. Staff and organization owners hold no such role, so reading the
    queue never claims an operation for them."""
    return dr_service_roles(environment).filter(
        user=request.user
    ).exists() and has_permission(
        request, PermissionEnum.EXECUTE_DR_OPERATION, environment
    )


def is_gate_approver(request, environment) -> bool:
    """Whether the caller may approve the infosystem's recoveries at a gate
    and confirm their secrets: their own role on the infosystem grants
    APPROVE_DR_GATE, and their token, if any, allows it there. Staff and
    organization owners approve only while they hold that role themselves,
    granted by someone else: nobody names themselves an approver."""
    return roles_granting(environment, PermissionEnum.APPROVE_DR_GATE).filter(
        user=request.user
    ).exists() and has_permission(request, PermissionEnum.APPROVE_DR_GATE, environment)


def holds_role(user, environment, role_name: str) -> bool:
    """Whether ``user``, an active account, holds the role named
    ``role_name`` on the infosystem, on its project or on its organization."""
    if not user.is_active:
        return False
    scopes = Q(content_type=environment_content_type(), object_id=environment.pk) | Q(
        content_type=ContentType.objects.get_for_model(structure_models.Customer),
        object_id=environment.customer_id,
    )
    if environment.project_id:
        scopes |= Q(
            content_type=ContentType.objects.get_for_model(structure_models.Project),
            object_id=environment.project_id,
        )
    return (
        UserRole.objects.filter(
            scopes,
            user=user,
            is_active=True,
            role__is_active=True,
            role__name=role_name,
        )
        .filter(Q(expiration_time=None) | Q(expiration_time__gte=timezone.now()))
        .exists()
    )


def may_reach_project(request, customer, project) -> bool:
    """Whether the caller may point an infosystem at ``project``'s resources:
    they change the infosystem through the organization (or are staff), or
    they may change resources of that project. A role on the infosystem
    alone does not reach into a project; no project means the whole
    organization, which only the organization reaches."""
    if has_permission(request, PermissionEnum.UPDATE_INFOSYSTEM, customer):
        return True
    return project is not None and has_permission(
        request, PermissionEnum.UPDATE_RESOURCE, project
    )
