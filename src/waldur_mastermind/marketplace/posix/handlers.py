import logging

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import ProtectedError, QuerySet

from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OrderTypes, ResourceStates
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources.models import Resource

from . import ids as posix_ids
from . import project_groups, tasks

logger = logging.getLogger(__name__)


def release_posix_allocations_on_consumer_deletion(sender, instance, **kwargs):
    """Mark the deleted POSIX id consumer's identity as released.

    A user identity is shared across the offerings that resolve to one pool, so
    deleting an offering user releases nothing while another account of that user
    still resolves there; only the last one frees the value. Robot accounts and
    groups are released per consumer.

    A released value is recycled automatically on the next allocation from the
    same pool and namespace; the released row is kept as an audit trail. Note:
    OfferingUser also has a soft DELETED lifecycle state — release is
    intentionally tied to actual row deletion only.
    """
    posix_ids.release_posix_allocations(instance)


def create_provider_project_group_for_resource(
    sender, instance: Resource, created=False, **kwargs
):
    """Give the resource's project its POSIX group at the provider on first use.

    Runs on creation and on every state change into a non-terminated state, so
    a group missed earlier (the switch was off, no pool yet) is caught up. The
    group outlives the project's resources: a terminated resource changes
    nothing here.
    """
    if not created and not instance.tracker.has_changed("state"):
        return
    if instance.state == ResourceStates.TERMINATED:
        return
    if not project_groups.offering_type_qualifies(instance):
        return
    resource = instance
    transaction.on_commit(
        lambda: project_groups.run_safely(
            project_groups.ensure_group_for_resource, resource
        )
    )


def release_provider_project_group_gid(sender, instance, **kwargs):
    """Release a deleted project group's GID, never to be recycled."""
    posix_ids.release_project_group_gid(instance)


def send_project_group_saved_message(
    sender, instance: posix_models.ServiceProviderProjectGroup, created=False, **kwargs
):
    """Announce a project group a directory can write, or a change to one.

    A group without a GID is not announced: a directory cannot write it, and
    the allocation that numbers it announces it then (see
    ``project_groups.allocate_gid``, which numbers it without a save).
    """
    if instance.gid is None:
        if not created and instance.tracker.previous("gid") is not None:
            # A GID cleared by hand: the directory still carries the old one.
            project_groups.publish_change(instance, "update", ["gid"])
        return
    if created or instance.tracker.previous("gid") is None:
        project_groups.publish_change(instance, "create")
        return
    changed = [
        field for field in ("name", "gid") if instance.tracker.has_changed(field)
    ]
    if changed:
        project_groups.publish_change(instance, "update", changed)


def send_project_group_deleted_message(
    sender, instance: posix_models.ServiceProviderProjectGroup, origin=None, **kwargs
):
    """Announce a deleted project group that a directory could have written.

    Nothing is sent for a group that never had a GID (it was never announced),
    nor for groups going with their provider or its organization in a cascade:
    the provider's listing is then empty, and a directory writer leaves its
    entries alone on an empty listing rather than acting on it.
    """
    if instance.gid is None:
        return
    deleting_group_itself = isinstance(
        origin, posix_models.ServiceProviderProjectGroup
    ) or (
        isinstance(origin, QuerySet)
        and origin.model is posix_models.ServiceProviderProjectGroup
    )
    if not deleting_group_itself:
        return
    try:
        service_provider = instance.service_provider
    except catalog_models.ServiceProvider.DoesNotExist:
        return
    project_groups.publish(
        service_provider, project_groups.change_payload(instance, "delete")
    )


def send_project_groups_switch_message(
    sender, instance: catalog_models.ServiceProvider, created=False, **kwargs
):
    """Announce project groups being switched on or off for the provider.

    A consumer reconciles every group then: switched on, the existing groups
    become its to write; switched off, no new group is created.
    """
    enabled = instance.project_groups_enabled
    if created:
        if not enabled:
            return
    else:
        previous = instance.tracker.previous("account_options") or {}
        if bool(previous.get("project_groups_enabled")) == enabled:
            return
    project_groups.publish(
        instance, {"action": "switch", "project_groups_enabled": enabled}
    )


def backfill_project_groups_when_enabled(
    sender, instance: catalog_models.ServiceProvider, created=False, **kwargs
):
    """Create the groups of projects already using the provider when switched on."""
    if not instance.project_groups_enabled:
        return
    if not created:
        previous = instance.tracker.previous("account_options") or {}
        if previous.get("project_groups_enabled"):
            return
    for warning in project_groups.switch_warnings(instance, instance.account_options):
        logger.warning("Project groups enabled for %s: %s", instance, warning)
    provider_uuid = instance.uuid.hex
    transaction.on_commit(
        lambda: tasks.backfill_provider_project_groups.delay(provider_uuid)
    )


# TimeStampedModel adds "modified" to every update_fields save.
POOL_COUNTER_FIELDS = {"next_uid", "next_gid", "next_group_gid", "modified"}


def backfill_project_groups_when_pool_saved(
    sender, instance: posix_models.PosixIdPool, created=False, **kwargs
):
    """Number the provider's groups whenever the pool may be able to.

    A new pool first reserves the GIDs the provider's groups already carry, so
    it never hands them out again. Then, on creation and on any update -- a
    group or GID range added or extended -- groups still without a GID get one.
    """
    if not instance.service_provider_id:
        return
    update_fields = kwargs.get("update_fields")
    if update_fields and set(update_fields) <= POOL_COUNTER_FIELDS:
        # The allocator advancing a counter; the ranges are unchanged.
        return
    if created:
        project_groups.register_existing_gids(instance)
    if not instance.service_provider.project_groups_enabled:
        return
    provider_uuid = instance.service_provider.uuid.hex
    transaction.on_commit(
        lambda: tasks.backfill_provider_project_groups.delay(provider_uuid)
    )


def protect_pool_holding_project_group_gids(
    sender, instance: posix_models.PosixIdPool, origin=None, **kwargs
):
    """Refuse to delete a pool on its own while project groups hold GIDs from it.

    Deleting the pool would take the identity rows with it while the groups
    keep their GIDs, and a new pool would then hand the same GIDs to other
    projects. Checked here rather than in the API so that the admin is refused
    too. Deleting the service provider (or its organization) is different: its
    project groups go with it, so the cascade is allowed.
    """
    deleting_pool_itself = isinstance(origin, posix_models.PosixIdPool) or (
        isinstance(origin, QuerySet) and origin.model is posix_models.PosixIdPool
    )
    if not deleting_pool_itself:
        return
    group_ct = ContentType.objects.get_for_model(
        posix_models.ServiceProviderProjectGroup
    )
    held = posix_models.PosixIdentity.objects.filter(
        pool=instance, released_at__isnull=True, content_type=group_ct
    ).first()
    if held is not None:
        # One protected object, so the API maps it to 409 Conflict.
        raise ProtectedError(
            f"POSIX ID pool {instance} still supplies the GIDs of project "
            "groups; delete the service provider or move the groups first.",
            {held},
        )


def create_provider_project_group_on_order_approval(
    sender, instance: Order, created=False, **kwargs
):
    """A resource starts to count once its create order has been approved."""
    order = instance
    if order.type != OrderTypes.CREATE or not order.resource_id:
        return
    if not created and not order.tracker.has_changed("state"):
        return
    if order.state not in project_groups.APPROVED_STATES:
        return
    if not project_groups.offering_type_qualifies(order):
        return
    resource = order.resource
    transaction.on_commit(
        lambda: project_groups.run_safely(
            project_groups.ensure_group_for_resource, resource
        )
    )


def ensure_groups_on_offering_moved(event: catalog_events.OfferingMoved):
    """Subscribed on commit to ``catalog.events.OfferingMoved``.

    The projects using the offering now use the target provider. Creating
    their groups tells the provider's agents, so it waits for the move to
    commit; a second delivery finds the groups and their GIDs in place.
    """
    project_groups.ensure_groups_for_offering(event.offering)


def ensure_group_on_resource_moved(event: resource_events.ResourceMoved):
    """Subscribed on commit to ``resources.events.ResourceMoved``.

    The target project now uses the offering's provider. The source project
    keeps its group, which goes out of use if this was its last resource.
    Creating the group tells the provider's agents, so it waits for the move
    to commit; a second delivery finds the group and its GID in place.
    """
    project_groups.ensure_group_for_resource(event.resource)
