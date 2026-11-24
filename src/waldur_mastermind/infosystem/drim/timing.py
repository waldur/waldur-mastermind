"""How long a DR operation's parts took, and when it should end.

Everything here is read from the events the DR service posted, by when
Waldur received them, so it needs nothing from the service beyond the
protocol: a stage runs from its first event to the first event of the next
one; an artifact from its first ``progress`` event naming it to the one with
step ``stored``.

The estimate of the end is the average time of the artifacts stored so far,
times those still to do, less the share of the current one already read. It
is an estimate: on an export that reads only allocated data, a fuller disk
takes longer than an emptier one.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from .. import enums


def _seconds(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds()))


def timing(operation, events=None) -> dict:
    events = list(events if events is not None else operation.events.order_by("seq"))
    now = timezone.now()
    finished = operation.finished_at
    end = finished or now
    started = operation.claimed_at or (events[0].received_at if events else None)

    stages: list[dict] = []
    artifacts: dict[str, dict] = {}
    latest_detail: dict = {}
    for event in events:
        at = event.received_at
        stage = event.payload.get("stage")
        if stage and (not stages or stages[-1]["stage"] != stage):
            if stages:
                stages[-1]["finished_at"] = at
            stages.append({"stage": stage, "started_at": at, "finished_at": None})
        detail = event.payload.get("detail") or {}
        if detail:
            latest_detail = detail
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
                },
            )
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
        eta_seconds = _estimate(rows, latest_detail, now)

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


def _estimate(rows: list[dict], detail: dict, now: datetime) -> int | None:
    done = [row for row in rows if row["finished_at"]]
    total = detail.get("itemsTotal")
    if not done or not total:
        return None
    average = sum(row["seconds"] for row in done) / len(done)
    if average <= 0:
        return 0
    remaining = max(0, total - len(done))
    current = next((row for row in rows if not row["finished_at"]), None)
    if current is not None and remaining:
        # The current artifact's share already behind it, by bytes when the
        # service reports them, by time otherwise.
        read, size = detail.get("bytesDone"), detail.get("bytesTotal")
        if detail.get("artifact") == current["artifact"] and read and size:
            behind = min(1.0, read / size)
        else:
            behind = min(1.0, _seconds(current["started_at"], now) / average)
        return int(average * (remaining - behind))
    return int(average * remaining)
