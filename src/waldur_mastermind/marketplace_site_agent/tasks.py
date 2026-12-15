import datetime
import logging

from celery import shared_task
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, F, Max, Q
from django.utils import timezone

from waldur_core.configuration import config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import PersonalAccessToken
from waldur_core.logging import backend as logging_backend
from waldur_core.logging import enums as logging_enums
from waldur_core.logging import models as logging_models
from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging import utils as logging_utils
from waldur_core.structure.managers import get_active_tokens
from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OFFERING_USER_ALLOWED_OFFERING_TYPES,
    SITE_AGENT_OFFERING,
    OfferingStates,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils
from waldur_mastermind.marketplace_site_agent import enums, models, utils

logger = logging.getLogger(__name__)


# An agent counts as serving an offering when it registered for it and was
# heard from within this time: a restart, a service update or a processor run.
AGENT_SEEN_WITHIN = datetime.timedelta(days=7)

# How long the reconcile waits before asking again about a resource whose
# agent has not refreshed its last_sync.
RECONCILE_BACK_OFF = datetime.timedelta(hours=1)

# Resources the reconcile asks about per offering and run.
RECONCILE_BATCH_PER_OFFERING = 50


def _offerings_with_recent_agents(offering_ids):
    """Those of ``offering_ids`` with an agent identity heard from lately."""
    since = timezone.now() - AGENT_SEEN_WITHIN
    return set(
        models.AgentIdentity.objects.filter(offering_id__in=offering_ids)
        .filter(
            Q(last_restarted__gte=since)
            | Q(modified__gte=since)
            | Q(agentservice__modified__gte=since)
            | Q(agentservice__agentprocessor__last_run__gte=since)
        )
        .values_list("offering_id", flat=True)
        .distinct()
    )


def get_offering_ids_for_active_subscriptions(observable_object_type: str):
    """Offerings an agent serves for the type: the offerings the periodic
    safety nets (stale-resource reconcile, pending-order reminders) send to.

    An offering counts when something can receive its events of this type:

    * a subscription queue registered for it and the type, by an active user;
    * a unified consumer queue bound to it (below);
    * an offering an active subscriber can see, whose site agent registered an
      identity for it and was heard from within AGENT_SEEN_WITHIN. This covers
      agents that subscribe without registering per-offering queues.

    Seeing an offering is not enough on its own. A staff subscriber sees every
    site agent offering, served or not, and the resources of an offering no
    agent serves are never synced: sent to every run, they would take every
    other resource's turn.
    """
    active_subscriptions = logging_models.EventSubscription.objects.filter(
        user__is_active=True,
        observable_objects__contains=[{"object_type": observable_object_type}],
    ).select_related("user")

    site_agent_offerings = catalog_models.Offering.objects.filter(
        type=SITE_AGENT_OFFERING
    )
    queued_offering_uuids = logging_models.EventSubscriptionQueue.objects.filter(
        event_subscription__user__is_active=True,
        object_type=observable_object_type,
    ).values_list("offering_uuid", flat=True)
    offering_ids = set(
        site_agent_offerings.filter(uuid__in=queued_offering_uuids).values_list(
            "id", flat=True
        )
    )

    visible_ids = set()
    for subscription in active_subscriptions:
        visible_ids.update(
            catalog_models.Offering.objects.all()
            .filter_for_user(subscription.user)
            .filter(type=SITE_AGENT_OFFERING)
            .values_list("id", flat=True)
        )
    offering_ids |= _offerings_with_recent_agents(visible_ids - offering_ids)

    # Also count offerings covered by a UNIFIED consumer bound directly to them
    # (how register_queue binds a migrated site agent). Without this, an operator
    # following the migration runbook — which DELETEs the legacy EventSubscription
    # after cut-over — would silently drop the migrated offering from these hourly
    # safety-net tasks (stale-resource resync, pending-order reminders).
    offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
    site_agent_offering_ids = set(site_agent_offerings.values_list("id", flat=True))
    consumer_scopes = (
        logging_models.EventConsumerScope.objects.filter(
            content_type=offering_ct,
            consumer__queue_created=True,
            consumer__user__is_active=True,
        )
        .exclude(consumer__rmq_username="")
        .select_related("consumer")
    )
    for scope in consumer_scopes:
        if scope.object_id not in site_agent_offering_ids:
            continue
        consumer_types = scope.consumer.object_types
        # Empty object_types means "all types".
        if not consumer_types or observable_object_type in consumer_types:
            offering_ids.add(scope.object_id)

    return offering_ids


@shared_task(name="waldur_mastermind.marketplace_site_agent.sync_offering_users")
def sync_offering_users():
    """Create or restore the missing offering users of every eligible offering.

    The safety net of the role and resource event tasks: an account whose event
    task failed, or that no event asked for, is created here. It covers every
    offering type with offering users, not only site-agent ones: the task's
    Celery name and beat entry keep their site-agent names, because beat, Sentry
    cron monitors and the agent task statistics refer to them.

    Offerings whose usernames the provider sets (the ``service_provider``
    policy) are left out. The policy is resolved the way every other caller
    resolves it: the offering's own value, else its provider's, else the
    default. Filtering on the stored key instead dropped every offering that
    does not carry the key (a missing JSON key compares as NULL), so an
    offering inheriting a Waldur-generated policy from its provider was never
    synced.
    """
    candidates = catalog_models.Offering.objects.filter(
        type__in=OFFERING_USER_ALLOWED_OFFERING_TYPES,
        state__in=[
            OfferingStates.ACTIVE,
            OfferingStates.PAUSED,
        ],
        plugin_options__service_provider_can_create_offering_user=True,
    ).select_related("customer__serviceprovider")
    offerings = [
        offering
        for offering in candidates
        if offering.resolve_account_setting("username_generation_policy")
        != marketplace_utils.UsernameGenerationPolicy.SERVICE_PROVIDER.value
    ]

    accounts_utils.user_offerings_mapping(offerings)


@shared_task(
    name="waldur_mastermind.marketplace_site_agent.mark_offering_backend_as_disconnected_after_timeout"
)
def mark_offering_backend_as_disconnected_after_timeout():
    """Mark site-agent integrations Disconnected after an hour without a request.

    Usage reporting is not one of these. A provider pushes usage on their own
    schedule, including a one-shot run days apart, and silence is not a dropped
    connection. The row keeps the time of the last report-agent request.
    """
    one_hour_ago = timezone.now() - datetime.timedelta(hours=1)
    integration_statuses = site_agent_models.IntegrationStatus.objects.filter(
        status=site_agent_models.IntegrationStatus.States.ACTIVE,
        offering__type=SITE_AGENT_OFFERING,
        last_request_timestamp__lt=one_hour_ago,
    ).exclude(agent_type=site_agent_models.IntegrationStatus.AgentTypes.USAGE_REPORTING)
    for integration_status in integration_statuses:
        integration_status.set_backend_disconnected()
        integration_status.save(update_fields=["status"])


@shared_task(name="waldur_mastermind.marketplace_site_agent.sync_resources")
def sync_resources():
    """Ask site agents again about resources they have not synced for an hour.

    The reconcile of agents that take events: a message an agent missed is
    sent again. Only offerings an agent serves are considered, at most
    RECONCILE_BATCH_PER_OFFERING resources of each per run, and a resource
    asked about is not asked again for RECONCILE_BACK_OFF. Resources never
    asked come first, then those asked longest ago, so a resource whose agent
    never confirms (and keeps its old last_sync) waits its turn instead of
    taking everyone else's.

    The message is sent even when its content equals the last one sent: the
    point is to resend what the agent may have missed.
    """
    offering_ids = get_offering_ids_for_active_subscriptions(
        logging_enums.ObservableObjectType.RESOURCE.value
    )

    now = timezone.now()
    due = resources_models.Resource.objects.filter(
        last_sync__lte=now - datetime.timedelta(hours=1),
        state__in=[ResourceStates.OK, ResourceStates.ERRED],
    ).filter(
        Q(last_sync_requested__isnull=True)
        | Q(last_sync_requested__lte=now - RECONCILE_BACK_OFF)
    )

    for offering_id in sorted(offering_ids):
        resources = list(
            due.filter(offering_id=offering_id).order_by(
                F("last_sync_requested").asc(nulls_first=True), "last_sync"
            )[:RECONCILE_BATCH_PER_OFFERING]
        )
        if not resources:
            continue
        resources_services.record_sync_requests(
            resource_ids=[resource.id for resource in resources], when=now
        )
        for resource in resources:
            utils.push_resource_update_message(resource, force=True)


@shared_task(name="waldur_mastermind.marketplace_site_agent.sync_resource")
def sync_resource(serialized_instance):
    """
    Send a message to Waldur Site Agent for the resource sync.
    Processes only resources that users have subscribed to receive updates for.
    """
    logger.info("Syncing resource %s", serialized_instance)
    resource = core_utils.deserialize_instance(serialized_instance)
    logger.info("Resource %s deserialized", resource)
    # Push update message to Waldur Site Agent (force=True: user-triggered via pull API)
    utils.push_resource_update_message(resource, force=True)


# How long after its creation an executing order is still resent to agents.
EXECUTING_ORDER_RESEND_WINDOW = datetime.timedelta(days=7)


@shared_task(
    name="waldur_mastermind.marketplace_site_agent.send_messages_about_pending_orders"
)
def send_messages_about_pending_orders():
    """Resend the orders a site agent has yet to act on.

    Covers pending-provider orders created over an hour ago and executing
    orders left unchanged for over an hour: an executing order placed by a
    policy or an integration is published once on creation, and if that
    message is lost nothing else would tell the agent about it.

    Executing orders are resent only within EXECUTING_ORDER_RESEND_WINDOW of
    their creation. An order stuck in executing for longer is left to the
    provider: resending it would have an agent that takes events only act on
    it now, terminating or creating an allocation long after it was asked.

    Uses MessageStateTracker to skip sending if order state hasn't changed
    since the last notification: an unchanged order is retried at most once
    per the tracker's cache lifetime, not on every hourly run.
    """
    offering_ids = get_offering_ids_for_active_subscriptions(
        logging_enums.ObservableObjectType.ORDER.value
    )

    now = timezone.now()
    one_hour_ago = now - datetime.timedelta(hours=1)
    pending_orders = orders_models.Order.objects.filter(
        Q(state=OrderStates.PENDING_PROVIDER, created__lt=one_hour_ago)
        | Q(
            state=OrderStates.EXECUTING,
            modified__lt=one_hour_ago,
            created__gte=now - EXECUTING_ORDER_RESEND_WINDOW,
        ),
        offering__id__in=offering_ids,
    ).select_related("offering")

    for order in pending_orders:
        payload = {
            "order_uuid": order.uuid.hex,
            "order_state": order.get_state_display(),
        }

        # Check if content has changed since last send (idempotency)
        if not logging_utils.MessageStateTracker.should_send_message(
            order.uuid.hex,
            logging_enums.ObservableObjectType.ORDER.value,
            payload,
        ):
            logger.debug(
                "Skipping pending order message for %s (content unchanged)", order
            )
            continue

        # Add sequence number for consumer-side ordering
        payload["sequence_number"] = logging_utils.get_next_sequence_number(
            order.uuid.hex, logging_enums.ObservableObjectType.ORDER.value
        )

        offering = order.offering
        messages = site_agent_utils.prepare_messages(
            offering, payload, logging_enums.ObservableObjectType.ORDER
        )
        if messages:
            logging_tasks.publish_messages.delay(messages)
            logger.info("Sent pending order message for %s", order)


@shared_task(
    name="waldur_mastermind.marketplace_site_agent.mark_agent_services_as_inactive"
)
def mark_agent_services_as_inactive():
    """Mark a daemon agent service Idle after 10 minutes without a processor run.

    The report service is exempt. Usage reporting runs when the provider's
    accounting run finishes and then exits, so a quiet ``report`` service is
    not an idle daemon. Its processor ``last_run`` stays the record of the
    last report.
    """
    threshold = timezone.now() - datetime.timedelta(minutes=10)

    # Aggregate the latest processor run per service in a single query instead of
    # querying the processors of every active service separately. Max() ignores
    # NULL last_run values, and the __lte filter drops services whose processors
    # have never run as well as services without any processors at all.
    stale_agent_services = list(
        models.AgentService.objects.filter(state=enums.AgentServiceState.ACTIVE)
        .exclude(mode=enums.REPORT_SERVICE_MODE)
        .annotate(last_processor_run=Max("agentprocessor__last_run"))
        .filter(last_processor_run__lte=threshold)
    )

    if not stale_agent_services:
        return

    models.AgentService.objects.filter(
        id__in=[agent_service.id for agent_service in stale_agent_services]
    ).update(state=enums.AgentServiceState.IDLE, modified=timezone.now())

    for agent_service in stale_agent_services:
        logger.info(
            "Agent service %s has been marked as inactive because its processors have not ran for more than 10 minutes.",
            agent_service.name,
        )


@shared_task(name="waldur_mastermind.marketplace_site_agent.cleanup_site_agent_logs")
def cleanup_site_agent_logs():
    """
    Enforce row count limit per agent identity.

    Keeps newest logs, deletes oldest when count exceeds the configured limit.
    Runs periodically to maintain log volume within limits.
    """
    max_rows = config.SITE_AGENT_LOG_MAX_ROWS_PER_IDENTITY

    identities = models.AgentIdentity.objects.annotate(log_count=Count("logs")).filter(
        log_count__gt=max_rows
    )

    for identity in identities:
        total_count = identity.log_count
        cutoff_row = (
            models.SiteAgentLog.objects.filter(agent_identity=identity)
            .order_by("-timestamp")
            .values_list("timestamp", flat=True)[max_rows : max_rows + 1]
        )
        if cutoff_row:
            deleted, _ = models.SiteAgentLog.objects.filter(
                agent_identity=identity, timestamp__lte=cutoff_row[0]
            ).delete()
            logger.info(
                "Cleaned up %d site agent log entries for identity %s (had %d rows, limit %d)",
                deleted,
                identity.uuid,
                total_count,
                max_rows,
            )


@shared_task(name="waldur_mastermind.marketplace_site_agent.cleanup_stale_agent_queues")
def cleanup_stale_agent_queues() -> None:
    """Tear down unified-queue RMQ state for consumers whose owner is inactive.

    Mirrors `waldur_core.logging.delete_stale_event_subscriptions` for the
    EventConsumer-backed path: when the owner's credential is no longer active
    (or the user is gone), drop the RMQ queue and user and flip the consumer
    back to an unregistered state.

    An owner counts as active if they hold a live DRF token OR a live Personal
    Access Token. The PAT arm is essential: a PAT-backed agent typically
    has no DRF token at all, so keying off DRF tokens alone would reap every
    PAT-backed agent on the next run.
    """
    active_user_ids = set(get_active_tokens().values_list("user_id", flat=True))
    active_user_ids |= set(
        PersonalAccessToken.objects.filter(
            is_active=True, expires_at__gt=timezone.now()
        ).values_list("user_id", flat=True)
    )

    stale = (
        logging_models.EventConsumer.objects.filter(queue_created=True)
        .exclude(rmq_username="")
        .exclude(user_id__in=active_user_ids)
        .select_related("user")
    )

    rmq_backend = logging_backend.RabbitMQManagementBackend()
    # Client-side chunks: RabbitMQ calls and a save happen between fetches,
    # which a server-side cursor would not survive behind a pooler.
    for consumer in core_utils.chunked_queryset(stale):
        queue_name = consumer.queue_name
        try:
            rmq_backend.delete_queue(consumer.user.uuid.hex, queue_name)
        except Exception as e:
            logger.warning(
                "Failed to delete stale RabbitMQ queue %s: %s", queue_name, e
            )

        try:
            rmq_backend.delete_rabbitmq_user(consumer.rmq_username)
        except Exception as e:
            logger.warning(
                "Failed to delete stale RabbitMQ user %s for consumer %s: %s",
                consumer.rmq_username,
                consumer,
                e,
            )

        consumer.rmq_username = ""
        consumer.queue_created = False
        consumer.save(update_fields=["rmq_username", "queue_created"])
        logger.info("Cleared stale consumer queue state for %s", consumer)


@shared_task(
    name="waldur_mastermind.marketplace_site_agent.cleanup_dangling_agent_queues"
)
def cleanup_dangling_agent_queues() -> None:
    """Sync queue_created with RMQ reality when the RMQ user has vanished.

    Mirrors `waldur_core.logging.delete_dangling_event_subscriptions`: if
    the RMQ user backing an EventConsumer has been removed out of band, the
    queue is already gone — flip `queue_created` so the pre_delete handler
    and re-registrations behave correctly.
    """
    rmq_backend = logging_backend.RabbitMQManagementBackend()

    candidates = logging_models.EventConsumer.objects.filter(
        queue_created=True
    ).exclude(rmq_username="")
    # See cleanup_stale_agent_queues: same pooler-safe walk.
    for consumer in core_utils.chunked_queryset(candidates):
        try:
            rmq_user_info = rmq_backend.get_user(consumer.rmq_username)
        except Exception as exc:
            logger.exception(
                "Unable to query RabbitMQ user for consumer %s: %s", consumer, exc
            )
            continue
        if rmq_user_info is None:
            logger.info(
                "Clearing dangling consumer queue state for %s (RMQ user %s missing)",
                consumer,
                consumer.rmq_username,
            )
            consumer.rmq_username = ""
            consumer.queue_created = False
            consumer.save(update_fields=["rmq_username", "queue_created"])
