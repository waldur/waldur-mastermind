import logging
from functools import partial

from django.db import transaction

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging.enums import ObservableObjectType
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.resources.models import (
    Resource,
    ResourceEndDateChangeRequest,
)
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

logger = logging.getLogger(__name__)

AgentTypes = site_agent_models.IntegrationStatus.AgentTypes

# The integrations a request to each polled endpoint stands for. Listing
# resources is how several agent modes talk to Waldur; a retrieve is how the
# event agent fetches the order or resource an event is about.
POLLED_AGENT_TYPES = {
    ("orders", "list"): (AgentTypes.ORDER_PROCESSING, AgentTypes.EVENT_PROCESSING),
    ("orders", "retrieve"): (
        AgentTypes.ORDER_PROCESSING,
        AgentTypes.EVENT_PROCESSING,
    ),
    ("resources", "list"): (
        AgentTypes.USAGE_REPORTING,
        AgentTypes.RESOURCE_SYNC,
        AgentTypes.EVENT_PROCESSING,
    ),
    ("resources", "retrieve"): (
        AgentTypes.RESOURCE_SYNC,
        AgentTypes.EVENT_PROCESSING,
    ),
}


def record_integration_poll(
    sender, request, endpoint, action=None, offering=None, **kwargs
):
    """Record a polled endpoint against the offering's integration status.

    Connected to ``signals.integration_polled``. The GLAuth directory is fetched
    only by its sync job, so every fetch counts; orders and resources count only
    when the client is a site agent (``refresh_integration_agent_status``).
    """
    if endpoint == "glauth":
        site_agent_utils.stamp_glauth_integration_status(offering, request)
        return
    for agent_type in POLLED_AGENT_TYPES[(endpoint, action)]:
        site_agent_utils.refresh_integration_agent_status(
            request, agent_type, offering=offering
        )


def publish_order_info(event: orders_events.OrderInfoSet):
    """Tell the offering's agents that order information was set.

    Subscribed on commit to ``orders.events.OrderInfoSet``.
    """
    order, action = event.order, event.action
    messages = site_agent_utils.prepare_messages(
        order.offering,
        {"order_uuid": order.uuid.hex, "action": action},
        ObservableObjectType.ORDER,
    )
    if messages:
        logging_tasks.publish_messages.delay(messages)


def send_offering_user_created_message(
    sender, instance: accounts_models.OfferingUser, created=False, **kwargs
):
    """Send OfferingUser creation message to message queue for external systems."""
    if not created:
        return

    # Skip message sending if disabled via context (e.g., during imports)
    if get_skip_side_effects():
        return

    offering_user = instance
    offering = offering_user.offering

    exposed_attrs = set(
        catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
            offering
        )
    )
    attributes = _build_filtered_user_attributes(offering_user.user, exposed_attrs)

    payload = {
        "offering_user_uuid": offering_user.uuid.hex,
        "user_uuid": offering_user.user.uuid.hex,
        "username": offering_user.username,
        "state": offering_user.get_state_display(),
        "runtime_state": offering_user.runtime_state,
        "action": "create",
        "attributes": attributes,
    }

    logger.debug("Preparing OfferingUser creation messages for %s", offering_user)

    messages = site_agent_utils.prepare_messages(
        offering,
        payload,
        ObservableObjectType.OFFERING_USER,
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


def _provider_account_payload(account, action: str) -> dict:
    """The wire payload for one provider-account change."""
    metadata = account.backend_metadata or {}
    return {
        "service_provider_account_uuid": account.uuid.hex,
        "user_uuid": account.user.uuid.hex,
        "username": account.username,
        "state": account.get_state_display(),
        "runtime_state": account.runtime_state,
        "action": action,
        # Unlike the per-offering event, this one carries the POSIX identity:
        # a directory writer consuming it has no offering to read them back
        # from, and re-fetching per account is what the agents already avoid.
        "uidnumber": metadata.get("uidnumber"),
        "primarygroup": metadata.get("primarygroup"),
        "login_shell": metadata.get("loginShell"),
        "home_directory": metadata.get("homeDir"),
    }


def _publish_provider_account(account, action: str) -> None:
    messages = site_agent_utils.prepare_provider_account_messages(
        account, _provider_account_payload(account, action)
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


def send_provider_account_created_message(
    sender, instance: accounts_models.ServiceProviderAccount, created=False, **kwargs
):
    """Announce a new provider-level account."""
    if not created or get_skip_side_effects():
        return
    _publish_provider_account(instance, "create")


def send_provider_account_updated_message(
    sender, instance: accounts_models.ServiceProviderAccount, created=False, **kwargs
):
    """Announce a change to a provider-level account.

    Only the fields the tracker watches are worth an event; a save that touches
    nothing a consumer can observe should not wake every queue.
    """
    if created or get_skip_side_effects():
        return
    watched = (
        "username",
        "state",
        "runtime_state",
        "is_restricted",
        "service_provider_comment",
        "service_provider_comment_url",
        # A UID/GID/home change is exactly what a directory writer needs to hear.
        "backend_metadata",
    )
    if not any(instance.tracker.has_changed(field) for field in watched):
        return
    _publish_provider_account(instance, "update")


def send_provider_account_deleted_message(
    sender, instance: accounts_models.ServiceProviderAccount, **kwargs
):
    """Announce a provider-level account going away."""
    if get_skip_side_effects():
        return
    _publish_provider_account(instance, "delete")


def send_offering_user_updated_message(
    sender, instance: accounts_models.OfferingUser, created=False, **kwargs
):
    """Send OfferingUser update message to message queue for external systems."""
    if get_skip_side_effects():
        return
    if created:
        return

    offering_user = instance
    offering = offering_user.offering

    changed_fields = offering_user.tracker.changed()
    if not changed_fields:
        return

    payload = {
        "offering_user_uuid": offering_user.uuid.hex,
        "user_uuid": offering_user.user.uuid.hex,
        "username": offering_user.username,
        "state": offering_user.get_state_display(),
        "runtime_state": offering_user.runtime_state,
        "changed_fields": list(changed_fields.keys()),
        "action": "update",
    }

    logger.debug("Preparing OfferingUser update message for %s", offering_user)

    messages = site_agent_utils.prepare_messages(
        offering,
        payload,
        ObservableObjectType.OFFERING_USER,
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


def send_offering_user_deleted_message(
    sender, instance: accounts_models.OfferingUser, **kwargs
):
    """Send OfferingUser deletion message to message queue for external systems."""
    if get_skip_side_effects():
        return
    offering_user = instance
    offering = offering_user.offering

    payload = {
        "offering_user_uuid": offering_user.uuid.hex,
        "user_uuid": offering_user.user.uuid.hex,
        "username": offering_user.username,
        "action": "delete",
    }

    logger.debug("Preparing OfferingUser deletion message for %s", offering_user)

    messages = site_agent_utils.prepare_messages(
        offering,
        payload,
        ObservableObjectType.OFFERING_USER,
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


USER_FIELD_TO_ATTRIBUTE = accounts_utils.USER_FIELD_TO_ATTRIBUTE


def _serialize_user_field(value):
    """Serialize a User model field value for JSON payload."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _build_filtered_user_attributes(user, exposed_attributes):
    """Build dict of user profile values filtered by exposed attributes."""
    attributes = {}
    for field, attr_gate in USER_FIELD_TO_ATTRIBUTE.items():
        if attr_gate in exposed_attributes:
            val = getattr(user, field, None)
            if val is not None and val != "" and val != []:
                attributes[field] = _serialize_user_field(val)
    return attributes


def send_user_attribute_update_message(sender, instance, created=False, **kwargs):
    """Publish OFFERING_USER events when User profile attributes change.

    For each offering the user belongs to, filters changed attributes through
    OfferingUserAttributeConfig and publishes only exposed attribute values.
    """
    if created or get_skip_side_effects():
        return

    user = instance
    changed = user.tracker.changed()
    if not changed:
        return

    changed_profile_fields = set(changed.keys()) & set(USER_FIELD_TO_ATTRIBUTE.keys())
    if not changed_profile_fields:
        return

    for offering_user in accounts_models.OfferingUser.objects.filter(
        user=user
    ).select_related("offering"):
        offering = offering_user.offering
        exposed_attrs = set(
            catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                offering
            )
        )

        relevant_fields = {
            f
            for f in changed_profile_fields
            if USER_FIELD_TO_ATTRIBUTE[f] in exposed_attrs
        }
        if not relevant_fields:
            continue

        attributes = _build_filtered_user_attributes(user, exposed_attrs)

        payload = {
            "offering_user_uuid": offering_user.uuid.hex,
            "user_uuid": user.uuid.hex,
            "username": offering_user.username,
            "action": "attribute_update",
            "changed_attributes": sorted(relevant_fields),
            "attributes": attributes,
        }

        messages = site_agent_utils.prepare_messages(
            offering, payload, ObservableObjectType.OFFERING_USER
        )
        if messages:
            transaction.on_commit(
                partial(logging_tasks.publish_messages.delay, messages)
            )


def send_user_account_status_message(sender, instance, created=False, **kwargs):
    """Publish OFFERING_USER events when a Waldur account is activated or deactivated.

    Account status is not personal data, so unlike attribute updates it is sent
    to every offering of the user, whatever its OfferingUserAttributeConfig.
    The offering user's own state is not changed.
    """
    if created or get_skip_side_effects():
        return

    user = instance
    if not user.tracker.has_changed("is_active"):
        return

    for offering_user in accounts_models.OfferingUser.objects.filter(
        user=user
    ).select_related("offering"):
        payload = {
            "offering_user_uuid": offering_user.uuid.hex,
            "user_uuid": user.uuid.hex,
            "username": offering_user.username,
            "action": "account_status_update",
            "user_is_active": user.is_active,
        }

        messages = site_agent_utils.prepare_messages(
            offering_user.offering, payload, ObservableObjectType.OFFERING_USER
        )
        if messages:
            transaction.on_commit(
                partial(logging_tasks.publish_messages.delay, messages)
            )


# The states in which an agent acts on an order: it approves or rejects a
# pending-provider one and carries out an executing one.
ORDER_STATES_PUBLISHED_ON_CREATION = (
    OrderStates.PENDING_PROVIDER,
    OrderStates.EXECUTING,
)


def send_order_state_change_to_message_queue(
    sender, instance: Order, created=False, **kwargs
):
    """Emit an order event on every state transition, for any offering type.

    The single emitter for order events: site agents demultiplex on
    order_state and skip non-actionable ones; UI clients use the events as
    cache-invalidation hints. Payloads are enriched with resource, project
    and plan context by the ORDER enricher.

    An order placed through review is created pending-consumer and reaches
    the agent by its later transitions. One created already actionable (a
    cost policy's termination, billing, provider integrations) may never
    change state again before the agent acts on it, so its creation is
    published too. Creation in any other state stays silent.
    """
    if get_skip_side_effects():
        return
    order = instance
    if created:
        if order.state not in ORDER_STATES_PUBLISHED_ON_CREATION:
            return
    elif not order.tracker.has_changed("state"):
        return

    payload = {"order_uuid": order.uuid.hex, "order_state": order.get_state_display()}
    messages = site_agent_utils.prepare_messages(
        order.offering, payload, ObservableObjectType.ORDER
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


def send_end_date_change_request_to_message_queue(
    sender, instance: ResourceEndDateChangeRequest, created=False, **kwargs
):
    """Emit an end date change request event on creation and every state change.

    This is what lets an external approval system take the decision: it hears
    about a new pending request, records its own identifier via set_backend_id,
    and later calls approve or reject. The terminal states are emitted too, so a
    request resolved inside Waldur does not leave the external system waiting.
    """
    if get_skip_side_effects():
        return
    end_date_request = instance
    if not created and not end_date_request.tracker.has_changed("state"):
        return

    resource = end_date_request.resource
    payload = {
        "request_uuid": end_date_request.uuid.hex,
        "request_state": end_date_request.get_state_display(),
        "resource_uuid": resource.uuid.hex,
        "resource_name": resource.name,
        "requested_end_date": end_date_request.requested_end_date.isoformat(),
        "current_end_date": resource.end_date.isoformat()
        if resource.end_date
        else None,
        "comment": end_date_request.comment or "",
        "backend_id": end_date_request.backend_id,
    }
    messages = site_agent_utils.prepare_messages(
        resource.offering,
        payload,
        ObservableObjectType.RESOURCE_END_DATE_CHANGE_REQUEST,
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))


def send_resource_state_change_to_message_queue(
    sender, instance: Resource, created=False, **kwargs
):
    """Emit a resource event on creation and every state transition.

    Does not overlap with the site-agent plugin's flag-change emitter
    (downscaled/restrict_member_access/paused), which is a different trigger.
    The enricher adds resource_state, project and limits context.
    """
    if get_skip_side_effects():
        return
    resource = instance
    if not created and not resource.tracker.has_changed("state"):
        return

    payload = {
        "resource_uuid": resource.uuid.hex,
        "resource_backend_id": resource.backend_id,
    }
    messages = site_agent_utils.prepare_messages(
        resource.offering, payload, ObservableObjectType.RESOURCE
    )
    if messages:
        transaction.on_commit(partial(logging_tasks.publish_messages.delay, messages))
