from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace import models


def get_resource_scopes(resource: models.Resource):
    return [resource, resource.project, resource.project.customer]


def get_order_scopes(order: models.Order):
    return [order, order.project, order.project.customer, order.resource]


def get_maintenance_announcement_scopes(
    maintenance: models.MaintenanceAnnouncement,
):
    return [maintenance, maintenance.service_provider.customer]


def log_resource_plan_switched(
    resource: models.Resource,
    old_plan: models.Plan,
    new_plan: models.Plan,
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


def log_resource_limit_update_succeeded(resource: models.Resource):
    event_logger.emit(
        "Limits of resource {resource_name} have been updated.",
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_SUCCEEDED,
        event_context={"resource": resource},
        scopes=get_resource_scopes(resource),
    )


from waldur_mastermind.marketplace.api_keys.log import (  # noqa: E402, F401
    _acting_user,
    _api_key_name,
    log_resource_api_key_command,
    log_resource_api_key_command_failed,
    log_resource_api_key_revealed,
    log_resource_option_secret_revealed,
    log_resource_option_secret_set,
    log_resource_spending_limits_updated,
)


def log_resource_s3_object_downloaded(
    api_key: models.ResourceApiKey, user, bucket: str, key: str
):
    """Audit a download link issued by the bucket browser."""
    resource = api_key.resource
    event_logger.emit(
        f"{event_logger.literal(_acting_user(user))} downloaded "
        f"{event_logger.literal(f'{bucket}/{key}')} with "
        f"{event_logger.literal(_api_key_name(api_key))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_S3_OBJECT_DOWNLOADED,
        event_context={"resource": resource},
        scopes=get_resource_scopes(resource),
    )


def log_resource_s3_storage_changed(
    api_key: models.ResourceApiKey, user, description: str
):
    """Audit a change the bucket browser made: a bucket, an upload or a delete."""
    resource = api_key.resource
    event_logger.emit(
        f"{event_logger.literal(_acting_user(user))} {event_logger.literal(description)} "
        f"with {event_logger.literal(_api_key_name(api_key))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_S3_STORAGE_CHANGED,
        event_context={"resource": resource},
        scopes=get_resource_scopes(resource),
    )


def log_offering_user_initial_password_revealed(
    offering_user: models.OfferingUser, user
):
    """Audit a reveal of an initial password, as an API key's reveal is audited.

    The view refuses impersonation; were it ever admitted, the message would
    name the impersonator, as an API key's reveal does.
    """
    event_logger.emit(
        f"Initial password of user {event_logger.literal(offering_user.user)} in "
        f"offering {event_logger.literal(offering_user.offering.name)} has been "
        f"revealed to {event_logger.literal(_acting_user(user))}.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_REVEALED,
        event_context={"offering_user": offering_user},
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


def get_resource_project_scopes(resource_project: models.ResourceProject):
    resource = resource_project.resource
    return [
        resource_project,
        resource,
        resource.project,
        resource.project.customer,
    ]


def log_resource_project_created(resource_project: models.ResourceProject):
    event_logger.emit(
        "Resource project {resource_project_name} has been created "
        "in resource {resource_name}.",
        event_type=EventType.MARKETPLACE_RESOURCE_PROJECT_CREATED,
        event_context={
            "resource_project": resource_project,
            "resource": resource_project.resource,
        },
        scopes=get_resource_project_scopes(resource_project),
    )


def log_resource_project_removed(resource_project: models.ResourceProject):
    event_logger.emit(
        "Resource project {resource_project_name} has been removed "
        "from resource {resource_name}.",
        event_type=EventType.MARKETPLACE_RESOURCE_PROJECT_REMOVED,
        event_context={
            "resource_project": resource_project,
            "resource": resource_project.resource,
        },
        scopes=get_resource_project_scopes(resource_project),
    )


def log_resource_project_recovered(resource_project: models.ResourceProject):
    event_logger.emit(
        "Resource project {resource_project_name} has been recovered "
        "in resource {resource_name}.",
        event_type=EventType.MARKETPLACE_RESOURCE_PROJECT_RECOVERED,
        event_context={
            "resource_project": resource_project,
            "resource": resource_project.resource,
        },
        scopes=get_resource_project_scopes(resource_project),
    )


from waldur_mastermind.marketplace.offering_merge.log import (  # noqa: E402, F401
    log_offering_merge_created,
    log_offering_merge_event,
    log_offering_merge_executed,
    log_offering_merge_failed,
    log_offering_merge_undone,
    log_offering_merge_verification_failed,
)
