"""Event loggers that allows to store logs in DB"""

import copy
import hashlib
import logging
import re
import time
from decimal import Decimal

import structlog
from django.core.cache import cache
from django.dispatch import Signal

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.core.models import User
from waldur_core.logging import models
from waldur_core.logging.enums import (
    EVENT_GROUP_MAPPING,
    RESOURCE_CHANGE_EVENTS,
    EventGroup,
    EventType,
)
from waldur_core.logging.log import (
    EventLoggerAdapter,
    is_actor_detail_key,
    scrub_sensitive,
)
from waldur_core.logging.middleware import get_event_context
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.logging.settings_groups import EventDeliverySettings

logger = logging.getLogger(__name__)

event_emitted = Signal()

event_logger = EventLoggerAdapter(logger)


def _request_context():
    """What every event inherits from the request that caused it."""
    context = {}

    event_context = get_event_context()
    if event_context:
        context.update(event_context)

    # request_id is bound onto structlog contextvars by django_structlog's
    # RequestMiddleware, which runs after CaptureEventContextMiddleware, so we
    # have to read it at emit time rather than at request entry.
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    if request_id and "request_id" not in context:
        context["request_id"] = str(request_id)

    return context


def _entity_context(**kwargs):
    """The context of the entities an emitter names."""
    context = {}
    for entity_name, entity in kwargs.items():
        if isinstance(entity, LoggableMixin):
            context.update(entity._get_log_context(entity_name))
        elif isinstance(entity, int | float | str | dict | tuple | list | bool):
            context[entity_name] = entity
        elif isinstance(entity, Decimal):
            context[entity_name] = str(entity)
        elif entity is None:
            pass
        else:
            context[entity_name] = str(entity)
            logger.warning(
                "Cannot properly serialize '%s' context field. "
                "Must be inherited from LoggableMixin." % entity_name
            )

    return context


def compile_context(**kwargs):
    return {**_request_context(), **_entity_context(**kwargs)}


# A bare {name}, or a doubled brace. Every other brace is plain text.
_PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")


def literal(value) -> str:
    """``value`` as text that a message template shows exactly as written.

    Event messages are templates, so a name, description or reason put into
    one must have its braces doubled or they read as placeholders.

    A user is shown as a user is: an impersonated user's own str() also
    names the staff member behind it, whom most readers of an event may not
    learn (``log.strip_actor_details``).
    """
    if isinstance(value, User):
        value = User.__str__(value)
    return str(value).replace("{", "{{").replace("}", "}}")


def render_message(template, context: dict, placeholders) -> str:
    """Fill the placeholders of an event message from its context.

    Only a bare ``{name}`` that is one of ``placeholders`` is replaced, and
    ``{{`` and ``}}`` become ``{`` and ``}``. Any other brace stays as written:
    attribute and index lookups, conversions, format specs, positional and
    unknown fields, and stray braces. Callers build templates by putting names,
    descriptions and reasons people write into them, so a template can hold
    more than the placeholders its author meant. ``str.format()`` would walk
    the attributes of context values, pad a value to any width, or raise.
    """

    def fill(match):
        token = match.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        name = match.group(1)
        if name in placeholders:
            return str(context[name])
        return token

    return _PLACEHOLDER.sub(fill, str(template))


def emit(
    message_template: str,
    event_type: EventType,
    event_context: dict | None = None,
    scopes=None,
    level="info",
) -> models.Event | None:
    """Record an event, and return it; None when it is skipped."""
    # Skip event logging during bulk operations (e.g., cleanup, import)
    if get_skip_side_effects():
        return

    if (
        not EventDeliverySettings.load().notify_about_resource_change
        and event_type in RESOURCE_CHANGE_EVENTS
    ):
        return

    if not event_context:
        event_context = {}

    context = compile_context(**event_context)
    # The actor's request details are hidden from most readers of an event
    # (log.event_context_for). A placeholder naming one, which text from a
    # name or description can carry into the template, must not put them back
    # into the message, whether they came with the request or with an entity
    # such as an impersonated user. An emitter that means to show one passes
    # that key itself.
    placeholders = {
        key for key in context if not is_actor_detail_key(key) or key in event_context
    }
    msg = render_message(message_template, context, placeholders)
    log = getattr(event_logger, level)
    log_context = scrub_sensitive(copy.deepcopy(context))
    log(
        f"EVENT_LOG: {msg}",
        extra={"event_type": event_type, "event_context": log_context},
    )

    event = models.Event.objects.create(
        event_type=event_type,
        message=msg,
        context=context,
    )
    if event_context:
        for scope in scopes or []:
            if scope and scope.id:
                models.Feed.objects.create(scope=scope, event=event)

    event_emitted.send(sender=type(event), instance=event)
    return event


FAILED_LOGIN_DEDUP_TIMEOUT = 60
FAILED_LOGIN_EVENTS_PER_MINUTE = 20


def emit_failed_login(
    message_template: str,
    event_type: EventType,
    event_context: dict,
    identity: str = "",
):
    """Emit a failed-login event with bounded volume.

    These endpoints take anonymous requests and, unlike username login, have no
    lockout to bound them. An identical failure is logged once a minute, and a
    type is capped at FAILED_LOGIN_EVENTS_PER_MINUTE events a minute. The key
    leaves out the client IP: a client with many addresses, such as an IPv6
    /64, could vary it, so varying it or the identity only runs into the cap.
    """
    digest = hashlib.sha256(f"{event_type}:{identity}".encode()).hexdigest()
    if not cache.add(f"FAILED_LOGIN_EVENT_{digest}", True, FAILED_LOGIN_DEDUP_TIMEOUT):
        return
    counter_key = f"FAILED_LOGIN_EVENTS_{event_type}_{int(time.time() // 60)}"
    cache.add(counter_key, 0, 2 * FAILED_LOGIN_DEDUP_TIMEOUT)
    if cache.incr(counter_key) > FAILED_LOGIN_EVENTS_PER_MINUTE:
        return
    emit(message_template, event_type, event_context, scopes=[])


def get_valid_events():
    return [item.value for item in EventType]


def get_event_groups():
    return {
        key.value: [item.value for item in value]
        for key, value in EVENT_GROUP_MAPPING.items()
    }


def get_event_groups_keys():
    return [item.value for item in EventGroup]


def expand_event_groups(groups):
    items = set()
    for group in groups:
        # Convert string to EventGroup enum if needed
        if isinstance(group, str):
            # Find the matching EventGroup enum by value
            group_enum = None
            for eg in EventGroup:
                if eg.value == group:
                    group_enum = eg
                    break
            if group_enum:
                items.update(
                    [item.value for item in EVENT_GROUP_MAPPING.get(group_enum, [])]
                )
        else:
            items.update([item.value for item in EVENT_GROUP_MAPPING.get(group, [])])
    return sorted(items)
