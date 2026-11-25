from django.db import transaction

from waldur_core.core import features
from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.utils import RoleEventDetails
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import models as marketplace_models

from . import bindings, enums, models


def _has_work(resource_id, customer_id) -> bool:
    """Whether a save of this resource can change any binding: it holds one,
    or a component of its organisation selects resources."""
    return (
        models.Binding.objects.filter(
            resource_id=resource_id, unbound_at__isnull=True
        ).exists()
        or models.Component.objects.filter(
            kind=enums.ComponentKinds.BOUND,
            selector__type=enums.SelectorTypes.RESOURCE,
            infosystem__customer_id=customer_id,
        ).exists()
    )


def update_bindings_on_resource_save(sender, instance, created=False, **kwargs):
    """Bind a resource its components select, and end the bindings it no
    longer fits, once the save that changed it has committed. Resources are
    saved constantly, so nothing is scheduled unless the feature is on and
    the save can matter."""
    if get_skip_side_effects() or not features.is_enabled(enums.FEATURE):
        return
    customer_id = (
        structure_models.Project.all_objects.filter(pk=instance.project_id)
        .values_list("customer_id", flat=True)
        .first()
    )
    if customer_id is None or not _has_work(instance.pk, customer_id):
        return
    resource_id = instance.pk

    def update():
        resource = (
            marketplace_models.Resource.objects.filter(pk=resource_id)
            .select_related("project", "offering", "plan")
            .first()
        )
        if resource is not None:
            bindings.sync_resource(resource)

    transaction.on_commit(update)


def retire_infosystems_of_moved_project(
    sender, project, old_customer, new_customer, **kwargs
):
    """An infosystem limited to a project that moves to another organisation
    no longer has resources of its own organisation behind it. It is retired
    and its bindings end; it keeps its project so that it does not widen to
    the whole organisation, and the views keep it out of sight of the new
    organisation's members. The project's resources also leave the old
    organisation's other infosystems, and may be taken by the new one's."""
    infosystems = models.Infosystem.objects.filter(
        project=project, customer=old_customer
    )
    infosystems.update(state=enums.InfosystemStates.RETIRED)
    for infosystem in infosystems:
        bindings.sync_infosystem(infosystem)
    if features.is_enabled(enums.FEATURE):
        bindings.sync_project_resources(project)


def end_bindings_on_resource_delete(sender, instance, **kwargs):
    bindings.end_bindings_of_deleted_resource(instance)


def revoke_roles_on_infosystem_deletion(sender, instance, **kwargs):
    """Revoke the roles of the infosystem's team before it is deleted: a
    role refers to its scope through a generic key, which no database
    cascade follows."""
    for permission in permission_models.UserRole.objects.filter(
        scope=instance, is_active=True
    ):
        permission.revoke(reason="Infosystem deletion")


def describe_infosystem_role_event(user_role):
    """Name the role by its description in the generic role event: "DR
    service on infosystem X" rather than INFOSYSTEM.DR_SERVICE."""
    return RoleEventDetails(
        context={"infosystem_uuid": user_role.scope.uuid.hex},
        role_label=user_role.role.description or user_role.role.name,
    )
