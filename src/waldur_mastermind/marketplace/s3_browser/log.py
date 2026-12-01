from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.api_keys.log import _api_key_name
from waldur_mastermind.marketplace.shared.log import acting_user


def _get_resource_scopes(resource):
    return [resource, resource.project, resource.project.customer]


def log_resource_s3_object_downloaded(api_key, user, bucket: str, key: str):
    """Audit a download link issued by the bucket browser."""
    resource = api_key.resource
    event_logger.emit(
        f"{event_logger.literal(acting_user(user))} downloaded "
        f"{event_logger.literal(f'{bucket}/{key}')} with "
        f"{event_logger.literal(_api_key_name(api_key))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_S3_OBJECT_DOWNLOADED,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )


def log_resource_s3_storage_changed(api_key, user, description: str):
    """Audit a change the bucket browser made: a bucket, an upload or a delete."""
    resource = api_key.resource
    event_logger.emit(
        f"{event_logger.literal(acting_user(user))} {event_logger.literal(description)} "
        f"with {event_logger.literal(_api_key_name(api_key))}.",
        event_type=EventType.MARKETPLACE_RESOURCE_S3_STORAGE_CHANGED,
        event_context={"resource": resource},
        scopes=_get_resource_scopes(resource),
    )
