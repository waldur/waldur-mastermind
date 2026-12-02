from __future__ import annotations

from typing import TYPE_CHECKING

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.shared.log import acting_user, resource_scopes

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog import models as catalog_models
    from waldur_mastermind.marketplace.resources import models as resources_models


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


def get_resource_scopes(resource: resources_models.Resource):
    return [resource, resource.project, resource.project.customer]


def log_resource_plan_switched(
    resource: resources_models.Resource,
    old_plan: catalog_models.Plan,
    new_plan: catalog_models.Plan,
    old_billing: str,
    new_billing: str,
):
    if old_billing == new_billing:
        message = (
            "Plan of resource {resource_name} has been switched "
            "from {old_plan_name} to {new_plan_name} ({new_plan_billing} billing)."
        )
    else:
        message = (
            "Plan of resource {resource_name} has been switched "
            "from {old_plan_name} ({old_plan_billing} billing) "
            "to {new_plan_name} ({new_plan_billing} billing)."
        )
    event_logger.emit(
        message,
        event_type=EventType.MARKETPLACE_RESOURCE_PLAN_SWITCHED,
        event_context={
            "resource": resource,
            "old_plan_name": old_plan.name,
            "new_plan_name": new_plan.name,
            "old_plan_billing": old_billing,
            "new_plan_billing": new_billing,
        },
        scopes=get_resource_scopes(resource),
    )


def log_resource_limit_update_succeeded(resource: resources_models.Resource):
    event_logger.emit(
        "Limits of resource {resource_name} have been updated.",
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_SUCCEEDED,
        event_context={"resource": resource},
        scopes=get_resource_scopes(resource),
    )


def log_resource_end_date_has_been_updated(resource, user, template=None):
    template = template or (
        "End date of marketplace resource %(resource_name)s has been updated."
        " End date: %(end_date)s."
        " User: %(user)s."
    )

    # The filled template is itself a message template: escape the values.
    event_logger.emit(
        template
        % {
            "resource_name": event_logger.literal(resource.name),
            "end_date": event_logger.literal(resource.end_date),
            "user": event_logger.literal(user),
        },
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_END_DATE_SUCCEEDED,
        event_context={
            "resource": resource,
        },
        scopes=get_resource_scopes(resource),
    )
