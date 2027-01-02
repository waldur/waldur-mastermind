from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import JSONField, Value
from django.db.models.functions import Cast, NullIf

from waldur_core.core import identity_events
from waldur_core.core import models as core_models
from waldur_core.core import tasks as core_tasks
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import SshPublicKey
from waldur_core.core.resolvers import register_resolver
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions import utils as permissions_utils
from waldur_core.quotas.models import QuotaLimit
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_openstack import models, utils

# A tenant's own objects, with the path from each to its tenant. Instances and
# volumes are marketplace resources of their own and are moved on their own;
# their snapshots and backups belong with them, not with the tenant.
TENANT_OBJECTS = (
    (models.Network, "tenant"),
    (models.SubNet, "tenant"),
    (models.Port, "tenant"),
    (models.Router, "tenant"),
    (models.FloatingIP, "tenant"),
    (models.SecurityGroup, "tenant"),
    (models.ServerGroup, "tenant"),
    (models.LoadBalancer, "tenant"),
    (models.DnsZone, "tenant"),
    (models.DnsRecordSet, "tenant"),
    (models.Pool, "load_balancer__tenant"),
    (models.Listener, "load_balancer__tenant"),
    (models.PoolMember, "pool__load_balancer__tenant"),
    (models.HealthMonitor, "pool__load_balancer__tenant"),
)


def tenant_project_changed(tenant: models.Tenant, created, update_fields) -> bool:
    """Whether this save of the tenant moved it to another project."""
    if created:
        return False
    # The tracker follows `project_id` and is only reset for the fields a save
    # names, so after a save of `project` alone it still reports the change.
    if update_fields is not None and "project" not in update_fields:
        return False
    return tenant.tracker.has_changed("project_id")


def move_tenant_objects_with_it(
    sender, instance: models.Tenant, created=False, update_fields=None, **kwargs
):
    """A tenant's networks, ports, routers and the rest go where it goes.

    Moving the tenant's marketplace resource changes only the tenant. These
    objects are not resources of their own, and their project is what
    permission checks and listings read: left behind, they would stay writable
    by the old project and out of reach of the new one.
    """
    if not tenant_project_changed(instance, created, update_fields):
        return
    for model, tenant_path in TENANT_OBJECTS:
        model.objects.filter(**{tenant_path: instance}).exclude(
            project_id=instance.project_id
        ).update(project_id=instance.project_id)


def remove_ssh_key_from_tenants(sender, instance, **kwargs):
    """Delete user ssh keys from tenants that he does not have access now."""
    tenants = models.Tenant.objects.filter(is_managed=True)
    if isinstance(instance.scope, structure_models.Customer):
        tenants = tenants.filter(project__customer=instance.scope)
    elif isinstance(instance.scope, structure_models.Project):
        tenants = tenants.filter(project=instance.scope)
    else:
        return
    ssh_keys = core_models.SshPublicKey.objects.filter(user=instance.user)
    for tenant in tenants:
        if structure_permissions._has_admin_access(instance.user, tenant.project):
            continue  # no need to delete ssh keys if user still have permissions for tenant.
        serialized_tenant = core_utils.serialize_instance(tenant)
        key: core_models.SshPublicKey
        for key in ssh_keys:
            core_tasks.BackendMethodTask().delay(
                serialized_tenant,
                "remove_ssh_key_from_tenant",
                key.name,
                key.fingerprint_md5,
            )


def _get_federated_tenants(projects):
    """Managed tenants of the projects whose offering has federated access on."""
    tenants = (
        models.Tenant.objects.filter(project__in=projects, is_managed=True)
        .exclude(backend_id="")
        .select_related("service_settings")
    )
    return [
        tenant
        for tenant in tenants
        if tenant.service_settings.get_option("federated_user_domain")
    ]


def _sync_federated_user_access(user, tenants):
    """Sync the user's access to the tenants once the transaction commits, so
    the task sees the role change that triggered it."""
    user_uuid = user.uuid.hex
    serialized_tenants = [core_utils.serialize_instance(tenant) for tenant in tenants]
    if not serialized_tenants:
        return

    def _sync():
        for serialized_tenant in serialized_tenants:
            core_tasks.BackendMethodTask().delay(
                serialized_tenant, "sync_federated_user_access", user_uuid
            )

    transaction.on_commit(_sync)


def sync_federated_tenant_access_on_role_change(sender, instance, **kwargs):
    """Mirror a project role change to the project's OpenStack tenants, so the
    user can use them with their federated identity (e.g. in Horizon)."""
    if not isinstance(instance.scope, structure_models.Project):
        return
    _sync_federated_user_access(instance.user, _get_federated_tenants([instance.scope]))


def reconcile_federated_tenant_access_on_settings_change(
    sender, instance, created=False, **kwargs
):
    """Changed federated access options change which roles Waldur manages, so
    the tenants are reconciled at once: switching the feature on grants roles
    without waiting for the periodic run, and switching it off, renaming a
    role or changing the domain revokes what the previous options granted."""
    if created or not instance.tracker.has_changed("options"):
        return
    previous = {
        name: value
        for name, value in (instance.tracker.previous("options") or {}).items()
        if name in utils.FEDERATED_OPTION_NAMES
    }
    current = {
        name: value
        for name, value in (instance.options or {}).items()
        if name in utils.FEDERATED_OPTION_NAMES
    }
    if previous == current:
        return
    if not previous.get("federated_user_domain") and not current.get(
        "federated_user_domain"
    ):
        return
    serialized_tenants = [
        core_utils.serialize_instance(tenant)
        for tenant in models.Tenant.objects.filter(
            service_settings=instance, is_managed=True
        ).exclude(backend_id="")
    ]

    def _reconcile():
        for serialized_tenant in serialized_tenants:
            core_tasks.BackendMethodTask().delay(
                serialized_tenant, "reconcile_federated_tenant_access", previous
            )

    transaction.on_commit(_reconcile)


def sync_federated_tenant_access_on_user_activation(
    sender, instance, created=False, **kwargs
):
    """A deactivated user loses access to their tenants straight away, rather
    than on the next periodic run, and a reactivated one gets it back."""
    if created:
        return
    # previous() rather than has_changed(), as in matrix_chat: it is None for a
    # user created inside another receiver's post_save.
    previous = instance.tracker.previous("is_active")
    if previous is None or previous == instance.is_active:
        return
    project_ids = permissions_utils.get_scope_ids(
        instance, ContentType.objects.get_for_model(structure_models.Project)
    )
    _sync_federated_user_access(instance, _get_federated_tenants(project_ids))


def sync_federated_tenant_access_on_identity_sync(
    event: identity_events.UserIdentitySynced,
):
    """A login can change the user field that maps the user to Keystone (e.g.
    preferred_username, saved to the user's details from the identity
    provider), so their tenants are synced then rather than on the next
    periodic run. The default username field never changes and is skipped."""
    user = event.user
    project_ids = permissions_utils.get_scope_ids(
        user, ContentType.objects.get_for_model(structure_models.Project)
    )
    tenants = [
        tenant
        for tenant in _get_federated_tenants(project_ids)
        if tenant.service_settings.get_option("federated_user_field") != "username"
    ]
    _sync_federated_user_access(user, tenants)


def sync_federated_tenant_access_on_project_change(
    sender, instance: models.Tenant, created=False, update_fields=None, **kwargs
):
    """A tenant moved to another project changes who should have access to it:
    members of the old project lose it, members of the new one get it."""
    if created or not update_fields or "project" not in update_fields:
        return
    if not instance.backend_id or not instance.is_managed:
        return
    if not instance.service_settings.get_option("federated_user_domain"):
        return
    serialized_tenant = core_utils.serialize_instance(instance)
    transaction.on_commit(
        lambda: core_tasks.BackendMethodTask().delay(
            serialized_tenant, "sync_federated_tenant_access"
        )
    )


def remove_ssh_key_from_all_tenants_on_it_deletion(
    sender, instance: SshPublicKey, **kwargs
):
    """Delete key from all tenants that are accessible for user on key deletion."""
    ssh_key: core_models.SshPublicKey = instance
    user = ssh_key.user
    tenants = structure_filters.filter_queryset_for_user(
        models.Tenant.objects.filter(is_managed=True), user
    )
    for tenant in tenants:
        if not structure_permissions._has_admin_access(user, tenant.project):
            continue
        serialized_tenant = core_utils.serialize_instance(tenant)
        core_tasks.BackendMethodTask().delay(
            serialized_tenant,
            "remove_ssh_key_from_tenant",
            ssh_key.name,
            ssh_key.fingerprint_md5,
        )


def log_tenant_quota_update(sender, instance: QuotaLimit, created=False, **kwargs):
    """Log tenant quota updates."""
    quota = instance
    if created or not isinstance(quota.scope, models.Tenant):
        return

    if not quota.tracker.has_changed("value"):
        return

    tenant = quota.scope
    new_value_representation = quota.scope.format_quota(quota.name, quota.value)
    old_value_representation = quota.scope.format_quota(
        quota.name, quota.tracker.previous("value")
    )
    event_logger.emit(
        "{quota_name} quota limit has been changed from "
        f"{event_logger.literal(old_value_representation)} to "
        f"{event_logger.literal(new_value_representation)} for tenant {{tenant_name}}.",
        event_type=EventType.OPENSTACK_TENANT_QUOTA_LIMIT_UPDATED,
        event_context={
            "quota_name": quota.name,
            "tenant": tenant,
            "limit": quota.value,
            "old_limit": quota.tracker.previous("value"),
        },
        scopes=[tenant, tenant.project, tenant.project.customer],
    )


def log_security_group_cleaned(sender, instance: models.SecurityGroup, **kwargs):
    """Log security group cleanup."""
    event_logger.emit(
        "Security group %s has been cleaned from cache."
        % event_logger.literal(instance.name),
        event_type=EventType.OPENSTACK_SECURITY_GROUP_CLEANED,
        event_context={
            "security_group": instance,
        },
        scopes=[instance, instance.tenant],
    )


def log_security_group_rule_cleaned(
    sender, instance: models.SecurityGroupRule, **kwargs
):
    """Per-rule cleanup events are intentionally not emitted.

    The aggregate openstack_security_group_rules_changed event (fired at the
    API or pull layer) covers the underlying change.
    """
    pass


def log_network_cleaned(sender, instance: models.Network, **kwargs):
    """Log network cleanup."""
    event_logger.emit(
        "Network %s has been cleaned from cache." % event_logger.literal(instance.name),
        event_type=EventType.OPENSTACK_NETWORK_CLEANED,
        event_context={
            "network": instance,
        },
        scopes=[instance, instance.tenant],
    )


def log_subnet_cleaned(sender, instance: models.SubNet, **kwargs):
    """Log subnet cleanup."""
    event_logger.emit(
        "SubNet %s has been cleaned." % event_logger.literal(instance.name),
        event_type=EventType.OPENSTACK_SUBNET_CLEANED,
        event_context={
            "subnet": instance,
        },
        scopes=[instance, instance.network],
    )


def log_server_group_cleaned(sender, instance: models.ServerGroup, **kwargs):
    """Log server group cleanup."""
    event_logger.emit(
        "Server group %s has been cleaned from cache."
        % event_logger.literal(instance.name),
        event_type=EventType.OPENSTACK_SERVER_GROUP_CLEANED,
        event_context={
            "server_group": instance,
        },
        scopes=[instance, instance.tenant],
    )


def get_resource_scopes(resource):
    project = resource.project
    return {resource, project, project.customer}


def _log_scheduled_action(resource, action, action_details):
    class_name = event_logger.literal(resource.__class__.__name__.lower())
    message = event_logger.literal(_get_action_message(action, action_details))
    name = event_logger.literal(resource.name)
    event_logger.emit(
        f'Operation "{message}" has been scheduled for {class_name} "{name}"',
        event_type=_get_action_event_type(action, "scheduled"),
        event_context={"resource": resource, "action_details": action_details},
        scopes=get_resource_scopes(resource),
    )


def _log_succeeded_action(resource, action, action_details):
    if not action:
        return
    class_name = event_logger.literal(resource.__class__.__name__.lower())
    message = event_logger.literal(_get_action_message(action, action_details))
    name = event_logger.literal(resource.name)
    event_logger.emit(
        f'Successfully executed "{message}" operation for {class_name} "{name}"',
        event_type=_get_action_event_type(action, "succeeded"),
        event_context={"resource": resource, "action_details": action_details},
        scopes=get_resource_scopes(resource),
    )


def _log_failed_action(resource, action, action_details):
    class_name = event_logger.literal(resource.__class__.__name__.lower())
    message = event_logger.literal(_get_action_message(action, action_details))
    name = event_logger.literal(resource.name)
    event_logger.emit(
        f'Failed to execute "{message}" operation for {class_name} "{name}"',
        event_type=_get_action_event_type(action, "failed"),
        event_context={"resource": resource, "action_details": action_details},
        scopes=get_resource_scopes(resource),
    )


def _get_action_message(action, action_details):
    return action_details.pop("message", action)


def _get_action_event_type(action, event_state):
    return EventType(
        "resource_{}_{}".format(action.replace(" ", "_").lower(), event_state)
    )


def log_action(sender, instance: models.Instance, created=False, **kwargs):
    """Log any resource action.

    Example of logged volume extend action:
    {
        'event_type': 'volume_extend_succeeded',
        'message': 'Successfully executed "Extend volume from 1024 MB to 2048 MB" operation for volume "pavel-test"',
        'action_details': {'old_size': 1024, 'new_size': 2048}
    }
    """
    resource = instance
    if created or not resource.tracker.has_changed("action"):
        return
    if resource.state == CoreStates.UPDATE_SCHEDULED:
        _log_scheduled_action(resource, resource.action, resource.action_details)
    if resource.state == CoreStates.OK:
        _log_succeeded_action(
            resource,
            resource.tracker.previous("action"),
            resource.tracker.previous("action_details"),
        )
    elif resource.state == CoreStates.ERRED:
        _log_failed_action(
            resource,
            resource.tracker.previous("action"),
            resource.tracker.previous("action_details"),
        )


def delete_state_service_properties(sender, instance: models.Tenant, **kwargs):
    """Delete state service properties."""
    models.Image.objects.filter(tenants=None).delete()
    models.Flavor.objects.filter(tenants=None).delete()
    models.VolumeType.objects.filter(tenants=None).delete()


@register_resolver("resource_external_ip")
def find_instance_by_external_ip(ip_address: str) -> list[tuple[int, int]]:
    """
    Resolves OpenStack instances by their Floating (external) IP address.
    """
    instance_ids = set(
        models.FloatingIP.objects.filter(address=ip_address)
        .values_list("port__instance_id", flat=True)
        .distinct()
    )

    if not instance_ids:
        return []

    content_type = ContentType.objects.get_for_model(models.Instance)
    return [
        (content_type.id, instance_id) for instance_id in instance_ids if instance_id
    ]


@register_resolver("resource_internal_ip")
def find_instance_by_internal_ip(ip_address: str) -> list[tuple[int, int]]:
    """
    Resolves OpenStack instances by their Port (internal) fixed IP address.

    fixed_ips is JSON stored as text: matched as text, 10.0.0.1 would also
    find 10.0.0.10. Cast to jsonb, it is matched as one of the port's IPs.
    """
    instance_ids = set(
        models.Port.objects.alias(
            fixed_ips_json=Cast(NullIf("fixed_ips", Value("")), JSONField())
        )
        .filter(
            fixed_ips_json__contains=[{"ip_address": ip_address}],
            instance_id__isnull=False,
        )
        .values_list("instance_id", flat=True)
        .distinct()
    )

    if not instance_ids:
        return []

    content_type = ContentType.objects.get_for_model(models.Instance)
    return [
        (content_type.id, instance_id) for instance_id in instance_ids if instance_id
    ]


def drop_networks_of_unmanaged_owner_when_unshared(
    sender, instance: models.NetworkRBACPolicy, **kwargs
):
    """Sweep an unmanaged owner's networks once a share of theirs is gone.

    The pull sweeps them as well, but only a consumer's pull: when the last
    consumer itself is deleted its shares go with it, no pull of it runs
    again, and the owner's networks would stay forever. Run after commit, so
    that within a tenant's deletion its ports are already gone.
    """
    settings_id = (
        models.Network.objects.filter(pk=instance.network_id, tenant__is_managed=False)
        .values_list("service_settings_id", flat=True)
        .first()
    )
    if settings_id:
        transaction.on_commit(
            lambda: utils.drop_unshared_networks_of_unmanaged_owners(settings_id)
        )
