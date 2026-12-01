from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType

from . import models


def log_offering_merge_event(
    merge: models.OfferingMerge,
    event_type: EventType,
    message: str,
    level="info",
    **context,
):
    """Emit an offering merge event, scoped to the target and every source.

    The context names the sources and the target and carries the non-zero
    counts of the stored preview, so the event log shows what the merge moved.
    ``message`` may use ``{merge_uuid}``, ``{target_name}`` and
    ``{source_names}``.
    """
    sources = list(merge.sources.order_by("id"))
    counts = {
        label: count
        for label, count in ((merge.preview or {}).get("counts") or {}).items()
        if count
    }
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "merge_uuid": merge.uuid.hex,
            "merge_state": merge.state,
            "target_uuid": merge.target.uuid.hex,
            "target_name": merge.target.name,
            "source_uuids": [source.uuid.hex for source in sources],
            "source_names": ", ".join(source.name for source in sources),
            "counts": counts,
            **context,
        },
        scopes=[merge.target, *sources],
        level=level,
    )


def log_offering_merge_created(merge: models.OfferingMerge):
    log_offering_merge_event(
        merge,
        EventType.MARKETPLACE_OFFERING_MERGE_CREATED,
        "Merge {merge_uuid} of offerings {source_names} into {target_name} "
        "has been created.",
    )


def log_offering_merge_executed(merge: models.OfferingMerge):
    log_offering_merge_event(
        merge,
        EventType.MARKETPLACE_OFFERING_MERGE_EXECUTED,
        "Offerings {source_names} have been merged into {target_name}.",
    )


def log_offering_merge_failed(merge: models.OfferingMerge, operation: str):
    log_offering_merge_event(
        merge,
        EventType.MARKETPLACE_OFFERING_MERGE_FAILED,
        "The {operation} of merge {merge_uuid} of offerings {source_names} into "
        "{target_name} has failed: {error_message}",
        level="warning",
        operation=operation,
        error_message=merge.error_message,
    )


def log_offering_merge_undone(merge: models.OfferingMerge):
    log_offering_merge_event(
        merge,
        EventType.MARKETPLACE_OFFERING_MERGE_UNDONE,
        "Merge {merge_uuid} of offerings {source_names} into {target_name} "
        "has been undone.",
    )


def log_offering_merge_verification_failed(merge: models.OfferingMerge):
    verification = merge.verification or {}
    stage = verification.get("stage", "")
    report = verification.get(stage) or {}
    failed = [
        check["code"] for check in report.get("checks", []) if not check["passed"]
    ]
    log_offering_merge_event(
        merge,
        EventType.MARKETPLACE_OFFERING_MERGE_VERIFICATION_FAILED,
        "Verification after the {stage} of merge {merge_uuid} into "
        "{target_name} has failed: {failed_checks}.",
        level="warning",
        stage=stage,
        failed_checks=", ".join(failed),
    )
