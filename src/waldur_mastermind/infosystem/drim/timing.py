"""How long a DR operation's parts took, and when it should end.

Everything here is read from the events the DR service posted, by when
Waldur received them (not those Waldur wrote when it ended an operation), so it needs nothing from the service beyond the
protocol: a stage runs from its first event to the first event of the next
one; an artifact from its first ``progress`` event naming it to the one with
step ``stored``.

The estimate of the end extrapolates the upload stage: from the progress
made since it began, at the pace it was made, to 100%. That holds whether
the service reads disks one at a time or several at once, and starts only
once an artifact is stored, before which the pace means little. It is an
estimate: on an export that reads only allocated data, a fuller disk takes
longer than an emptier one.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from .. import enums


def _seconds(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds()))


def timing(operation, events=None) -> dict:
    events = list(events if events is not None else operation.events.order_by("seq"))
    # What the portal wrote when it ended the operation itself says nothing
    # of how the work went.
    events = [e for e in events if e.source != enums.DREventSources.WALDUR]
    now = timezone.now()
    finished = operation.finished_at
    end = finished or now
    started = operation.claimed_at or (events[0].received_at if events else None)

    stages: list[dict] = []
    artifacts: dict[str, dict] = {}
    # Where the upload stage began, and its latest progress, for the estimate.
    upload_start = None
    latest_percent = None
    for event in events:
        at = event.received_at
        stage = event.payload.get("stage")
        percent = event.payload.get("progressPercent")
        if stage == enums.DRStages.UPLOAD and upload_start is None:
            # The progress when the upload began: the event that opens the
            # stage may not carry a percentage of its own.
            upload_start = (
                at,
                percent if percent is not None else (latest_percent or 0),
            )
        if percent is not None:
            latest_percent = percent
        if stage and (not stages or stages[-1]["stage"] != stage):
            if stages:
                stages[-1]["finished_at"] = at
            stages.append({"stage": stage, "started_at": at, "finished_at": None})
        # An artifact's progress is told by progress events; a failure that
        # names one says where it failed, not that it began there.
        detail = (
            event.payload.get("detail") or {}
            if event.event == enums.DREvents.PROGRESS
            else {}
        )
        artifact = detail.get("artifact")
        if artifact:
            entry = artifacts.setdefault(
                artifact,
                {
                    "artifact": artifact,
                    "component": detail.get("component"),
                    "started_at": at,
                    "finished_at": None,
                    "bytes": None,
                    "step": None,
                    "bytes_done": None,
                    "bytes_total": None,
                },
            )
            # Each artifact keeps its own latest state: several are read at
            # once by a service that exports disks in parallel.
            entry["step"] = detail.get("step") or entry["step"]
            if "bytesDone" in detail:
                entry["bytes_done"] = detail["bytesDone"]
            if "bytesTotal" in detail:
                entry["bytes_total"] = detail["bytesTotal"]
            if detail.get("step") == enums.DRSteps.STORED:
                entry["finished_at"] = at
                entry["bytes"] = detail.get("bytesDone")
    if stages and finished:
        stages[-1]["finished_at"] = finished

    for row in stages:
        row["seconds"] = _seconds(row["started_at"], row["finished_at"] or end)
    rows = list(artifacts.values())
    for row in rows:
        row["seconds"] = _seconds(row["started_at"], row["finished_at"] or end)

    eta_seconds = None
    if not finished and operation.state in (
        enums.DRStates.RUNNING,
        enums.DRStates.WAITING_INPUT,
    ):
        eta_seconds = _estimate(rows, upload_start, latest_percent, now)

    return {
        "started_at": started,
        "elapsed_seconds": _seconds(started, end) if started else None,
        "stages": stages,
        "artifacts": rows,
        "eta_seconds": eta_seconds,
        "estimated_end": now + timedelta(seconds=eta_seconds)
        if eta_seconds is not None
        else None,
    }


def _estimate(
    rows: list[dict], upload_start, latest_percent: int | None, now: datetime
) -> int | None:
    if upload_start is None or latest_percent is None:
        return None
    if not any(row["finished_at"] for row in rows):
        return None
    started_at, start_percent = upload_start
    made = latest_percent - start_percent
    left = 100 - start_percent
    if made <= 0 or left <= 0:
        return None
    share = made / left
    return int(_seconds(started_at, now) * (1 - share) / share)
