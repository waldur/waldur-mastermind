"""Permission checks the marketplace's domains share.

A check that guards one domain lives in that domain's ``permissions`` module
(``catalog``, ``orders``, ``resources``, ``maintenance``, ``site_agent``). This
module is part of the marketplace kernel: it imports no domain.
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    has_permission,
)
from waldur_core.structure import models as structure_models


def has_project_permission(request, permission, project):
    return has_permission(request, permission, project) or has_permission(
        request, permission, project.customer
    )


def user_holds_role_in_project_scope(user, project, role_names) -> bool:
    """True if the user holds one of role_names on the given project or its
    customer. An empty role_names means "no restriction" and returns True."""
    if not role_names:
        return True
    if user.is_anonymous:
        return False
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
    return (
        UserRole.objects.filter(is_active=True, user=user, role__name__in=role_names)
        .filter(
            Q(content_type=project_ct, object_id=project.id)
            | Q(content_type=customer_ct, object_id=project.customer_id)
        )
        .exists()
    )


# Provider side of an order: a role on the offering, on the provider
# organization, or on its ServiceProvider (a service provider manager). The
# consumer side (project, project.customer) is deliberately absent, so a
# provider-scoped grant never reaches orders the organization places itself.
ORDER_PROVIDER_SOURCES = [
    "offering",
    "offering.customer",
    "offering.customer.serviceprovider",
]
