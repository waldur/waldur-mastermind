from django.core.cache import cache
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.utils import (
    RoleChange,
    RoleEventDetails,
    get_create_permission,
    get_delete_permission,
    get_update_permission,
    has_permission,
)
from waldur_core.structure import events as structure_events
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_openstack import models as openstack_models

from . import bindings, dependencies, enums, gating, models, tasks


def _has_work(resource_id, customer_id) -> bool:
    """Whether a change of this resource can change any binding: it holds one,
    or a component of its organisation selects resources."""
    return (
        models.Binding.objects.filter(
            resource_id=resource_id, unbound_at__isnull=True
        ).exists()
        or models.Component.objects.filter(
            kind=enums.ComponentKinds.BOUND,
            selector__type=enums.SelectorTypes.RESOURCE,
            environment__customer_id=customer_id,
        ).exists()
    )


#: The resource events after which a resource may be bound to another
#: component, or no longer to its own: what a selector reads (state, plan,
#: project, name) changed. A resource that errs before it is ever in service,
#: and one imported or changed without these events, waits for the periodic
#: re-evaluation (``tasks.reevaluate_bindings``).
BINDING_EVENTS = (
    resource_events.ResourceActivated
    | resource_events.ResourceTerminated
    | resource_events.ResourcePlanChanged
    | resource_events.ResourceMoved
    | resource_events.ResourceRenamed
)


def update_bindings_on_resource_change(event):
    """Subscribed on commit to ``BINDING_EVENTS``: bind a resource its
    components select, and end the bindings it no longer fits. Resources
    change constantly, so nothing is done unless the feature is on and the
    change can matter."""
    if get_skip_side_effects() or not gating.is_on_for_anyone(enums.FEATURE):
        return
    resource = (
        resources_models.Resource.objects.filter(pk=event.resource.pk)
        .select_related("project", "offering", "plan")
        .first()
    )
    if resource is None or not _has_work(resource.pk, resource.project.customer_id):
        return
    bindings.sync_resource(resource)


def retire_environments_of_moved_project(event: structure_events.ProjectMoved):
    """An infosystem limited to a project that moves to another organisation
    no longer has resources of its own organisation behind it. It is retired
    and its bindings end; it keeps its project so that it does not widen to
    the whole organisation, and the views keep it out of sight of the new
    organisation's members. The project's resources also leave the old
    organisation's other infosystems, and may be taken by the new one's."""
    project, old_customer = event.project, event.old_customer
    environments = models.InfosystemEnvironment.objects.filter(
        project=project, customer=old_customer
    )
    environments.update(state=enums.InfosystemStates.RETIRED)
    for environment in environments:
        bindings.sync_environment(environment)
    if gating.is_on_for_anyone(enums.FEATURE):
        bindings.sync_project_resources(project)


def revoke_roles_on_environment_deletion(sender, instance, **kwargs):
    """Revoke the roles of the infosystem's team before it is deleted: a
    role refers to its scope through a generic key, which no database
    cascade follows."""
    for permission in permission_models.UserRole.objects.filter(
        scope=instance, is_active=True
    ):
        permission.revoke(reason="Infosystem deletion")


def describe_environment_role_event(user_role):
    """Name the role by its description in the generic role event: "DR
    service on infosystem X" rather than INFOSYSTEM.DR_SERVICE."""
    return RoleEventDetails(
        context={"environment_uuid": user_role.scope.uuid.hex},
        role_label=user_role.role.description or user_role.role.name,
    )


# Roles the infosystem's own team may hand out. The rest let their holders
# act on the infosystem's data plane or clear its recoveries, so only the
# organization (or staff) names them.
TEAM_MANAGED_ROLES = {RoleEnum.INFOSYSTEM_MANAGER, RoleEnum.INFOSYSTEM_VIEWER}
# Named by value: the role is declared by the recovery gates.
DR_APPROVER = "INFOSYSTEM.DR_APPROVER"


def _is_self(acting_user, user, email) -> bool:
    if user is not None:
        return user == acting_user
    return bool(email and acting_user.email) and (
        email.strip().lower() == acting_user.email.strip().lower()
    )


def guard_environment_role_escalation(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """On an infosystem, its own managers hand out only manager and viewer
    roles; the DR service and DR approver roles are named by those who
    manage the team through the organization, or by staff. Nobody makes
    themselves a DR approver: an approval is a second pair of eyes."""
    if acting_user is None:
        return
    if getattr(scope, "_meta", None) is None or scope._meta.model_name != (
        models.InfosystemEnvironment._meta.model_name
    ):
        return
    if (
        change != RoleChange.REVOKE
        and role.name == DR_APPROVER
        and _is_self(acting_user, user, email)
    ):
        raise ValidationError(_("You cannot make yourself a DR approver."))
    if acting_user.is_staff or role.name in TEAM_MANAGED_ROLES:
        return
    permission = {
        RoleChange.GRANT: get_create_permission,
        RoleChange.UPDATE: get_update_permission,
        RoleChange.REVOKE: get_delete_permission,
    }[change](models.InfosystemEnvironment)
    if permission and has_permission(acting_user, permission, scope.customer):
        return
    raise ValidationError(
        _("Only the organization's owners or staff manage this role.")
    )


# Seconds between a security-group change and the re-detection it queues: a
# tenant pull that touches many rules runs one detection per environment.
REDETECT_DELAY = 60


def schedule_redetection(tenant_ids):
    """Queue a re-detection of the dependencies of every environment bound to
    instances in these tenants, at most one per environment per delay."""
    tenant_ids = {tenant_id for tenant_id in tenant_ids if tenant_id}
    if (
        not tenant_ids
        or get_skip_side_effects()
        or not gating.is_on_for_anyone(enums.FEATURE)
    ):
        return

    def queue():
        for environment in dependencies.environments_in_tenants(tenant_ids).only(
            "uuid"
        ):
            if cache.add(
                f"infosystem:redetect:{environment.uuid.hex}", True, REDETECT_DELAY
            ):
                tasks.redetect_dependencies.apply_async(
                    args=(environment.uuid.hex,), countdown=REDETECT_DELAY
                )

    transaction.on_commit(queue)


def redetect_on_rule_change(sender, instance, **kwargs):
    tenant_id = (
        openstack_models.SecurityGroup.objects.filter(pk=instance.security_group_id)
        .values_list("tenant_id", flat=True)
        .first()
    )
    schedule_redetection([tenant_id])


def redetect_on_group_deletion(sender, instance, **kwargs):
    schedule_redetection([instance.tenant_id])


def redetect_on_held_groups_change(sender, instance, action, reverse, pk_set, **kwargs):
    """The groups an instance or a port holds changed. From the group's side
    (``reverse``) the instance or port is in ``pk_set``; from the other side
    it is ``instance``. Either way the tenant is the group's."""
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if reverse:
        schedule_redetection([instance.tenant_id])
    else:
        schedule_redetection([getattr(instance, "tenant_id", None)])
