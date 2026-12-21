import logging
import time
from collections import defaultdict
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from waldur_core.configuration import config
from waldur_core.core import hooks as core_hooks
from waldur_core.core import utils as core_utils
from waldur_core.core.auth_utils import AUTH_METHOD_OIDC
from waldur_core.core.managers import get_active_tokens
from waldur_core.core.models import PersonalAccessToken, User
from waldur_core.logging import backend, models, utils
from waldur_core.logging.circuit_breaker import stomp_circuit_breaker
from waldur_core.logging.event_logger import get_event_groups
from waldur_core.logging.exceptions import RabbitMQError
from waldur_core.logging.models import BaseHook, Event, Feed, UserDataAccessLog
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.utils import get_users

logger = logging.getLogger(__name__)


@shared_task(name="waldur_core.logging.process_event")
def process_event(event_id):
    event = Event.objects.get(id=event_id)
    for hook in get_matching_hooks(event):
        hook.process(event)

    process_system_notification(event)


def get_hooks(
    event_type,
    project=None,
    customer=None,
):
    groups = [g[0] for g in get_event_groups().items() if event_type in g[1]]

    for hook in models.SystemNotification.objects.filter(
        Q(event_types__contains=event_type) | Q(event_groups__has_any_keys=groups)
    ):
        hook_class = hook.hook_content_type.model_class()
        users_qs: list[QuerySet[User]] = []

        if project:
            if "admin" in hook.roles:
                users_qs.append(get_users(project, RoleEnum.PROJECT_ADMIN))
            if "manager" in hook.roles:
                users_qs.append(get_users(project, RoleEnum.PROJECT_MANAGER))
            if "owner" in hook.roles:
                users_qs.append(get_users(project.customer, RoleEnum.CUSTOMER_OWNER))

        if customer:
            if "owner" in hook.roles:
                users_qs.append(get_users(customer, RoleEnum.CUSTOMER_OWNER))

        if len(users_qs) > 1:
            users = users_qs[0].union(*users_qs[1:])
        elif len(users_qs) == 1:
            users = users_qs[0]
        else:
            users = []

        for user in users:
            if user.email:
                yield hook_class(
                    user=user, event_types=hook.event_types, email=user.email
                )


def process_system_notification(event: models.Event):
    project_model = core_hooks.get_project_model()
    project = None
    if project_model is not None:
        project_ct = ContentType.objects.get_for_model(project_model)
        project_feed = Feed.objects.filter(event=event, content_type=project_ct).first()
        project = project_feed and project_feed.scope

    customer_model = core_hooks.get_customer_model()
    customer = None
    if customer_model is not None:
        customer_ct = ContentType.objects.get_for_model(customer_model)
        customer_feed = Feed.objects.filter(
            event=event, content_type=customer_ct
        ).first()
        customer = customer_feed and customer_feed.scope

    for hook in get_hooks(event.event_type, project=project, customer=customer):
        if check_event(event, hook):
            hook.process(event)


def get_matching_hooks(event):
    """
    Returns a list of hooks that match the event.
    """
    active_hooks = BaseHook.get_active_hooks()
    return [hook for hook in active_hooks if check_event(event, hook)]


def check_event(event: models.Event, hook):
    # Check that event matches with hook
    if event.event_type not in hook.all_event_types:
        return False
    if not utils.can_view_event(hook.user, event):
        return False

    # Check permissions: the hook owner must be able to read the scope and
    # its event feed, exactly as through the events API.
    for feed in Feed.objects.filter(event=event):
        qs = feed.content_type.model_class().get_permitted_objects(hook.user)
        if not qs.filter(id=feed.object_id).exists():
            continue
        if feed.scope is not None and not utils.can_view_scope_event(
            hook.user, feed.scope, event
        ):
            continue
        return True

    return False


@shared_task(name="waldur_core.logging.delete_stale_event_subscriptions")
def delete_stale_event_subscriptions():
    active_tokens_list = get_active_tokens()
    stale_event_subscriptions = models.EventSubscription.objects.exclude(
        user__auth_token__in=active_tokens_list
    )

    logger.info(
        "Deleting %s event subscriptions for inactive sessions",
        stale_event_subscriptions.count(),
    )
    removed_subscriptions = utils.delete_stale_subscriptions(stale_event_subscriptions)
    removed_subscriptions.delete()


@shared_task(
    name="waldur_core.logging.tasks.publish_messages",
    bind=True,
    autoretry_for=(ConnectionError, OSError, Exception),
    retry_backoff=True,
    retry_backoff_max=300,  # Max 5 minutes between retries
    max_retries=5,
    retry_jitter=True,  # Add randomness to prevent thundering herd
)
def publish_messages(self, messages: list[dict[str, str]]) -> dict:
    """Publish messages to STOMP message queue.

    Uses Celery's built-in retry mechanism with exponential backoff.
    Returns statistics about successful and failed message delivery.
    """
    stomp_messages, webhook_payloads = _split_by_transport(messages)
    if webhook_payloads:
        # Each webhook consumer gets its own delivery task, so a dead listener
        # retries on its own schedule. The STOMP half is re-queued as a task of
        # its own rather than published here: this task retries with its
        # original arguments, and must not hand the webhooks out a second time.
        for consumer_uuid, payloads in webhook_payloads.items():
            deliver_webhook_messages.delay(consumer_uuid, payloads)
        if stomp_messages:
            publish_messages.delay(stomp_messages)
        return {
            "stomp": {"sent": 0, "failed": 0},
            "webhook_consumers": len(webhook_payloads),
            "retry_count": self.request.retries,
        }

    results = {
        "stomp": {"sent": 0, "failed": 0},
        "retry_count": self.request.retries,
    }

    # STOMP publishing. The underlying call already logs failures (rate-limited
    # to keep sustained outages from flooding the error stream) and updates the
    # circuit breaker. Don't re-log the same condition here — Celery's
    # task_retry / task_failed log will capture the retry path on its own.
    successful, failed = utils.publish_stomp_messages(messages)
    results["stomp"]["sent"] = successful
    results["stomp"]["failed"] = failed

    # If all STOMP messages failed and the circuit breaker hasn't already
    # tripped, raise so Celery retries this task. Once the breaker is OPEN we
    # accept the loss for this batch — Celery retrying would just keep hitting
    # the same dead backend.
    if failed > 0 and successful == 0 and not stomp_circuit_breaker.is_open():
        raise ConnectionError(f"All {failed} STOMP messages failed to publish")

    return results


def _split_by_transport(messages):
    """STOMP messages as a list, webhook payloads grouped by consumer uuid."""
    stomp_messages = []
    webhook_payloads = defaultdict(list)
    for message in messages:
        consumer_uuid = message.get("webhook_consumer")
        if consumer_uuid:
            webhook_payloads[consumer_uuid].append(message["payload"])
        else:
            stomp_messages.append(message)
    return stomp_messages, dict(webhook_payloads)


WEBHOOK_MAX_RETRIES = 8
WEBHOOK_RETRY_BACKOFF_MAX = 600


@shared_task(
    name="waldur_core.logging.deliver_webhook_messages",
    bind=True,
    max_retries=WEBHOOK_MAX_RETRIES,
    # Off the default queue: a slow or unreachable listener must not starve
    # every other task of workers.
    is_background=True,
)
def deliver_webhook_messages(self, consumer_uuid: str, payloads: list[str]) -> dict:
    """POST each payload of one batch, in order, to a webhook consumer.

    Delivery is at-least-once, and ordered only within this batch: every event
    is its own batch and retries on its own schedule, so two events can arrive
    in either order. Messages carry ``emitted_at`` and an
    ``X-Waldur-Message-Id`` header so the receiver can reorder and deduplicate.

    On the first failure the task retries with the payloads not yet delivered,
    with exponential backoff. Once the retries are exhausted the remainder is
    dropped and logged; ``resync`` is how a receiver recovers the full state.
    """
    consumer = (
        models.EventConsumer.objects.filter(
            uuid=consumer_uuid, delivery=models.EventConsumer.Delivery.WEBHOOK
        )
        .exclude(webhook_url="")
        .select_related("user")
        .first()
    )
    if consumer is None or not _may_still_receive(consumer):
        # Deleted, switched away from webhook delivery, or its owner lost the
        # right to this feed since the messages were queued (retries can run
        # for half an hour after dispatch).
        return {"sent": 0, "dropped": len(payloads)}

    sent = 0
    for index, payload in enumerate(payloads):
        try:
            utils.post_consumer_webhook(
                consumer.webhook_url,
                payload,
                utils.webhook_message_id(consumer_uuid, payload),
            )
        except SoftTimeLimitExceeded:
            # A long batch against a slow listener: hand the rest to a fresh
            # task rather than lose it with this one.
            _record_webhook_delivery(consumer, sent)
            deliver_webhook_messages.delay(consumer_uuid, payloads[index:])
            return {"sent": sent, "requeued": len(payloads) - index}
        except utils.WebhookDeliveryError as exc:
            _record_webhook_delivery(consumer, sent, error=str(exc))
            remaining = payloads[index:]
            if self.request.retries >= self.max_retries:
                logger.error(
                    "Dropping %s webhook messages for event consumer %s after %s "
                    "retries: %s",
                    len(remaining),
                    consumer_uuid,
                    self.request.retries,
                    exc,
                )
                return {"sent": sent, "dropped": len(remaining)}
            countdown = min(WEBHOOK_RETRY_BACKOFF_MAX, 10 * 2**self.request.retries)
            raise self.retry(args=[consumer_uuid, remaining], countdown=countdown)
        sent += 1

    _record_webhook_delivery(consumer, sent)
    return {"sent": sent, "dropped": 0}


def _may_still_receive(consumer) -> bool:
    """Delivery-time re-check of the owner.

    Only staff can create a webhook consumer, and the feed leaves the platform
    for a third party, so it stops as soon as its owner is no longer active
    staff or support -- bound or global alike.
    """
    user = consumer.user
    return user.is_active and (user.is_staff or user.is_support)


def _record_webhook_delivery(consumer, sent: int, error: str | None = None) -> None:
    # A queryset update, not save(): delivery tasks for one consumer may run
    # concurrently with an API edit of the same row.
    now = timezone.now()
    fields = {}
    if sent:
        fields["last_delivered_at"] = now
    if error is not None:
        fields["last_error"] = error
        fields["last_error_at"] = now
    if fields:
        models.EventConsumer.objects.filter(pk=consumer.pk).update(**fields)


@shared_task(name="waldur_core.logging.cleanup_orphan_subscription_queues")
def cleanup_orphan_subscription_queues() -> None:
    """Delete RabbitMQ subscription queues that have no matching DB record.

    This handles cases where:
    - The pre_delete signal failed to clean up a queue
    - DB records were deleted manually without triggering signals
    - Data corruption left orphaned queues in RabbitMQ

    Handles both subscription_ and consumer_ prefixed queues.
    """
    rmq_backend = backend.RabbitMQManagementBackend()
    all_vhost_data = rmq_backend.list_all_subscription_queues()
    deleted_count = 0

    for vhost_info in all_vhost_data:
        vhost = vhost_info["vhost"]
        for queue_info in vhost_info["queues"]:
            queue_name = queue_info["name"]

            # Handle consumer_ queues (unified EventConsumer path)
            if queue_name.startswith("consumer_"):
                consumer_uuid = utils.parse_consumer_queue_name(queue_name)
                if consumer_uuid:
                    has_consumer = models.EventConsumer.objects.filter(
                        uuid=consumer_uuid,
                        queue_created=True,
                    ).exists()
                    if has_consumer:
                        continue
                # Orphan consumer queue
                logger.info(
                    "Deleting orphan consumer queue %s in vhost %s",
                    queue_name,
                    vhost,
                )
                try:
                    rmq_backend.delete_queue(vhost, queue_name)
                    deleted_count += 1
                except Exception as e:
                    logger.warning(
                        "Failed to delete orphan queue %s in vhost %s: %s",
                        queue_name,
                        vhost,
                        e,
                    )
                continue

            # Handle subscription_ queues (existing logic)
            has_db_record = models.EventSubscriptionQueue.objects.filter(
                event_subscription__user__uuid=vhost,
                offering_uuid__isnull=False,
            ).exists()

            if has_db_record:
                matching = any(
                    q.queue_name == queue_name
                    for q in models.EventSubscriptionQueue.objects.filter(
                        event_subscription__user__uuid=vhost
                    )
                )
                if matching:
                    continue

            logger.info(
                "Deleting orphan subscription queue %s in vhost %s",
                queue_name,
                vhost,
            )
            try:
                rmq_backend.delete_queue(vhost, queue_name)
                deleted_count += 1
            except Exception as e:
                logger.warning(
                    "Failed to delete orphan queue %s in vhost %s: %s",
                    queue_name,
                    vhost,
                    e,
                )

    if deleted_count:
        logger.info("Cleaned up %d orphan subscription queues", deleted_count)


# A connection younger than this may belong to a consumer that has just
# subscribed: the management API lists new consumers up to a few seconds late.
DEAF_CONNECTION_GRACE = timedelta(seconds=60)


@shared_task(name="waldur_core.logging.restore_event_consumer_queues")
def restore_event_consumer_queues() -> None:
    """Recreate missing consumer queues and reconnect consumers left deaf.

    Temporary, for site agents older than 1.0.8-rc.7. When their queue is
    deleted, RabbitMQ cancels their subscription but keeps their connection
    open; they only log the cancellation, never register again, and stay
    subscribed to nothing until restarted. They do reconnect and subscribe when
    their connection drops, so for every registered RabbitMQ consumer this:

    - recreates its queue when it is missing (current type and arguments);
    - when the queue was missing or has no reader, closes the consumer's
      connections in its vhost that are older than ``DEAF_CONNECTION_GRACE``.
      A connection with nothing to read from is deaf; the consumer reconnects
      and subscribes to the queue that now exists.

    Agents from 1.0.8-rc.7 recover by themselves; closing one of their
    connections only makes them reconnect. The broker is read in two requests
    (queues, connections); if either fails nothing is done this run.

    A broker that keeps no statistics (management_agent.disable_metrics_collector,
    on in the official rabbitmq image) lists queues without a reader count and
    no connections at all. Readers cannot be judged then, so missing queues are
    still recreated but no connection is closed.
    """
    rmq_backend = backend.RabbitMQManagementBackend()
    try:
        readers = rmq_backend.list_queue_readers()
        counts_known = None not in readers.values()
        connections = rmq_backend.list_connections() if counts_known else []
    except RabbitMQError as exc:
        logger.warning(
            "Skipping the event consumer queue check: unable to read RabbitMQ: %s",
            exc,
        )
        return
    if not counts_known:
        logger.warning(
            "RabbitMQ reports no queue consumer counts (management statistics "
            "are disabled); recreating missing event consumer queues only, "
            "closing no connections"
        )

    cutoff_ms = (timezone.now() - DEAF_CONNECTION_GRACE).timestamp() * 1000
    old_connections = defaultdict(list)
    for connection in connections:
        connected_at = connection.get("connected_at")
        if connected_at is None or connected_at > cutoff_ms:
            continue
        key = (connection.get("vhost"), connection.get("user"))
        old_connections[key].append(connection["name"])

    consumers = (
        models.EventConsumer.objects.filter(
            delivery=models.EventConsumer.Delivery.RMQ, queue_created=True
        )
        .exclude(rmq_username="")
        .select_related("user")
    )
    recreated = reconnected = 0
    for consumer in consumers.iterator():
        vhost, queue_name = consumer.vhost, consumer.queue_name
        key = (vhost, queue_name)
        if key not in readers:
            logger.warning(
                "Queue %s of event consumer %s is missing in vhost %s; recreating it",
                queue_name,
                consumer.uuid.hex,
                vhost,
            )
            if not rmq_backend.create_queue(
                vhost,
                queue_name,
                arguments=backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
                replace_mismatched=True,
            ):
                logger.error(
                    "Unable to recreate queue %s in vhost %s", queue_name, vhost
                )
                continue
            recreated += 1
        elif readers[key] is None or readers[key]:
            # Unknown, or read: either way not evidence of a deaf connection.
            continue

        for name in old_connections.get((vhost, consumer.rmq_username), []):
            try:
                closed = rmq_backend.close_connection(
                    name,
                    reason=f"Queue {queue_name} has no reader on this connection; "
                    "reconnect",
                )
            except RabbitMQError:
                logger.warning(
                    "Could not close connection '%s' of event consumer %s",
                    name,
                    consumer.uuid.hex,
                )
                continue
            if closed:
                reconnected += 1
                logger.info(
                    "Closed connection '%s' of event consumer %s: its queue %s "
                    "had no reader",
                    name,
                    consumer.uuid.hex,
                    queue_name,
                )

    if recreated or reconnected:
        logger.info(
            "Event consumer queue check: recreated %d queues, closed %d deaf "
            "connections",
            recreated,
            reconnected,
        )


# The idle threshold is never below an hour: 0 or a negative setting would
# otherwise delete a consumer after a single unread sample.
MIN_EPHEMERAL_IDLE_HOURS = 1


def _has_active_credential(user: User) -> bool:
    """An active user holding a live DRF token or a live Personal Access Token."""
    if not user.is_active:
        return False
    if get_active_tokens().filter(user_id=user.pk).exists():
        return True
    return PersonalAccessToken.objects.filter(
        user_id=user.pk, is_active=True, expires_at__gt=timezone.now()
    ).exists()


def _owner_signed_out(consumer: models.EventConsumer) -> bool:
    """Whether the owner can no longer be using this consumer.

    A deactivated owner always counts. Otherwise the owner's credentials only
    tell us something when the consumer runs on them: one registered over OIDC
    gets a DRF token at registration that is never refreshed afterwards, so it
    expires while the user is still active. Such a consumer is judged by its
    queue's readers alone.
    """
    user = consumer.user
    if not user.is_active:
        return True
    if consumer.auth_kind == AUTH_METHOD_OIDC:
        return False
    return not _has_active_credential(user)


def _tear_down_consumer_broker_state(
    rmq_backend: backend.RabbitMQManagementBackend,
    consumer: models.EventConsumer,
) -> bool:
    """Remove the consumer's queue and RabbitMQ user; False if either failed.

    Done before the row is deleted, rather than left to the pre_delete handler,
    which only logs a failure: a row deleted while RabbitMQ is unreachable
    would leave a queue and a user holding permissions on the vhost behind, and
    nothing reclaims the user. A missing queue or user counts as removed.
    """
    if not consumer.queue_created or not consumer.rmq_username:
        return True
    try:
        rmq_backend.delete_queue(consumer.vhost, consumer.queue_name)
    except RabbitMQError:
        return False
    return rmq_backend.delete_rabbitmq_user(consumer.rmq_username)


def _delete_ephemeral_consumer(
    rmq_backend: backend.RabbitMQManagementBackend,
    consumer_id: int,
    user_id: int,
    signed_out: bool = False,
    **conditions,
) -> bool:
    """Delete an ephemeral consumer if it still meets ``conditions``.

    Takes the same per-user lock as registration and re-reads the row, so a tab
    re-registering at this moment (which clears ``unread_since``) either wins
    and keeps its consumer, or registers afresh after the delete. With
    ``signed_out`` the owner's credentials are re-checked under the lock too: a
    user who logged in since the sweep looked keeps the consumer their
    registration just returned.

    The broker state goes first. If RabbitMQ refuses, the row is kept, so the
    next run retries instead of losing track of the queue and the user.
    """
    with transaction.atomic():
        utils.lock_user_registration(user_id)
        consumer = (
            models.EventConsumer.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(pk=consumer_id, ephemeral=True, **conditions)
            .first()
        )
        if consumer is None:
            return False
        if signed_out and not _owner_signed_out(consumer):
            return False
        if not _tear_down_consumer_broker_state(rmq_backend, consumer):
            logger.warning(
                "Keeping ephemeral event consumer %s: RabbitMQ did not remove "
                "its queue or user; the next run retries",
                consumer,
            )
            return False
        # Already torn down: make the pre_delete handler a no-op.
        consumer.queue_created = False
        consumer.rmq_username = ""
        consumer.delete()
    logger.info("Deleted ephemeral event consumer %s", consumer)
    return True


def _sweep_ephemeral_consumer(
    rmq_backend: backend.RabbitMQManagementBackend,
    consumer: models.EventConsumer,
    readers: dict[tuple[str, str], int | None],
    now,
    cutoff,
) -> bool:
    if _owner_signed_out(consumer):
        return _delete_ephemeral_consumer(
            rmq_backend, consumer.pk, consumer.user_id, signed_out=True
        )
    key = (consumer.vhost, consumer.queue_name)
    if key in readers and readers[key] is None:
        # The broker keeps no statistics: whether the queue is read is unknown,
        # so the idle clock neither starts nor runs out.
        return False
    if (readers.get(key) or 0) > 0:
        if consumer.unread_since is not None:
            models.EventConsumer.objects.filter(pk=consumer.pk).update(
                unread_since=None
            )
        return False
    if consumer.unread_since is None:
        # Conditional, so a re-registration that just cleared the clock is not
        # overwritten by a stale read.
        models.EventConsumer.objects.filter(
            pk=consumer.pk, unread_since__isnull=True
        ).update(unread_since=now)
        return False
    if consumer.unread_since <= cutoff:
        return _delete_ephemeral_consumer(
            rmq_backend, consumer.pk, consumer.user_id, unread_since__lte=cutoff
        )
    return False


@shared_task(name="waldur_core.logging.delete_idle_ephemeral_event_consumers")
def delete_idle_ephemeral_event_consumers() -> None:
    """Delete ephemeral (browser) event consumers nobody reads any more.

    The realtime UI registers an ephemeral consumer per tab and deletes it on
    explicit logout. A tab that is closed, or whose session simply ends, leaves
    the consumer behind, and its queue keeps receiving every event for its
    bindings. The owner's DRF token usually stays valid after a tab closes, so
    the token-based sweeps do not catch this case.

    - Owner deactivated, or without an active DRF token or PAT (OIDC-registered
      consumers excepted, see ``_owner_signed_out``): deleted at once.
    - Queue with a reader: ``unread_since`` is cleared.
    - Queue without a reader, or missing: ``unread_since`` is stamped on the
      first run that sees it, and the consumer is deleted once that is older
      than ``EVENT_CONSUMER_EPHEMERAL_IDLE_HOURS`` (at least one hour).

    Readers are sampled once per run (hourly), so a consumer goes up to an hour
    past the threshold before it is deleted. The whole broker is read in one
    request first; if that fails, nothing is deleted this run: an unreadable
    broker is not evidence of an unread queue, and a row must not be deleted
    while its queue and RabbitMQ user cannot be removed.

    A broker that keeps no statistics (management_agent.disable_metrics_collector,
    on in the official rabbitmq image) lists queues without a reader count. An
    existing queue is then neither stamped nor deleted as unread; signed-out
    owners and missing queues are still handled.
    """
    now = timezone.now()
    idle_hours = max(
        MIN_EPHEMERAL_IDLE_HOURS, config.EVENT_CONSUMER_EPHEMERAL_IDLE_HOURS
    )
    cutoff = now - timedelta(hours=idle_hours)
    rmq_backend = backend.RabbitMQManagementBackend()

    try:
        readers = rmq_backend.list_queue_readers()
    except RabbitMQError as exc:
        logger.warning(
            "Skipping the ephemeral event consumer sweep: unable to list "
            "RabbitMQ queues: %s",
            exc,
        )
        return
    if None in readers.values():
        logger.warning(
            "RabbitMQ reports no queue consumer counts (management statistics "
            "are disabled); ephemeral event consumers whose queue exists are "
            "not judged idle this run"
        )

    candidates = (
        models.EventConsumer.objects.filter(
            ephemeral=True,
            delivery=models.EventConsumer.Delivery.RMQ,
            agent_identity__isnull=True,
        )
        .select_related("user")
        .order_by("pk")
    )
    deleted = 0
    # Client-side chunks: RabbitMQ calls and writes happen between fetches,
    # which a server-side cursor would not survive behind a pooler.
    for consumer in core_utils.chunked_queryset(candidates):
        try:
            deleted += _sweep_ephemeral_consumer(
                rmq_backend, consumer, readers, now, cutoff
            )
        except Exception:
            # One bad row must not stop the sweep for everyone after it.
            logger.exception("Failed to sweep ephemeral event consumer %s", consumer)

    if deleted:
        logger.info("Deleted %d ephemeral event consumers", deleted)


@shared_task(name="waldur_core.logging.log_user_data_access")
def log_user_data_access(
    target_user_uuid: str,
    accessor_uuid: str,
    accessor_type: str,
    accessed_fields: list[str],
    ip_address: str | None = None,
    context: dict | None = None,
) -> dict:
    """
    Asynchronously log user data access event.

    Args:
        target_user_uuid: UUID of the user whose data was accessed
        accessor_uuid: UUID of the user who accessed the data
        accessor_type: Type of accessor (staff, support, organization_member, self)
        accessed_fields: List of field names that were accessed
        ip_address: IP address of the accessor (optional)
        context: Additional context dict (endpoint, offering UUID, etc.)

    Returns:
        dict with log entry UUID or error message
    """
    # Check if logging is enabled
    if not config.USER_DATA_ACCESS_LOGGING_ENABLED:
        return {"status": "skipped", "reason": "logging_disabled"}

    # Skip self-access if configured
    if (
        target_user_uuid == accessor_uuid
        and not config.USER_DATA_ACCESS_LOG_SELF_ACCESS
    ):
        return {"status": "skipped", "reason": "self_access_not_logged"}

    try:
        target_user = User.objects.get(uuid=target_user_uuid)
        accessor = User.objects.get(uuid=accessor_uuid)

        log_entry = UserDataAccessLog.objects.create(
            target_user=target_user,
            accessor=accessor,
            accessor_type=accessor_type,
            accessed_fields=accessed_fields,
            ip_address=ip_address,
            context=context or {},
        )

        logger.debug(
            "Logged user data access: %s accessed %s data",
            accessor.username,
            target_user.username,
        )

        return {"status": "logged", "log_uuid": str(log_entry.uuid)}

    except User.DoesNotExist as e:
        logger.warning("User not found for data access log: %s", e)
        return {"status": "error", "reason": "user_not_found"}
    except Exception as e:
        logger.exception("Error logging user data access: %s", e)
        return {"status": "error", "reason": str(e)}


@shared_task(name="waldur_core.logging.cleanup_user_data_access_logs")
def cleanup_user_data_access_logs() -> dict:
    """
    Clean up old user data access logs based on retention period.

    Returns:
        dict with count of deleted records
    """
    retention_days = config.USER_DATA_ACCESS_LOG_RETENTION_DAYS
    if not retention_days or retention_days <= 0:
        # 0 (or a negative value) keeps the logs; it never means "delete all".
        return {"deleted_count": 0, "retention_days": retention_days}
    cutoff_date = timezone.now() - timedelta(days=retention_days)

    deleted_count, _ = UserDataAccessLog.objects.filter(
        timestamp__lt=cutoff_date
    ).delete()

    logger.info(
        "Deleted %d user data access logs older than %d days",
        deleted_count,
        retention_days,
    )

    return {"deleted_count": deleted_count, "retention_days": retention_days}


# Events deleted per transaction by delete_expired_events, so that each batch
# holds its row locks only briefly.
EVENT_RETENTION_BATCH_SIZE = 5000

# Seconds one run of delete_expired_events spends deleting before it hands the
# rest to a fresh task. Well below CELERY_TASK_SOFT_TIME_LIMIT (1200), so a run
# on a large table stops between batches instead of being cut off inside one.
EVENT_RETENTION_TIME_BUDGET = 600


@shared_task(name="waldur_core.logging.delete_expired_events")
def delete_expired_events(batch_size: int = EVENT_RETENTION_BATCH_SIZE) -> int:
    """Delete events older than EVENT_RETENTION_DAYS, with their feed entries.

    WALDUR_CORE["EVENT_RETENTION_DAYS"] is a deployment setting, not a runtime
    one; 0 (the default) keeps events forever. Events are deleted oldest first
    in batches, each in its own transaction, so the first run on a large table
    neither holds one long transaction nor locks the table. Feed rows go with
    their event through the cascade.

    A run stops after EVENT_RETENTION_TIME_BUDGET seconds, or when the soft
    time limit interrupts it, and queues a fresh run for the rest. Overlapping
    runs (a manual one, or a queued one meeting the next beat) skip the rows
    another run has locked rather than wait for them.

    Returns the number of events this run deleted.
    """
    retention_days = settings.WALDUR_CORE["EVENT_RETENTION_DAYS"]
    if not retention_days or retention_days < 0:
        logger.debug(
            "EVENT_RETENTION_DAYS is %s, skipping event cleanup", retention_days
        )
        return 0

    try:
        cutoff = timezone.now() - timedelta(days=retention_days)
    except OverflowError:
        # The period reaches past year 1, so no event is old enough.
        logger.warning(
            "EVENT_RETENTION_DAYS is %s, which is too long to compute a cutoff "
            "date; no events are deleted.",
            retention_days,
        )
        return 0

    expired = Event.objects.filter(created__lt=cutoff).order_by("created", "id")
    deadline = time.monotonic() + EVENT_RETENTION_TIME_BUDGET
    deleted = 0
    finished = False
    try:
        while True:
            with transaction.atomic():
                batch = list(
                    expired.select_for_update(skip_locked=True).values_list(
                        "id", flat=True
                    )[:batch_size]
                )
                if not batch:
                    finished = True
                    break
                # Feed is the only relation to Event and neither model has
                # delete signal receivers, so the cascade needs the ids alone:
                # .only("id") keeps the message and context columns unread.
                _, counts = Event.objects.filter(id__in=batch).only("id").delete()
            deleted += counts.get(Event._meta.label, 0)
            if time.monotonic() >= deadline:
                break
    except SoftTimeLimitExceeded:
        # The batch in flight was rolled back; the ones before it are
        # committed and counted.
        logger.warning(
            "Event cleanup reached the soft time limit after deleting %d events.",
            deleted,
        )

    logger.info(
        "Deleted %d events created before %s (EVENT_RETENTION_DAYS is %s)%s.",
        deleted,
        cutoff.isoformat(),
        retention_days,
        "" if finished else "; more remain",
    )
    if not finished:
        if deleted:
            delete_expired_events.delay(batch_size)
        else:
            # Not one batch fit in the run; queueing another would only repeat
            # it. The next scheduled run tries again.
            logger.error(
                "Event cleanup made no progress before it was stopped; "
                "leaving the rest to the next scheduled run."
            )
    return deleted


# Notification records deleted per transaction by
# delete_expired_notification_deliveries.
NOTIFICATION_RETENTION_BATCH_SIZE = 5000


@shared_task(name="waldur_core.logging.delete_expired_notification_deliveries")
def delete_expired_notification_deliveries(
    batch_size: int = NOTIFICATION_RETENTION_BATCH_SIZE,
) -> int:
    """Delete per-recipient notification records older than
    NOTIFICATION_DELIVERY_RETENTION_DAYS.

    WALDUR_CORE["NOTIFICATION_DELIVERY_RETENTION_DAYS"] is a deployment
    setting, not a runtime one; 0 keeps the records forever. Rows are deleted
    oldest first in batches, each in its own transaction, skipping rows
    another run holds. A deleted user's records go with the user.

    Returns the number of records deleted.
    """
    retention_days = settings.WALDUR_CORE["NOTIFICATION_DELIVERY_RETENTION_DAYS"]
    if not retention_days or retention_days < 0:
        logger.debug(
            "NOTIFICATION_DELIVERY_RETENTION_DAYS is %s, skipping cleanup",
            retention_days,
        )
        return 0

    try:
        cutoff = timezone.now() - timedelta(days=retention_days)
    except OverflowError:
        logger.warning(
            "NOTIFICATION_DELIVERY_RETENTION_DAYS is %s, which is too long to "
            "compute a cutoff date; no notification records are deleted.",
            retention_days,
        )
        return 0

    expired = models.NotificationDelivery.objects.filter(created__lt=cutoff).order_by(
        "created", "id"
    )
    deleted = 0
    while True:
        with transaction.atomic():
            batch = list(
                expired.select_for_update(skip_locked=True).values_list(
                    "id", flat=True
                )[:batch_size]
            )
            if not batch:
                break
            count, _ = models.NotificationDelivery.objects.filter(id__in=batch).delete()
        deleted += count

    logger.info(
        "Deleted %d notification records created before %s "
        "(NOTIFICATION_DELIVERY_RETENTION_DAYS is %s).",
        deleted,
        cutoff.isoformat(),
        retention_days,
    )
    return deleted


@shared_task(name="waldur_core.logging.delete_dangling_event_subscriptions")
def delete_dangling_event_subscriptions() -> None:
    event_subscriptions = models.EventSubscription.objects.all()
    rmq_backend = backend.RabbitMQManagementBackend()
    for event_subscription in event_subscriptions:
        try:
            rmq_username = event_subscription.uuid.hex
            rmq_user_info = rmq_backend.get_user(rmq_username)
        except Exception as exc:
            logger.exception("Unable to get user info from RabbitMQ, reason: %s", exc)
            continue
        if rmq_user_info is None:
            logger.info("Deleting event subscription %s", event_subscription.uuid)
            event_subscription.delete()
            continue


@shared_task(name="waldur_core.logging.cleanup_system_logs")
def cleanup_system_logs():
    """
    Enforce row count limit per source (across all instances).

    Keeps newest logs, deletes oldest when count exceeds the configured limit.
    Runs periodically to maintain log volume within limits.
    """
    if not config.SYSTEM_LOG_ENABLED:
        return

    max_rows = config.SYSTEM_LOG_MAX_ROWS_PER_SOURCE

    for source in models.SystemLog.SourceChoices.values:
        total_count = models.SystemLog.objects.filter(source=source).count()
        delete_count = total_count - max_rows

        if delete_count > 0:
            # Find the cutoff: the created timestamp of the Nth oldest row to keep
            cutoff_row = (
                models.SystemLog.objects.filter(source=source)
                .order_by("-created")
                .values_list("created", flat=True)[max_rows : max_rows + 1]
            )
            if cutoff_row:
                deleted, _ = models.SystemLog.objects.filter(
                    source=source, created__lte=cutoff_row[0]
                ).delete()
                logger.info(
                    "Cleaned up %d system log entries for source %s (had %d rows, limit %d)",
                    deleted,
                    source,
                    total_count,
                    max_rows,
                )
