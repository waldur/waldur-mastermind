from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.shared.log import acting_user, resource_scopes


def log_resource_option_secret_set(resource, option_name, user):
    """Audit that a secret option's value was set or replaced. Never the value."""
    by = f" by {event_logger.literal(acting_user(user))}" if user else ""
    event_logger.emit(
        f"The secret option {event_logger.literal(option_name)} of "
        f"{event_logger.literal(resource.name)} has been set{by}.",
        event_type=EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_SET,
        event_context={"resource": resource},
        scopes=resource_scopes(resource),
    )


def log_resource_option_secret_revealed(resource, option_name, user):
    """Audit a reveal. Under impersonation the message names the impersonator
    too; the event context carries ``user_impersonator_*`` from the request."""
    event_logger.emit(
        f"The secret option {event_logger.literal(option_name)} of "
        f"{event_logger.literal(resource.name)} has been revealed to "
        f"{event_logger.literal(acting_user(user))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_REVEALED,
        event_context={"resource": resource},
        scopes=resource_scopes(resource),
    )
