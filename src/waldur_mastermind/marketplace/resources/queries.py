"""Read queries over marketplace resources: who a service provider's consumers
are (the organizations, projects and users using its shared offerings through
live resources), and batched resource lookups by scope for other apps.
"""

from collections.abc import Iterable

from django.contrib.contenttypes.models import ContentType

from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models


def get_service_provider_resources(service_provider):
    return resources_models.Resource.objects.filter(
        offering__customer=service_provider.customer, offering__shared=True
    ).exclude(state=ResourceStates.TERMINATED)


def get_service_provider_customer_ids(service_provider):
    return (
        get_service_provider_resources(service_provider)
        .values_list("project__customer_id", flat=True)
        .distinct()
    )


def get_service_provider_project_ids(service_provider, offering_ids=None):
    resources = get_service_provider_resources(service_provider)
    if offering_ids is not None:
        resources = resources.filter(offering_id__in=offering_ids)
    return resources.values_list("project_id", flat=True).distinct()


def get_service_provider_user_ids(
    user, service_provider, customer=None, offering_ids=None
):
    """Users with a role in a project that uses the provider's offerings, or
    only ``offering_ids`` among them when given."""
    project_ids = get_service_provider_project_ids(service_provider, offering_ids)
    if customer:
        customer_projects = structure_models.Project.available_objects.filter(
            customer=customer
        ).values_list("id", flat=True)
        project_ids = set(project_ids) & set(customer_projects)
    content_type = ContentType.objects.get_for_model(structure_models.Project)
    qs = UserRole.objects.filter(
        content_type=content_type, object_id__in=project_ids, is_active=True
    )
    if user.is_authenticated and not user.is_staff and not user.is_support:
        qs = qs.filter(user__is_active=True)
    return qs.order_by().values_list("user_id", flat=True).distinct()


def load_marketplace_uuids_for_model(
    model_class, object_ids: Iterable[int | None]
) -> dict[int, str]:
    """Return ``{object_id: resource.uuid.hex}`` for ``model_class`` in one query.

    Objects with more than one matching marketplace resource are omitted so they
    resolve to ``None`` (matching ``Resource.objects.get(scope=...)``).
    """
    ids = {obj_id for obj_id in object_ids if obj_id is not None}
    if not ids:
        return {}
    content_type = ContentType.objects.get_for_model(model_class)
    result: dict[int, str] = {}
    ambiguous: set[int] = set()
    for object_id, resource_uuid in resources_models.Resource.objects.filter(
        content_type=content_type, object_id__in=ids
    ).values_list("object_id", "uuid"):
        if object_id in ambiguous:
            continue
        if object_id in result:
            del result[object_id]
            ambiguous.add(object_id)
        else:
            result[object_id] = resource_uuid.hex
    return result
