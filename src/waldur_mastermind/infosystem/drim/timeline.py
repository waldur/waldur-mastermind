"""What the portal writes on a DR operation's timeline itself, and what
the timeline says about why an operation ended."""

import logging

from django.utils import timezone

from .. import enums, models

logger = logging.getLogger(__name__)

# An event's seq is stored in a 32-bit column.
MAX_SEQ = 2**31 - 1


def record_termination(
    operation: models.DROperation,
    event: str,
    reason_code: str,
    cause: str,
    user=None,
    **references,
) -> models.DREvent | None:
    """Write on the timeline of ``operation``, locked by the caller, the
    event of the portal ending it itself: a gate timeout, an abort, the
    watchdog.

    The event takes the next seq after the last one applied, and last_seq
    moves to it, under the operation's lock. The DR service's events share
    one numbering with it, so the timeline stays ordered by seq for every
    reader, and the operation ends with it: apply_event ignores a seq not
    above last_seq and refuses any event once the operation has ended, so no
    later event of the DR service can take that seq. The caller saves
    last_seq with the state it changes."""
    if operation.last_seq >= MAX_SEQ:
        logger.warning(
            "DR operation %s used every seq; its termination is not on the timeline.",
            operation.uuid.hex,
        )
        return None
    operation.last_seq += 1
    payload = {"detail": {"cause": cause, **references}}
    if event == enums.DREvents.FAILED:
        payload["reasonCode"] = reason_code
    return models.DREvent.objects.create(
        operation=operation,
        seq=operation.last_seq,
        event=event,
        payload=payload,
        emitted_at=timezone.now(),
        source=enums.DREventSources.WALDUR,
        user=user,
    )


def failure(operation: models.DROperation, events=None) -> dict | None:
    """Why the operation failed or was aborted: its reason code, and the
    cause and references of the event that ended it; None while it has not
    failed or been aborted."""
    if operation.state not in (enums.DRStates.FAILED, enums.DRStates.ABORTED):
        return None
    if events is None:
        events = operation.events.order_by("seq")
    terminal = None
    for event in events:
        if event.event in (enums.DREvents.FAILED, enums.DREvents.ABORTED):
            terminal = event
    detail = dict(((terminal.payload or {}).get("detail") or {}) if terminal else {})
    cause = detail.pop("cause", None)
    return {"reason_code": operation.reason_code, "cause": cause, "detail": detail}
