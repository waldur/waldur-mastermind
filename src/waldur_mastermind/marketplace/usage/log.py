from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.shared.log import resource_scopes


def log_resource_spending_limits_updated(resource, old_limits: dict, new_limits: dict):
    event_logger.emit(
        "Spending limits of resource {resource_name} have been updated.",
        event_type=EventType.MARKETPLACE_RESOURCE_SPENDING_LIMITS_UPDATED,
        event_context={
            "resource": resource,
            "old_spending_limits": old_limits,
            "new_spending_limits": new_limits,
        },
        scopes=resource_scopes(resource),
    )
