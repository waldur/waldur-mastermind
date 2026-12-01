from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.enums import ResourceApiKeyActions

from . import models


def _get_resource_scopes(resource):
    project = resource.project
    return [resource, project, project.customer, resource.offering]


def log_resource_spending_limits_updated(resource, old_limits: dict, new_limits: dict):
    event_logger.emit(
        "Spending limits of resource {resource_name} have been updated.",
        event_type=EventType.MARKETPLACE_RESOURCE_SPENDING_LIMITS_UPDATED,
        event_context={
            "resource": resource,
            "old_spending_limits": old_limits,
            "new_spending_limits": new_limits,
        },
        scopes=_get_resource_scopes(resource),
    )


# What each key command reads as in the audit log, and the event it emits.
_API_KEY_COMMAND_EVENTS = {
    ResourceApiKeyActions.CREATE: (
        "Creation",
        EventType.MARKETPLACE_RESOURCE_API_KEY_REQUESTED,
    ),
    ResourceApiKeyActions.ROTATE: (
        "Rotation",
        EventType.MARKETPLACE_RESOURCE_API_KEY_ROTATED,
    ),
    ResourceApiKeyActions.PAUSE: (
        "Pause",
        EventType.MARKETPLACE_RESOURCE_API_KEY_PAUSED,
    ),
    ResourceApiKeyActions.RESUME: (
        "Resume",
        EventType.MARKETPLACE_RESOURCE_API_KEY_RESUMED,
    ),
    ResourceApiKeyActions.UPDATE: (
        "Update",
        EventType.MARKETPLACE_RESOURCE_API_KEY_UPDATED,
    ),
    ResourceApiKeyActions.DELETE: (
        "Deletion",
        EventType.MARKETPLACE_RESOURCE_API_KEY_DELETED,
    ),
}


def _api_key_name(api_key: models.ResourceApiKey) -> str:
    # A resource owns many keys — the audit event must identify which one.
    return (
        f"API key {api_key.client_id or api_key.uuid.hex} "
        f"of resource {api_key.resource.name}"
    )


def log_resource_api_key_command(
    api_key: models.ResourceApiKey,
    action: str,
    actor=None,
    reason: str = "",
    applied: bool = False,
    spending_limits_change: tuple[dict | None, dict | None] | None = None,
):
    """Audit a key command. Without an actor the command was Waldur's own.

    A command is logged when it is issued, before the agent has carried it out,
    so it reads as requested; its failure is logged separately. ``applied`` is
    for a change Waldur makes on its own, which is done at once: an edit of a
    paused key, stored for its resume, or deleting a key that was never created.
    ``spending_limits_change`` is the key's limits before and after, when the
    command changes them; the event carries both, as a resource's spending
    limits event does.
    """
    resource = api_key.resource
    context = {"resource": resource}
    if spending_limits_change is not None:
        old_limits, new_limits = spending_limits_change
        context["old_spending_limits"] = old_limits or {}
        context["new_spending_limits"] = new_limits or {}
    noun, event_type = _API_KEY_COMMAND_EVENTS[action]
    key = event_logger.literal(_api_key_name(api_key))
    by = f"by {event_logger.literal(actor)}" if actor else "automatically"
    if applied:
        done = "deleted" if action == ResourceApiKeyActions.DELETE else "updated"
        message = f"{key} has been {done} {by}."
    else:
        message = f"{noun} of {key} has been requested {by}."
    if reason:
        message = f"{message} {event_logger.literal(reason)}"
    event_logger.emit(
        message,
        event_type=event_type,
        event_context=context,
        scopes=_get_resource_scopes(resource),
    )


def log_resource_api_key_command_failed(api_key: models.ResourceApiKey):
    """Audit the site agent's report that a key command failed."""
    resource = api_key.resource
    noun, _ = _API_KEY_COMMAND_EVENTS[
        api_key.pending_action or ResourceApiKeyActions.ROTATE
    ]
    message = f"{noun} of {event_logger.literal(_api_key_name(api_key))} has failed."
    if api_key.error_message:
        message = f"{message} {event_logger.literal(api_key.error_message)}"
    event_logger.emit(
        message,
        event_type=EventType.MARKETPLACE_RESOURCE_API_KEY_FAILED,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )


def log_resource_api_key_revealed(api_key: models.ResourceApiKey, user):
    """Audit a reveal. Under impersonation the message names the impersonator
    too; the event context carries ``user_impersonator_*`` from the request."""
    resource = api_key.resource
    impersonator = getattr(user, "impersonator", None)
    if impersonator:
        # ImpersonatedUser's own str appends "impersonator: …", which reads
        # badly in the resource's event log that its project's members see.
        revealed_to = f"{User.__str__(user)}, impersonated by {impersonator}"
    else:
        revealed_to = str(user)
    event_logger.emit(
        f"{event_logger.literal(_api_key_name(api_key))} has been revealed to "
        f"{event_logger.literal(revealed_to)}.",
        event_type=EventType.MARKETPLACE_RESOURCE_API_KEY_REVEALED,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )


def _acting_user(user) -> str:
    impersonator = getattr(user, "impersonator", None)
    if impersonator:
        return f"{User.__str__(user)}, impersonated by {impersonator}"
    return str(user)


def log_resource_option_secret_set(resource, option_name, user):
    """Audit that a secret option's value was set or replaced. Never the value."""
    by = f" by {event_logger.literal(_acting_user(user))}" if user else ""
    event_logger.emit(
        f"The secret option {event_logger.literal(option_name)} of "
        f"{event_logger.literal(resource.name)} has been set{by}.",
        event_type=EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_SET,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )


def log_resource_option_secret_revealed(resource, option_name, user):
    """Audit a reveal. Under impersonation the message names the impersonator
    too; the event context carries ``user_impersonator_*`` from the request."""
    event_logger.emit(
        f"The secret option {event_logger.literal(option_name)} of "
        f"{event_logger.literal(resource.name)} has been revealed to "
        f"{event_logger.literal(_acting_user(user))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_REVEALED,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )
