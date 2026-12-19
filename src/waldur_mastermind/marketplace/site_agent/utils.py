import json
import logging

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.logging import event_dispatch
from waldur_core.logging import models as logging_models
from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging.enums import ObservableObjectType
from waldur_core.permissions import utils as permission_utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
)
from waldur_mastermind.marketplace.api_keys import models as api_keys_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    USAGE_REPORTING_AGENT_MARK,
    ResourceApiKeyActions,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import queries

logger = logging.getLogger(__name__)


def is_site_agent_request(request) -> bool:
    return "waldur-site-agent" in core_utils.get_user_agent(request)


def refresh_integration_agent_status(request, agent_type, offering=None):
    """Record a site-agent request against one integration row.

    Listing resources is how several modes talk to Waldur. Only the report
    agent's User-Agent may refresh usage reporting. A membership-sync or
    event-agent list would otherwise make that row look freshly reported.

    A list names its offering in ``offering_uuid``. A retrieve has no such
    parameter and passes the offering of the object it returns instead, which
    is how the event agent reaches Waldur: it fetches the order or resource
    each event is about.
    """
    if not is_site_agent_request(request):
        return
    if (
        agent_type == site_agent_models.IntegrationStatus.AgentTypes.USAGE_REPORTING
        and USAGE_REPORTING_AGENT_MARK not in core_utils.get_user_agent(request)
    ):
        return

    if offering is None:
        offering_uuid = request.query_params.get("offering_uuid")
        if offering_uuid is None:
            # A list scoped by project or by resource names no offering, so
            # there is no integration row to attribute it to.
            logger.debug(
                "Site agent request names no offering, skipping %s integration "
                "status update",
                agent_type,
            )
            return

        offering = catalog_models.Offering.objects.filter(uuid=offering_uuid).first()

        if offering is None:
            logger.warning(
                "Offering with UUID %s doesn't exist, skipping integration status update",
                offering_uuid,
            )
            return

    # The site agent's own token carries OFFERING.MANAGE_AGENT rather than
    # OFFERING.UPDATE, bound to the offering on the way to either scope.
    if not (
        catalog_utils.can_update_offering_in_any_scope(request, offering)
        or permission_utils.has_permission_on_any_source(
            request,
            PermissionEnum.MANAGE_OFFERING_AGENT,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        )
    ):
        logger.warning(
            "User %s lacks UPDATE_OFFERING and MANAGE_AGENT permission on "
            "offering %s (%s); "
            "skipping %s integration status update",
            getattr(request.user, "username", request.user),
            offering.name,
            offering.uuid.hex,
            agent_type,
        )
        return

    integration_status, _ = site_agent_models.IntegrationStatus.objects.get_or_create(
        offering=offering,
        agent_type=agent_type,
    )
    integration_status.set_last_request_timestamp()
    integration_status.set_backend_active()
    integration_status.service_name = request.headers.get("User-Agent", "")
    integration_status.save()


def _identity_manager_matches_offering_user(
    subscriber: User,
    message_payload: dict,
) -> bool:
    """Check if an identity manager should receive this OFFERING_USER event.

    Returns True when the subscriber is an identity manager whose managed_isds
    overlap with the offering user's linked user's active_isds.

    NOTE (WAL-10115): this access rule exists ONLY on the legacy path. The
    unified EventConsumer path authorizes bindings via UserRole on the scope
    chain, which an identity manager does not hold — so they currently cannot
    migrate, and deleting the legacy block (WAL-10111) would cut their
    OFFERING_USER delivery with no route forward. WAL-10111 must not land
    before WAL-10115.
    """
    if not subscriber.is_identity_manager:
        return False

    managed_isds = subscriber.managed_isds or []
    if not managed_isds:
        return False

    target_user_uuid = message_payload.get("user_uuid")
    if not target_user_uuid:
        return False

    target_user = User.objects.filter(uuid=target_user_uuid).first()
    if not target_user:
        return False

    active_isds = target_user.active_isds or []
    return bool(set(managed_isds) & set(active_isds))


def _enrich_order_payload(payload: dict) -> dict:
    """Add full order context to reduce agent API lookups."""
    order_uuid = payload.get("order_uuid")
    if not order_uuid:
        return payload
    try:
        order = orders_models.Order.objects.select_related(
            "resource", "resource__offering", "resource__plan", "project"
        ).get(uuid=order_uuid)
    except orders_models.Order.DoesNotExist:
        return payload
    payload["order_type"] = order.get_type_display()
    payload["resource_uuid"] = order.resource.uuid.hex
    payload["resource_backend_id"] = order.resource.backend_id
    payload["resource_name"] = order.resource.name
    payload["project_uuid"] = order.project.uuid.hex
    payload["project_name"] = order.project.name
    payload["attributes"] = order.safe_attributes
    payload["limits"] = order.resource.limits or {}
    if order.resource.plan:
        payload["plan_uuid"] = order.resource.plan.uuid.hex
    return payload


def _enrich_resource_payload(payload: dict) -> dict:
    """Add project + resource context to resource update messages."""
    resource_uuid = payload.get("resource_uuid")
    if not resource_uuid:
        return payload
    try:
        resource = resources_models.Resource.objects.select_related("project").get(
            uuid=resource_uuid
        )
    except resources_models.Resource.DoesNotExist:
        return payload
    payload["resource_name"] = resource.name
    payload["resource_state"] = resource.get_state_display()
    payload["project_uuid"] = resource.project.uuid.hex
    payload["project_name"] = resource.project.name
    payload["limits"] = resource.limits or {}
    return payload


def _enrich_user_role_payload(payload: dict) -> dict:
    """Add user profile basics to reduce user detail lookups."""
    user_uuid = payload.get("user_uuid")
    if not user_uuid:
        return payload
    try:
        # all_objects, not objects: User.objects is UserActiveManager and hides
        # inactive users. Offboarding typically deactivates the user and revokes
        # their roles together, so filtering them out would strip the email and
        # full name from exactly the role_revoked event a backend needs in order
        # to deprovision the account.
        user = User.all_objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        return payload
    payload["user_email"] = user.email
    payload["user_full_name"] = user.full_name
    return payload


AGENT_PAYLOAD_ENRICHERS = {
    ObservableObjectType.ORDER: _enrich_order_payload,
    ObservableObjectType.RESOURCE: _enrich_resource_payload,
    ObservableObjectType.USER_ROLE: _enrich_user_role_payload,
}


def _resolve_event_project(message_payload):
    """The consumer-side project this event concerns, if the payload names one.

    Note (deliberate divergence from the legacy consumer-access rule): the
    legacy path only resolved a customer when the project still had a
    NON-terminated resource on the offering. Deriving the project straight from
    the order/resource is simpler and more accurate — it means a project-bound
    consumer also hears about its LAST resource being terminated, which the
    legacy narrowing dropped. See docs/design/pubsub-architecture.md.
    """
    project_uuid = message_payload.get("project_uuid")
    if project_uuid:
        return structure_models.Project.objects.filter(uuid=project_uuid).first()

    order_uuid = message_payload.get("order_uuid")
    if order_uuid:
        order = (
            orders_models.Order.objects.filter(uuid=order_uuid)
            .select_related("project")
            .first()
        )
        return order.project if order else None

    resource_uuid = message_payload.get("resource_uuid")
    if resource_uuid:
        resource = (
            resources_models.Resource.objects.filter(uuid=resource_uuid)
            .select_related("project")
            .first()
        )
        return resource.project if resource else None

    return None


def _resolve_event_scope_keys(offering, message_payload, affected_object):
    """(content_type_id, object_id) pairs this event belongs to.

    Always the offering's own chain — offering, its project, that project's
    customer, the offering's customer — which is exactly what
    ``OfferingQuerySet.filter_for_user`` ORs over, so a consumer bound anywhere
    in that chain matches. Plus the consumer-side project (and its customer)
    when the payload identifies one.
    """
    keys = set(permission_utils.scope_keys_for(offering))
    project = _resolve_event_project(message_payload)
    if project is not None:
        keys.update(permission_utils.scope_keys_for(project))
    return list(keys)


# Event types where consumer access is determined by payload content.
# Scoped via order_uuid → order.project.customer
_CONSUMER_ORDER_EVENTS = {ObservableObjectType.ORDER}

# Scoped via resource_uuid → resource.project.customer
_CONSUMER_RESOURCE_EVENTS = {
    ObservableObjectType.RESOURCE,
    ObservableObjectType.RESOURCE_PERIODIC_LIMITS,
    ObservableObjectType.RESOURCE_API_KEY_ROTATION,
    ObservableObjectType.RESOURCE_END_DATE_CHANGE_REQUEST,
}

# Scoped via project_uuid in payload
_CONSUMER_PROJECT_SCOPED_EVENTS = {
    ObservableObjectType.USER_ROLE,
    ObservableObjectType.SERVICE_ACCOUNT,
    ObservableObjectType.COURSE_ACCOUNT,
}


def _resolve_event_consumer_customer(
    offering: catalog_models.Offering,
    message_payload: dict,
    affected_object: ObservableObjectType,
) -> structure_models.Customer | None:
    """Resolve which consumer customer an event belongs to.

    Returns the customer that owns the project associated with the event,
    or None if the event type is not consumer-visible or cannot be resolved.
    Only resources with non-terminated state on the given offering are considered.
    """
    project = None

    # Projects with active (non-terminated) resources on this offering
    active_project_ids = (
        resources_models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project_id", flat=True)
    )

    if affected_object in _CONSUMER_ORDER_EVENTS:
        order_uuid = message_payload.get("order_uuid")
        if order_uuid:
            order = (
                orders_models.Order.objects.filter(uuid=order_uuid)
                .select_related("project__customer")
                .first()
            )
            if order and order.project_id in set(active_project_ids):
                project = order.project
    elif affected_object in _CONSUMER_RESOURCE_EVENTS:
        resource_uuid = message_payload.get("resource_uuid")
        if resource_uuid:
            resource = (
                resources_models.Resource.objects.filter(
                    uuid=resource_uuid,
                    offering=offering,
                    project_id__in=active_project_ids,
                )
                .select_related("project__customer")
                .first()
            )
            if resource:
                project = resource.project
    elif affected_object in _CONSUMER_PROJECT_SCOPED_EVENTS:
        event_project_uuid = message_payload.get("project_uuid")
        if event_project_uuid:
            project = (
                structure_models.Project.objects.filter(
                    uuid=event_project_uuid,
                    id__in=active_project_ids,
                )
                .select_related("customer")
                .first()
            )
    elif affected_object == ObservableObjectType.OFFERING_USER:
        offering_user_uuid = message_payload.get("user_uuid")
        if offering_user_uuid:
            project_ct = ContentType.objects.get_for_model(structure_models.Project)
            role = UserRole.objects.filter(
                content_type=project_ct,
                object_id__in=active_project_ids,
                user__uuid=offering_user_uuid,
                is_active=True,
            ).first()
            if role:
                project = (
                    structure_models.Project.objects.filter(id=role.object_id)
                    .select_related("customer")
                    .first()
                )

    if project:
        return project.customer
    return None


def prepare_provider_account_messages(
    account,
    message_payload: dict,
) -> list[dict[str, str]]:
    """Build ``service_provider_account`` messages for one provider account.

    The sibling of :func:`prepare_messages` for events that have no offering.
    A provider account belongs to the provider, not to any one of its offerings,
    so the event is anchored on the provider's **customer** -- which is the key
    ``get_scope_ancestors`` already yields for every offering of that provider,
    so a consumer bound there receives both this and the per-offering events.

    The legacy per-offering subscription path does not apply: its queue name is
    built from an offering uuid, and this event has none.
    """
    customer = account.service_provider.customer
    scope_keys = permission_utils.scope_keys_for(customer)

    def _build_payload():
        payload = dict(message_payload)
        payload["service_provider_uuid"] = account.service_provider.uuid.hex
        payload["customer_uuid"] = customer.uuid.hex
        payload["object_type"] = ObservableObjectType.SERVICE_PROVIDER_ACCOUNT.value
        return payload

    dispatch_result = event_dispatch.build_messages(
        scope_keys,
        _build_payload,
        ObservableObjectType.SERVICE_PROVIDER_ACCOUNT,
        include_global=True,
    )
    return dispatch_result.messages


def _agent_covered_user_ids(
    offering: catalog_models.Offering, consumer_ids
) -> set[int]:
    """Owners of delivered consumers that belong to this offering's site agent.

    A legacy subscription is skipped only when the same client already got the
    event on the unified path, i.e. a site agent of this offering upgraded to
    ``register_queue``. Any other consumer of the same user — the realtime UI of
    a browser logged in as the agent's service user, an IdM sync, a global
    staff consumer, or an agent of another offering — is a different client,
    and suppressing on it would leave the legacy queue silently empty.
    """
    if not consumer_ids:
        return set()
    return set(
        logging_models.EventConsumer.objects.filter(
            id__in=consumer_ids, agent_identity__offering=offering
        ).values_list("user_id", flat=True)
    )


def stamp_glauth_integration_status(offering, request):
    """Mark this offering's GLAUTH_SYNC integration as active and timestamped."""
    integration_status, _ = site_agent_models.IntegrationStatus.objects.get_or_create(
        offering=offering,
        agent_type=site_agent_models.IntegrationStatus.AgentTypes.GLAUTH_SYNC,
    )
    integration_status.set_last_request_timestamp()
    integration_status.service_name = request.headers.get("User-Agent", "")
    integration_status.set_backend_active()
    integration_status.save()


def prepare_messages(
    offering: catalog_models.Offering,
    message_payload: dict,
    affected_object: ObservableObjectType,
) -> list[dict[str, str]]:
    """Helper function to prepare event messages for marketplace events.

    Generates event messages for users who have subscribed to events related to marketplace
    offerings they have access to. Each message includes a vhost, topic and payload.

    For OFFERING_USER events, identity managers whose managed_isds overlap with
    the linked user's active_isds also receive the event, even without direct
    offering access.

    Args:
        offering: Marketplace offering instance to generate messages for
        message_payload: Dictionary containing event-specific data to be included in the message
        affected_object: Type of event for the topic name (e.g. "order" or "user_role")

    Returns:
        List of dictionaries, each containing:
            - vhost: User UUID hex string
            - topic: Topic string in format "subscription/{sub_uuid}/offering/{offering_uuid}/{affected_object}"
            - payload: JSON string containing the input payload plus offering_uuid

    Example:
        >>> messages = prepare_messages(
        ...     offering=some_offering,
        ...     payload={"order_uuid": "123"},
        ...     affected_object=ObservableObjectType.ORDER
        ... )
        >>> messages[0]
        {
            'vhost': 'user-uuid-hex',
            'topic': 'subscription/sub-uuid/offering/off-uuid/order',
            'payload': '{"order_uuid": "123", "offering_uuid": "off-uuid"}'
        }
    """

    logger.debug(
        "Preparing messages for event %s, offering %s",
        affected_object.value,
        offering,
    )
    messages_to_send = []

    # Cheap no-op short-circuit. prepare_messages fires on essentially every
    # marketplace signal across every tenant; on an install (or object type) with
    # nothing listening on EITHER path, skip the several-query scope-key
    # resolution below and return immediately. Two indexed EXISTS replace ~5-7
    # queries when idle. deliverable_q() is the dispatcher's own candidate
    # filter (a provisioned queue or a webhook URL), so one EXISTS covers every
    # unified consumer on either transport.
    legacy_subscriptions = logging_models.EventSubscription.objects.filter(
        observable_objects__contains=[{"object_type": affected_object.value}]
    )
    has_unified_consumer = logging_models.EventConsumer.objects.filter(
        event_dispatch.deliverable_q()
    ).exists()
    if not has_unified_consumer and not legacy_subscriptions.exists():
        return messages_to_send

    # --- Unified consumer queues (scope bindings / dispatch) ---
    # Resolved FIRST because the legacy loop below must skip any user already
    # covered here (no double-delivery). Marketplace resolves the event's
    # scope-keys; waldur_core matches them against the indexed bindings and
    # re-authorizes each recipient — core stays free of marketplace imports.
    scope_keys = _resolve_event_scope_keys(offering, message_payload, affected_object)

    def _build_consumer_payload():
        payload = dict(message_payload)
        payload["offering_uuid"] = offering.uuid.hex
        payload["object_type"] = affected_object.value
        enricher = AGENT_PAYLOAD_ENRICHERS.get(affected_object)
        return enricher(payload) if enricher else payload

    # Global (bindingless, staff/support) consumers receive marketplace events
    # through this path too — an empty scope means "everything", so an IdM/IGA
    # sync account gets orders, resources, offering users, etc. USER_ROLE is the
    # single exception: it is a user-centric event the CORE dispatcher already
    # delivers to globals on the role_granted/revoked signal, and this path emits
    # USER_ROLE only on a manual project re-sync — so including globals here as
    # well would deliver it to them twice. Core owns USER_ROLE for globals; this
    # path owns the marketplace object types for them. (All other marketplace
    # types are emitted ONLY here, so a global receives each exactly once.)
    dispatch_result = event_dispatch.build_messages(
        scope_keys,
        _build_consumer_payload,
        affected_object,
        include_global=affected_object != ObservableObjectType.USER_ROLE,
    )
    messages_to_send.extend(dispatch_result.messages)

    # --- Legacy: per-offering subscription queues (DEPRECATED) ---
    # Superseded by the unified EventConsumer path above; left untouched so
    # existing consumers keep working. A user whose site agent for THIS offering
    # already got the event on its unified queue is skipped below (no
    # double-delivery). Delete this whole block, and the suppression it needs,
    # when the legacy path is retired — WAL-10111.
    event_subscriptions = legacy_subscriptions  # queryset built for the short-circuit
    has_legacy_subscriptions = event_subscriptions.exists()

    # Resolve the event's target customer for consumer access checks.
    # Computed once (outside the loop) since it depends only on the payload,
    # not the subscribing user. Skipped when there are no legacy subscriptions.
    event_consumer_customer = (
        _resolve_event_consumer_customer(offering, message_payload, affected_object)
        if has_legacy_subscriptions
        else None
    )
    agent_covered_user_ids = (
        _agent_covered_user_ids(offering, dispatch_result.consumer_ids)
        if has_legacy_subscriptions
        else set()
    )

    for event_subscription in event_subscriptions:
        user = event_subscription.user
        if user.id in agent_covered_user_ids:
            # This offering's site agent moved to its unified queue.
            continue
        logger.info("Processing subscription for user %s", user)

        # Check if user has access to offering
        linked_offerings = catalog_models.Offering.objects.all().filter_for_user(user)
        if not linked_offerings.filter(id=offering.id).exists():
            # Consumer access: the event's target customer must be one of
            # the user's connected customers.
            # get_connected_customers returns a flat QuerySet of customer IDs.
            has_consumer_access = (
                event_consumer_customer is not None
                and event_consumer_customer.id in set(get_connected_customers(user))
            )
            if not has_consumer_access:
                # Identity managers can receive OFFERING_USER events for users
                # whose active_isds overlap with the manager's managed_isds.
                if not (
                    affected_object == ObservableObjectType.OFFERING_USER
                    and _identity_manager_matches_offering_user(user, message_payload)
                ):
                    logger.debug(
                        "The user %s does not have access to the offering %s",
                        user,
                        offering,
                    )
                    continue

        # Check if queue is registered (receiver must request queue creation first)
        queue_exists = logging_models.EventSubscriptionQueue.objects.filter(
            event_subscription=event_subscription,
            offering_uuid=offering.uuid,
            object_type=affected_object.value,
        ).exists()

        if not queue_exists:
            logger.debug(
                "Queue not registered for subscription %s, offering %s, type %s. Skipping.",
                event_subscription.uuid.hex,
                offering.uuid.hex,
                affected_object.value,
            )
            continue

        topic_name = f"subscription/{event_subscription.uuid.hex}/offering/{offering.uuid.hex}/{affected_object.value}"
        message_payload["offering_uuid"] = offering.uuid.hex
        message_payload_str = json.dumps(message_payload)
        vhost_name = user.uuid.hex
        messages_to_send.append(
            {"vhost": vhost_name, "topic": topic_name, "payload": message_payload_str}
        )

    return messages_to_send


def publish_offering_resources_sync_request(
    offering: catalog_models.Offering, user
) -> bool:
    """
    Send a message to RabbitMQ requesting a full reconciliation of all offering
    resources by the connected site agents (e.g. to restore backend accounts
    after the provider backend has lost state).

    Returns True if a site agent of the offering receives the request:
    other consumers get it too, but none acts on it.
    """
    logger.info(
        "Requesting synchronization of all resources for offering %s by user %s",
        offering,
        user,
    )

    if not queries.reaches_agent(
        offering, ObservableObjectType.OFFERING_RESOURCES_SYNC
    ):
        return False
    payload = {
        "requested_by_user_uuid": user.uuid.hex,
    }
    messages = prepare_messages(
        offering,
        payload,
        ObservableObjectType.OFFERING_RESOURCES_SYNC,
    )
    if not messages:
        return False
    logging_tasks.publish_messages.delay(messages)
    return True


def _log_api_key_command(api_key: api_keys_models.ResourceApiKey, action: str) -> None:
    """Log a key command with the identifiers useful for support triage."""
    resource = api_key.resource
    project = resource.project
    customer = project.customer
    logger.info(
        "API key %s requested for key %s of resource %s (%s), "
        "project %s (%s), organization %s (%s)",
        action,
        api_key.uuid.hex,
        resource.name,
        resource.uuid.hex,
        project.name,
        project.uuid.hex,
        customer.name,
        customer.uuid.hex,
    )


def publish_api_key_event(
    api_key: api_keys_models.ResourceApiKey, action: str, settings: dict | None = None
) -> bool:
    """Ask connected site agents to carry out a command on a resource API key.

    The agent owns key generation: this only sends a slim command (no key
    material). The agent performs the backend change and reports back via the
    provider endpoints. ``settings``, when given, are the key's limits and
    model allowlist that the command carries; which commands carry them, and
    what they hold, is the API keys module's to say
    (``api_keys.agent.command_settings``). Returns True if at least one agent
    subscription received the command.
    """
    if action not in ResourceApiKeyActions.VALUES:
        raise ValueError(f"Unknown API key action: {action}")
    resource = api_key.resource
    _log_api_key_command(api_key, action)
    payload = {
        "resource_uuid": resource.uuid.hex,
        "resource_backend_id": resource.backend_id,
        "api_key_uuid": api_key.uuid.hex,
        "client_id": api_key.client_id,
        "action": action,
    }
    if settings is not None:
        payload.update(settings)
    # The observable type predates the other commands; agents subscribe to it by
    # name, so it keeps its rotation-era name.
    messages = prepare_messages(
        resource.offering,
        payload,
        ObservableObjectType.RESOURCE_API_KEY_ROTATION,
    )
    if not messages:
        return False
    transaction.on_commit(lambda: logging_tasks.publish_messages.delay(messages))
    return True


def publish_backend_resource_request(request: site_agent_models.BackendResourceRequest):
    """
    Send a message to RabbitMQ requesting a list of resources for the offering.
    """
    logger.info(
        "Requesting a list of backend resources for offering %s via RabbitMQ",
        request.offering,
    )

    payload = {
        "backend_resource_request_uuid": request.uuid.hex,
    }
    messages = prepare_messages(
        request.offering,
        payload,
        ObservableObjectType.IMPORTABLE_RESOURCES,
    )
    if messages:
        logging_tasks.publish_messages.delay(messages)
