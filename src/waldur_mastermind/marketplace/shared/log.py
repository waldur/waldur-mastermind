"""Helpers shared by the marketplace audit logs."""

from waldur_core.core.models import User


def resource_scopes(resource):
    """The scopes a resource's event is filed under: the resource, its project,
    its organization and its offering."""
    project = resource.project
    return [resource, project, project.customer, resource.offering]


def acting_user(user) -> str:
    """The user an audit message names. Under impersonation it names the
    impersonator too: ImpersonatedUser's own str appends "impersonator: …",
    which reads badly in an event log that a project's members see."""
    impersonator = getattr(user, "impersonator", None)
    if impersonator:
        return f"{User.__str__(user)}, impersonated by {impersonator}"
    return str(user)
