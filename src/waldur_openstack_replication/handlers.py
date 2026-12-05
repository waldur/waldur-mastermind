from waldur_core.core.enums import CoreStates
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_openstack_replication.models import Migration


def handle_migration_post_save(sender, instance: Migration, created, **kwargs):
    """Handle migration post-save events."""
    migration = instance
    if created:
        return
    if not migration.tracker.has_changed("state"):
        return
    if migration.state not in (CoreStates.OK, CoreStates.ERRED):
        return
    orders_services.record_executed_order(
        project=migration.dst_resource.project,
        offering=migration.dst_resource.offering,
        resource=migration.dst_resource,
        created=migration.created,
        created_by=migration.created_by,
        limits=migration.dst_resource.limits,
        state=OrderStates.DONE
        if migration.state == CoreStates.OK
        else OrderStates.ERRED,
        consumer_reviewed_by=migration.created_by,
        provider_reviewed_by=migration.created_by,
        consumer_reviewed_at=migration.created,
        provider_reviewed_at=migration.created,
        error_message=migration.error_message,
        error_traceback=migration.error_traceback,
    )
