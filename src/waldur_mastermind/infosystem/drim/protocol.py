"""Waldur's side of the DR-service protocol (DRIM spec §9).

A DR service fetches the operations it executes and posts events back; REST
is the source of truth and STOMP only pokes. Every DR service goes through
these functions — an external one over the REST views, the built-in one in
Waldur's workers directly — so there is one state machine:

    PENDING → RUNNING ⇄ WAITING_INPUT → COMPLETED | FAILED | ABORTED

Events carry a per-operation monotonic ``seq``: an event whose ``seq`` is not
above the last one applied is ignored, so retries and reordering are harmless
(§9.3). Only the §9 vocabulary is stored (§9.5): each event keeps the fields
its type defines and nothing else, a ``failed`` event names a reason code
from a fixed enum, and a stage comes from a fixed list.
"""

from __future__ import annotations

import copy
import logging
import re

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import exceptions

from .. import enums, models
from . import gates, validation

logger = logging.getLogger(__name__)

# The fields each event type may carry, beside protocolVersion, taskId, seq,
# event and emittedAt. Anything else is dropped before storing.
EVENT_FIELDS = {
    enums.DREvents.ACCEPTED: (),
    enums.DREvents.STARTED: ("stage",),
    enums.DREvents.STATE_CHANGED: (
        "state",
        "stage",
        "progressPercent",
        "instructionsRef",
    ),
    enums.DREvents.PROGRESS: ("stage", "progressPercent", "detail"),
    enums.DREvents.PACKAGE_STORED: (
        "revision",
        "sizeBytes",
        "indexChecksum",
        "packageFormatVersion",
        "index",
        "capture",
        # Per component, what the capture achieved (§6.6): written into the
        # stored manifest, as the package's own manifest has it.
        "consistency",
    ),
    # Cleaned field by field in validation.clean_summary.
    enums.DREvents.VALIDATION_SUMMARY: validation.SUMMARY_FIELDS,
    enums.DREvents.COMPLETED: (),
    enums.DREvents.FAILED: ("reasonCode", "detail"),
    enums.DREvents.ABORTED: (),
}

TERMINAL_EVENTS = {
    enums.DREvents.COMPLETED: enums.DRStates.COMPLETED,
    enums.DREvents.FAILED: enums.DRStates.FAILED,
    enums.DREvents.ABORTED: enums.DRStates.ABORTED,
}


def command(operation: models.DROperation) -> dict:
    """The command as a DR service fetches it (§9.2)."""
    parameters = dict(operation.parameters or {})
    result = {
        "protocolVersion": enums.DRIM_PROTOCOL_VERSION,
        "taskId": operation.uuid.hex,
        "infosystemId": str(operation.infosystem.uuid),
        "operation": operation.operation,
        "parameters": parameters,
        "requestedBy": (
            f"user:{operation.requested_by.username}"
            if operation.requested_by
            else "system"
        ),
        "issuedAt": operation.created.isoformat(),
        "state": operation.state,
    }
    store = getattr(getattr(operation.infosystem, "dr_policy", None), "store", None)
    if store is not None:
        # Where the package goes. The credentials are the DR service's own:
        # an external one holds them in its configuration, not from here.
        result["store"] = {
            "uuid": store.uuid.hex,
            "name": store.name,
            "endpoint": store.endpoint,
            "region": store.region,
            "bucket": store.bucket,
            "encryption": store.encryption,
        }
    if operation.manifest:
        result["manifest"] = operation.manifest
    if operation.operation == enums.DROperations.RECOVER:
        # Recomputed on every fetch: a DR service waiting at a gate polls
        # the command until its gate shows cleared, then resumes.
        result["gates"] = gates.command_gates(operation)
    return result


def claim(operation: models.DROperation, user) -> bool:
    """Acknowledge an operation for the DR service acting as ``user``; True
    when this call claimed it. Fetching twice does not claim twice (§9.2)."""
    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        if locked.claimed_by_id is not None:
            operation.refresh_from_db()
            return False
        locked.claimed_by = user
        locked.claimed_at = timezone.now()
        locked.save(update_fields=["claimed_by", "claimed_at", "modified"])
    operation.refresh_from_db()
    return True


# What a progress or failure event may say about where the work is, for
# people watching it. Like the rest of an event, it stays inside the §9.5
# boundary: a component by its manifest name, an artifact by its package
# path, a step from a fixed list, and counters; never free text.
DETAIL_COUNTERS = ("bytesDone", "bytesTotal", "itemsDone", "itemsTotal")
ARTIFACT_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,255}$")


def _detail(value, manifest: dict | None) -> dict:
    if not isinstance(value, dict):
        return {}
    detail = {}
    names = {
        c.get("name")
        for c in ((manifest or {}).get("spec") or {}).get("components") or []
    }
    if value.get("component") in names:
        detail["component"] = value["component"]
    artifact = value.get("artifact")
    if (
        isinstance(artifact, str)
        and ARTIFACT_PATH.match(artifact)
        and ".." not in artifact
    ):
        detail["artifact"] = artifact
    if value.get("step") in enums.DRSteps.ALL:
        detail["step"] = value["step"]
    detail.update(
        {
            key: value[key]
            for key in DETAIL_COUNTERS
            if isinstance(value.get(key), int)
            and not isinstance(value[key], bool)
            and value[key] >= 0
        }
    )
    return detail


def _clean(event: str, payload: dict, manifest: dict | None = None) -> dict:
    if event == enums.DREvents.VALIDATION_SUMMARY:
        return validation.clean_summary(payload, manifest)
    allowed = EVENT_FIELDS[event]
    cleaned = {key: payload[key] for key in allowed if key in payload}
    if "detail" in cleaned:
        cleaned["detail"] = _detail(cleaned["detail"], manifest)
        if not cleaned["detail"]:
            del cleaned["detail"]
    return cleaned


def _validate(event: str, data: dict):
    if event not in enums.DREvents.ALL:
        raise exceptions.ValidationError({"event": f"Unknown event {event!r}."})
    stage = data.get("stage")
    if stage and stage not in enums.DRStages.ALL:
        raise exceptions.ValidationError({"stage": f"Unknown stage {stage!r}."})
    if event == enums.DREvents.FAILED and data.get("reasonCode") not in (
        enums.DRReasonCodes.ALL
    ):
        raise exceptions.ValidationError(
            {"reasonCode": "A failure names a reason code from the protocol's list."}
        )
    if event == enums.DREvents.STATE_CHANGED and data.get("state") not in (
        enums.DRStates.RUNNING,
        enums.DRStates.WAITING_INPUT,
    ):
        raise exceptions.ValidationError(
            {"state": "state-changed moves between RUNNING and WAITING_INPUT only."}
        )
    progress = data.get("progressPercent")
    if progress is not None and not (
        isinstance(progress, int) and 0 <= progress <= 100
    ):
        raise exceptions.ValidationError({"progressPercent": "0 to 100."})
    if event == enums.DREvents.VALIDATION_SUMMARY and data.get("verdict") not in (
        enums.DRValidationVerdicts.ALL
    ):
        raise exceptions.ValidationError(
            {
                "verdict": "A validation summary's verdict is one of "
                + ", ".join(enums.DRValidationVerdicts.ALL)
                + "."
            }
        )
    if event == enums.DREvents.PACKAGE_STORED:
        if not data.get("revision") or not isinstance(data.get("index"), dict):
            raise exceptions.ValidationError(
                {"revision": "A stored package names its revision and index."}
            )


def apply_event(operation: models.DROperation, user, data: dict) -> bool:
    """Apply an event a DR service posted; False when it was a duplicate or
    arrived out of order and was ignored."""
    if (
        data.get("protocolVersion", "").split(".")[0]
        != (enums.DRIM_PROTOCOL_VERSION.split(".")[0])
    ):
        raise exceptions.ValidationError(
            {"protocolVersion": f"Protocol {enums.DRIM_PROTOCOL_VERSION} expected."}
        )
    if data.get("taskId") and data["taskId"] != operation.uuid.hex:
        raise exceptions.ValidationError({"taskId": "Not this operation."})
    try:
        seq = int(data["seq"])
    except (KeyError, TypeError, ValueError):
        raise exceptions.ValidationError({"seq": "An event carries an integer seq."})
    event = data.get("event", "")
    _validate(event, data)
    instructions_ref = _instructions(data.get("instructionsRef"))

    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        if locked.claimed_by_id != getattr(user, "pk", None):
            raise exceptions.PermissionDenied(
                "Only the DR service that fetched the operation may report on it."
            )
        if seq <= locked.last_seq:
            return False
        if locked.state in enums.DRStates.TERMINAL:
            raise exceptions.ValidationError(
                {"event": f"The operation has already ended ({locked.state})."}
            )
        payload = _clean(event, data, locked.manifest)
        models.DREvent.objects.create(
            operation=locked,
            seq=seq,
            event=event,
            payload=payload,
            emitted_at=_parse_time(data.get("emittedAt")),
        )
        fields = ["last_seq", "modified"]
        locked.last_seq = seq
        if event == enums.DREvents.STARTED and locked.state == enums.DRStates.PENDING:
            locked.state = enums.DRStates.RUNNING
            fields.append("state")
        if event == enums.DREvents.STATE_CHANGED:
            locked.state = data["state"]
            locked.instructions_ref = instructions_ref
            fields += ["state", "instructions_ref"]
            gate_ref = gates.referenced_gate(locked.instructions_ref)
            if locked.state == enums.DRStates.WAITING_INPUT and gate_ref:
                gates.open_run(locked, gate_ref)
        if "stage" in payload:
            locked.stage = payload["stage"]
            fields.append("stage")
        if "progressPercent" in payload:
            locked.progress_percent = payload["progressPercent"]
            fields.append("progress_percent")
        if event == enums.DREvents.PACKAGE_STORED:
            _store_package(locked, payload)
        if event == enums.DREvents.VALIDATION_SUMMARY:
            _store_summary(locked, payload)
        if event in TERMINAL_EVENTS:
            locked.state = TERMINAL_EVENTS[event]
            locked.reason_code = payload.get("reasonCode", "")
            locked.finished_at = timezone.now()
            if event == enums.DREvents.COMPLETED:
                locked.progress_percent = 100
            fields += ["state", "reason_code", "finished_at", "progress_percent"]
        locked.save(update_fields=sorted(set(fields)))
    operation.refresh_from_db()
    return True


def _instructions(reference) -> str:
    """§9.3: an instruction may only point into the manifest, and the only
    instructions a manifest carries are its gates: ``manifest:gates/<id>``,
    exactly."""
    if not reference:
        return ""
    if gates.referenced_gate(str(reference)) is None:
        raise exceptions.ValidationError(
            {"instructionsRef": "Expected manifest:gates/<32 hex digits>."}
        )
    return str(reference)


def _parse_time(value):
    if not value:
        return None
    try:
        return parse_datetime(str(value))
    except ValueError:
        return None


def _store_package(operation, payload):
    policy = getattr(operation.infosystem, "dr_policy", None)
    manifest = copy.deepcopy(operation.manifest)
    achieved = payload.get("consistency") or {}
    for component in (manifest.get("spec") or {}).get("components", []):
        found = achieved.get(component.get("name"))
        if isinstance(found, dict):
            component.setdefault("consistency", {}).update(
                {
                    key: found[key]
                    for key in ("achieved", "method", "skewObservedMs")
                    if key in found
                }
            )
    models.DRPackage.objects.update_or_create(
        infosystem=operation.infosystem,
        revision=str(payload["revision"])[:64],
        defaults={
            "operation": operation,
            "store": policy.store if policy else None,
            "manifest": manifest,
            "index": payload.get("index") or {},
            "capture": payload.get("capture") or {},
            "size_bytes": int(payload.get("sizeBytes") or 0),
            "index_checksum": str(payload.get("indexChecksum") or "")[:128],
            "package_format_version": str(payload.get("packageFormatVersion") or "")[
                :16
            ],
        },
    )


def _store_summary(operation, payload):
    """Keep the summary on its package, and record a validate operation's
    run with its levels."""
    revision = payload.get("revision") or (operation.parameters or {}).get("revision")
    package = None
    if revision:
        package = models.DRPackage.objects.filter(
            infosystem=operation.infosystem, revision=revision
        ).first()
    if package is not None:
        package.validation_summary = payload
        package.last_validated = timezone.now()
        package.save(update_fields=["validation_summary", "last_validated", "modified"])
    if operation.operation == enums.DROperations.VALIDATE:
        validation.record(operation, payload, package)


def abort(operation: models.DROperation):
    """Ask for an operation to stop: a pending one that no DR service took
    ends at once; a running one is told on its next poll."""
    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        if locked.state in enums.DRStates.TERMINAL:
            raise exceptions.ValidationError(
                {"state": f"The operation has already ended ({locked.state})."}
            )
        parameters = dict(locked.parameters or {})
        parameters["abortRequested"] = True
        locked.parameters = parameters
        fields = ["parameters", "modified"]
        if locked.state == enums.DRStates.PENDING and locked.claimed_by_id is None:
            locked.state = enums.DRStates.ABORTED
            locked.reason_code = enums.DRReasonCodes.ABORTED
            locked.finished_at = timezone.now()
            fields += ["state", "reason_code", "finished_at"]
        locked.save(update_fields=fields)
    operation.refresh_from_db()


def abort_requested(operation: models.DROperation) -> bool:
    operation.refresh_from_db(fields=["parameters"])
    return bool((operation.parameters or {}).get("abortRequested"))
