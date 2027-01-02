import datetime
import logging
from typing import TYPE_CHECKING, cast

from celery import shared_task
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone

from waldur_core.core import events as domain_events
from waldur_core.core import tasks as core_tasks
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.structure import models as structure_models
from waldur_core.structure import tasks as structure_tasks
from waldur_core.structure.registry import get_resource_type
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace_openstack.utils import (
    create_offerings_for_volume_and_instance,
)
from waldur_openstack.backend import OpenStackBackend
from waldur_openstack.exceptions import (
    OpenStackBackendError,
    OpenStackRateLimited,
    OpenStackTenantNotFound,
)

from . import events, models

if TYPE_CHECKING:
    from waldur_core.core import executors as core_executors


logger = logging.getLogger(__name__)

TERMINATION_STEP_STOP = "stop"
TERMINATION_STEP_DELETE_BACKUP = "delete_backup"
TERMINATION_STEP_DELETE_SNAPSHOT = "delete_snapshot"
TERMINATION_STEP_DETACH_VOLUMES = "detach_volumes"
TERMINATION_STEP_DELETE_INSTANCE = "delete_instance"


def get_instance_termination_log_context(instance):
    context = {
        "instance_uuid": instance.uuid.hex,
        "resource_uuid": None,
        "order_uuid": None,
    }
    try:
        resource = resources_models.Resource.objects.get(scope=instance)
        context["resource_uuid"] = resource.uuid.hex
        order = (
            orders_models.Order.objects.filter(
                resource=resource,
                type=OrderTypes.TERMINATE,
                state=OrderStates.EXECUTING,
            )
            .order_by("-created")
            .first()
        )
        if order:
            context["order_uuid"] = order.uuid.hex
    except resources_models.Resource.DoesNotExist:
        pass
    return context


def log_instance_termination_event(instance, event, step, context=None):
    context = context or get_instance_termination_log_context(instance)
    logger.log(
        logging.ERROR if event == "failed" else logging.INFO,
        "instance_termination event=%s step=%s instance_uuid=%s resource_uuid=%s "
        "order_uuid=%s",
        event,
        step,
        context["instance_uuid"],
        context["resource_uuid"],
        context["order_uuid"],
    )


class InstanceTerminationStepMarkerTask(core_tasks.Task):
    @classmethod
    def get_description(cls, instance, step, **kwargs):
        return f'Mark instance termination step "{step}" for instance "{instance}".'

    def execute(self, instance, step, **kwargs):
        action_details = dict(instance.action_details or {})
        action_details["termination_step"] = step
        instance.action_details = action_details
        instance.save(update_fields=["action_details"])
        log_instance_termination_event(instance, "started", step)


class InstanceDeleteSuccessTask(core_tasks.DeletionTask):
    def execute(self, instance):
        step = (instance.action_details or {}).get(
            "termination_step", TERMINATION_STEP_DELETE_INSTANCE
        )
        log_instance_termination_event(instance, "completed", step)
        super().execute(instance)


class InstanceDeleteFailureTask(core_tasks.ErrorStateTransitionTask):
    def execute(self, instance):
        step = (instance.action_details or {}).get("termination_step", "unknown")
        log_context = get_instance_termination_log_context(instance)
        super().execute(instance)
        if instance.error_message and not instance.error_message.startswith(
            "Termination failed at step"
        ):
            instance.error_message = (
                f"Termination failed at step '{step}': {instance.error_message}"
            )
            instance.save(update_fields=["error_message"])
        log_instance_termination_event(instance, "failed", step, context=log_context)


class TenantCreateErrorTask(core_tasks.ErrorStateTransitionTask):
    def execute(self, tenant):
        super().execute(tenant)
        # Delete network and subnet if they were not created on backend,
        # mark as erred if they were created
        network = tenant.networks.first()
        if network is None:
            return
        subnet = network.subnets.first()
        if subnet.state == CoreStates.CREATION_SCHEDULED:
            subnet.delete()
        else:
            super().execute(subnet)
        if network.state == CoreStates.CREATION_SCHEDULED:
            network.delete()
        else:
            super().execute(network)


class TenantCreateSuccessTask(core_tasks.StateTransitionTask):
    def execute(self, tenant):
        # Avoid triggering executors.TenantPullExecutor, which starts an asynchronous
        # sync task that sets the tenant to UPDATING state, causing race conditions
        # for clients (like Terraform) expecting the tenant to be immediately OK and ready.
        # Instead, trigger only the required post-creation side-effects directly.
        domain_events.publish(events.TenantPulled(tenant=tenant))
        create_offerings_for_volume_and_instance(tenant)
        result = super().execute(tenant)
        # Outside the creation chain, so a Keystone error here cannot leave the
        # tenant ERRED; the hourly reconcile retries it.
        if tenant.service_settings.get_option("federated_user_domain"):
            core_tasks.BackendMethodTask().delay(
                core_utils.serialize_instance(tenant), "sync_federated_tenant_access"
            )
        return result


def exclude_terminated_tenants(queryset):
    """Drop tenants whose marketplace resource is terminated.

    A failed forced termination leaves the resource TERMINATED while the
    tenant stays in the database; its backend is usually gone for good.
    """
    terminated = resources_models.Resource.objects.filter(
        content_type=ContentType.objects.get_for_model(models.Tenant),
        state=resources_models.Resource.States.TERMINATED,
        # A NULL in the subquery would make NOT IN drop every tenant.
        object_id__isnull=False,
    ).values("object_id")
    return queryset.exclude(id__in=terminated)


class TenantPullQuotas(core_tasks.BackgroundTask):
    """Pull quota limits and usage information for all OpenStack tenants."""

    name = "openstack.TenantPullQuotas"

    def run(self):
        from . import executors

        tenants = (
            models.Tenant.objects.filter(
                state=CoreStates.OK,
                is_managed=True,
                service_settings__is_active=True,
            )
            .exclude(backend_id__isnull=True)
            .exclude(backend_id="")
        )
        for tenant in exclude_terminated_tenants(tenants):
            executors.TenantPullQuotasExecutor.execute(tenant)


class SendSignalTenantPullSucceeded(core_tasks.Task):
    @classmethod
    def get_description(cls, *args, **kwargs):
        return "Announce that the tenant was pulled."

    def execute(self, tenant):
        domain_events.publish(events.TenantPulled(tenant=tenant))


@shared_task(name="openstack.mark_as_erred_old_tenants_in_deleting_state")
def mark_as_erred_old_tenants_in_deleting_state():
    """Mark OpenStack tenants as erred if they have been in deleting state for more than 1 day."""
    models.Tenant.objects.filter(
        modified__lte=timezone.now() - datetime.timedelta(days=1),
        state=CoreStates.DELETING,
    ).update(
        state=CoreStates.ERRED,
        error_message="Deletion error. Deleting took more than a day.",
    )


@shared_task
def check_existence_of_tenant(serialized_tenant):
    tenant = core_utils.deserialize_instance(serialized_tenant)
    backend = tenant.get_backend()

    if backend.does_tenant_exist_in_backend(tenant) is False:
        raise OpenStackTenantNotFound(f"Tenant {tenant} does not exist in backend.")


@shared_task
def mark_tenant_as_deleted(serialized_tenant):
    tenant = core_utils.deserialize_instance(serialized_tenant)
    tenant.set_erred()
    tenant.save()

    domain_events.publish(events.TenantMissingInBackend(tenant=tenant))


class SetInstanceOKTask(core_tasks.StateTransitionTask):
    """Additionally mark or related floating IPs as free"""

    def pre_execute(self, instance):
        self.kwargs["state_transition"] = "set_ok"
        self.kwargs["action"] = ""
        self.kwargs["action_details"] = {}
        super().pre_execute(instance)

    def execute(self, instance, *args, **kwargs):
        super().execute(instance)
        instance.floating_ips.update(state=CoreStates.OK)


class SetInstanceErredTask(core_tasks.ErrorStateTransitionTask):
    """Mark instance as erred and delete resources that were not created."""

    def execute(self, instance):
        super().execute(instance)

        # delete volumes if they were not created on backend,
        # mark as erred if creation was started, but not ended,
        # leave as is, if they are OK.
        for volume in instance.volumes.all():
            if volume.state == CoreStates.CREATION_SCHEDULED:
                volume.delete()
            elif volume.state == CoreStates.OK:
                pass
            else:
                volume.set_erred()
                volume.save(update_fields=["state"])

        # set instance floating IPs as free, delete not created ones.
        instance.floating_ips.filter(backend_id="").delete()
        instance.floating_ips.update(state=CoreStates.OK)


class SetBackupErredTask(core_tasks.ErrorStateTransitionTask):
    """Mark DR backup and all related resources that are not in state OK as Erred"""

    def execute(self, backup):
        super().execute(backup)
        for snapshot in backup.snapshots.all():
            # If snapshot creation was not started - delete it from waldur DB.
            if snapshot.state == CoreStates.CREATION_SCHEDULED:
                snapshot.decrease_backend_quotas_usage()
                snapshot.delete()
            else:
                snapshot.set_erred()
                snapshot.save(update_fields=["state"])


class PollBackupSnapshotsDeletedTask(core_tasks.PollBackendCheckTask):
    """Poll every snapshot of a backup being deleted until each is settled.

    A refused snapshot does not stop polling of the others, so the snapshots
    that OpenStack did delete still release their quotas and leave the DB.
    """

    @classmethod
    def get_description(cls, backup, *args, **kwargs):
        return f'Check snapshots of backup "{backup}" are deleted'

    def execute(self, backup):
        pending = False
        for snapshot in backup.snapshots.filter(state=CoreStates.DELETING):
            try:
                is_deleted = snapshot.get_backend().is_snapshot_deleted(snapshot)
            except OpenStackRateLimited as e:
                countdown = min(
                    max(e.retry_after, self.default_retry_delay),
                    self.max_rate_limit_delay,
                )
                raise self.retry(exc=e, countdown=countdown)
            except OpenStackBackendError as e:
                snapshot.set_erred()
                snapshot.error_message = str(e)
                snapshot.save(update_fields=["state", "error_message"])
                continue
            if is_deleted:
                snapshot.delete()
            else:
                pending = True
        if pending:
            self.retry()
        errors = [
            snapshot.error_message
            for snapshot in backup.snapshots.filter(state=CoreStates.ERRED)
        ]
        if errors:
            raise OpenStackBackendError(" ".join(errors))
        return backup


class DeleteIncompleteInstanceTask(core_tasks.Task):
    def execute(self, instance):
        with transaction.atomic():
            scopes = (
                [instance] + list(instance.volumes.all()) + list(instance.floating_ips)
            )
            for scope in scopes:
                if not scope.backend_id:
                    scope.decrease_backend_quotas_usage()


class ForceDeleteBackupTask(core_tasks.DeletionTask):
    def execute(self, backup):
        backup.snapshots.all().delete()
        super().execute(backup)


class VolumeExtendErredTask(core_tasks.ErrorStateTransitionTask):
    """Mark volume and its instance as erred on fail"""

    def execute(self, volume, instance_uuid=None, device=None):
        super().execute(volume)
        if volume.instance is not None:
            super().execute(volume.instance)
        elif instance_uuid:
            # The extend chain detached the volume before failing. Mark the
            # instance erred first so that a failed re-attach cannot leave it
            # in UPDATING.
            instance = models.Instance.objects.get(uuid=instance_uuid)
            super().execute(instance)
            self.reattach_volume(volume, instance, device)

    def reattach_volume(self, volume, instance, device):
        try:
            volume.get_backend().attach_volume(volume, instance.uuid.hex, device)
        except OpenStackBackendError:
            logger.exception(
                "Unable to re-attach volume %s to instance %s.", volume, instance
            )
            volume.error_message += (
                f" Volume was detached from instance {instance.name} "
                f"(device {device or 'unknown'}) and could not be re-attached."
            )
            volume.save(update_fields=["error_message"])


class BaseDeleteExpiredResourcesTask(core_tasks.BackgroundTask):
    if TYPE_CHECKING:
        model: type[models.Backup | models.Snapshot]

        def _get_delete_executor(self) -> type[core_executors.BaseExecutor]: ...

    else:
        model = NotImplemented

    @transaction.atomic
    def run(self):
        executor = self._get_delete_executor()
        resources = self.model.objects.filter(
            kept_until__lt=timezone.now(), state=CoreStates.OK
        )
        for resource in resources:
            executor.execute(resource)


class DeleteExpiredBackups(BaseDeleteExpiredResourcesTask):
    """Delete expired OpenStack backup resources that have reached their retention period."""

    name = "openstack.DeleteExpiredBackups"
    model = models.Backup

    def _get_delete_executor(self):
        from . import executors

        return executors.BackupDeleteExecutor


class DeleteExpiredSnapshots(BaseDeleteExpiredResourcesTask):
    """Delete expired OpenStack snapshot resources that have reached their retention period."""

    name = "openstack.DeleteExpiredSnapshots"
    model = models.Snapshot

    def _get_delete_executor(self):
        from . import executors

        return executors.SnapshotDeleteExecutor


class LimitedPerTypeThrottleMixin:
    def get_limit(self, resource):
        plugin_settings = getattr(settings, "WALDUR_OPENSTACK", {})
        limit_per_type = plugin_settings.get("MAX_CONCURRENT_PROVISION", {})
        model_name = get_resource_type(resource)
        default_limit = limit_per_type.get(model_name)
        tenant: models.Tenant = resource.tenant
        if tenant:
            key = f"max_concurrent_provision_{resource._meta.object_name.lower()}"
            settings_limit = cast(dict, tenant.service_settings.options).get(key)
            if settings_limit:
                return settings_limit
        return default_limit


class ThrottleProvisionTask(
    LimitedPerTypeThrottleMixin, structure_tasks.ThrottleProvisionTask
):
    pass


class ThrottleProvisionStateTask(
    LimitedPerTypeThrottleMixin, structure_tasks.ThrottleProvisionStateTask
):
    pass


class ManagedTenantListPullTask(structure_tasks.BackgroundListPullTask):
    """Pulls only the tenants Waldur manages: an unmanaged one has no
    credentials, and its shared networks are pulled through their shares.
    A tenant without a backend ID (NULL) was never provisioned, so there is
    no project to open a session for. A tenant whose marketplace resource is
    terminated is not pulled either."""

    model = models.Tenant

    def get_pulled_objects(self):
        return exclude_terminated_tenants(
            super()
            .get_pulled_objects()
            .filter(is_managed=True)
            .exclude(backend_id__isnull=True)
        )


class TenantResourcesPullTask(structure_tasks.BackgroundPullTask):
    def pull(self, tenant: models.Tenant):
        backend = OpenStackBackend(tenant.service_settings)
        backend.pull_tenant_volumes(tenant)
        backend.pull_tenant_snapshots(tenant)
        backend.pull_tenant_instances(tenant)

    def on_pull_success(self, tenant: models.Tenant):
        super().on_pull_success(tenant)
        # The pulls above only refresh what Waldur already has; servers and
        # volumes created outside Waldur are imported by the subscribers.
        domain_events.publish(events.TenantResourcesPulled(tenant=tenant))


class TenantResourcesListPullTask(ManagedTenantListPullTask):
    """Pull OpenStack tenant resources like instances, volumes, and snapshots from backend."""

    name = "openstack.tenant_resources_list_pull_task"
    pull_task = TenantResourcesPullTask


class TenantSubresourcesPullTask(structure_tasks.BackgroundPullTask):
    def pull(self, tenant: models.Tenant):
        backend = OpenStackBackend(tenant.service_settings)
        backend.pull_tenant_security_groups(tenant)
        backend.pull_tenant_server_groups(tenant)
        backend.pull_tenant_floating_ips(tenant)
        backend.pull_tenant_networks(tenant)
        backend.pull_tenant_subnets(tenant)
        backend.pull_tenant_ports(tenant)
        backend.pull_tenant_routers(tenant)
        backend.pull_tenant_load_balancers(tenant)
        backend.pull_tenant_pools(tenant)
        backend.pull_tenant_pool_members(tenant)
        backend.pull_tenant_healthmonitors(tenant)
        backend.pull_tenant_listeners(tenant)
        backend.pull_tenant_network_rbac_policies(tenant)
        # Last: a cloud without Designate skips it, and a Designate error does
        # not cost the pulls above.
        backend.pull_tenant_dns_zones_safely(tenant)


class TenantSubresourcesListPullTask(ManagedTenantListPullTask):
    """Pull OpenStack tenant subresources like security groups, networks, subnets, and ports from backend."""

    name = "openstack.tenant_subresources_list_pull_task"
    pull_task = TenantSubresourcesPullTask


class TenantPropertiesPullTask(structure_tasks.BackgroundPullTask):
    def pull(self, tenant: models.Tenant):
        backend = OpenStackBackend(tenant.service_settings)
        backend.pull_tenant_volume_types(tenant)
        backend.pull_tenant_volume_availability_zones(tenant)
        backend.pull_tenant_instance_availability_zones(tenant)
        backend.pull_tenant_flavors(tenant)
        backend.pull_tenant_images(tenant)


class TenantPropertiesListPullTask(ManagedTenantListPullTask):
    """Pull OpenStack tenant properties like flavors, images, and volume types from backend."""

    name = "openstack.tenant_properties_list_pull_task"
    pull_task = TenantPropertiesPullTask


@shared_task(name="openstack.pull_networks_of_unmanaged_owners")
def pull_networks_of_unmanaged_owners():
    """Refresh networks that unmanaged OpenStack projects share with tenants.

    Once per cloud, for every cloud with such a network. The cloud's pull of
    its resources is not enough: it skips clouds without a live offering, whose
    tenants are still pulled and still see these networks.
    """
    for service_settings in structure_models.ServiceSettings.objects.filter(
        is_active=True,
        id__in=models.Network.objects.filter(tenant__is_managed=False).values(
            "service_settings_id"
        ),
    ):
        OpenStackBackend(service_settings).pull_networks_of_unmanaged_owners()


@shared_task
def create_offerings_task(serialized_tenant):
    tenant = core_utils.deserialize_instance(serialized_tenant)
    create_offerings_for_volume_and_instance(tenant)


@shared_task(name="openstack.sync_federated_tenant_access")
def sync_federated_tenant_access():
    """Reconcile federated users' roles on managed tenants with project membership."""
    tenants = (
        models.Tenant.objects.filter(is_managed=True, state=CoreStates.OK)
        .exclude(backend_id="")
        .select_related("service_settings")
    )
    for tenant in tenants:
        if not tenant.service_settings.get_option("federated_user_domain"):
            continue
        core_tasks.BackendMethodTask().delay(
            core_utils.serialize_instance(tenant), "sync_federated_tenant_access"
        )


@shared_task(name="openstack.mark_stuck_updating_tenants_as_erred")
def mark_stuck_updating_tenants_as_erred():
    tenants_stuck = models.Tenant.objects.exclude(update_triggered=None).filter(
        update_triggered__lte=timezone.now() - datetime.timedelta(hours=2),
        state=CoreStates.UPDATING,
    )
    for tenant in tenants_stuck:
        tenant.set_erred()
        tenant.save(update_fields=["state"])


@shared_task(name="openstack.PullTenantUsageQuotas")
def pull_tenant_usage_quotas(tenant_id):
    """Pull quotas for a single tenant during usage billing poll."""
    try:
        tenant = models.Tenant.objects.get(pk=tenant_id)
    except models.Tenant.DoesNotExist:
        logger.warning("Tenant %s not found for usage quota pull", tenant_id)
        return
    try:
        backend = OpenStackBackend(tenant.service_settings)
        backend.pull_tenant_quotas(tenant)
    except Exception:
        logger.exception(
            "Failed to pull quotas for tenant %s during usage billing poll",
            tenant.uuid,
        )


@shared_task(name="openstack.TenantUsageBillingPoll")
def tenant_usage_billing_poll():
    """Poll quota usage for tenants whose offering uses USAGE billing.

    Runs on a 30-min base tick. Per-offering throttle (via Django cache)
    ensures each offering is polled at its configured interval.
    Dispatches a separate Celery task per tenant to leverage multiple workers.
    """
    from django.core.cache import cache

    from waldur_mastermind.marketplace import billing_mode
    from waldur_mastermind.marketplace.catalog import models as catalog_models
    from waldur_mastermind.marketplace.enums import OPENSTACK_TENANT_OFFERING
    from waldur_mastermind.marketplace.resources import models as resources_models
    from waldur_mastermind.marketplace_openstack.options import OpenStackPluginOptions

    offerings = (
        catalog_models.Offering.objects.filter(type=OPENSTACK_TENANT_OFFERING)
        .filter(billing_mode.usage_offering_q())
        .distinct()
    )

    for offering in offerings:
        interval_minutes = OpenStackPluginOptions.of(
            offering
        ).usage_poll_interval_minutes
        interval_minutes = max(15, min(1440, interval_minutes))

        throttle_key = f"usage_poll_throttle_{offering.uuid}"
        if not cache.add(throttle_key, True, timeout=interval_minutes * 60):
            continue

        resources = resources_models.Resource.objects.filter(
            offering=offering,
            state=resources_models.Resource.States.OK,
        ).prefetch_related("scope")

        for resource in resources:
            tenant = resource.scope
            if not tenant or not isinstance(tenant, models.Tenant):
                continue
            if tenant.state != CoreStates.OK:
                continue
            # A limit plan on the same offering is billed on quotas, not on
            # polled usage; skip its tenants.
            if not billing_mode.resolve_for_resource(resource).is_usage_based:
                continue
            pull_tenant_usage_quotas.delay(tenant.pk)
