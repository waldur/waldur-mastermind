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
import json
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from rest_framework import exceptions

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType

from .. import enums, log, models
from . import gates, timeline, validation

logger = logging.getLogger(__name__)

MAX_SEQ = timeline.MAX_SEQ
record_termination = timeline.record_termination
failure = timeline.failure
# A revision names a package by when it was captured, in UTC; it becomes
# part of the package's object keys.
REVISION = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# The largest package index accepted, serialized. An index lists one entry
# per artifact, so this is thousands of disks.
MAX_INDEX_BYTES = 2 * 1024 * 1024

_SHA256 = {"type": "string", "pattern": SHA256_HEX.pattern}
_COUNT = {"type": "integer", "minimum": 0}
_WORD = {"type": "string", "pattern": r"^[a-z0-9][a-z0-9-]{0,31}$"}

# What a package-stored event may say about how the package was captured.
CAPTURE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["mode"],
    "properties": {
        "mode": {"enum": ["full", "synthetic-full"]},
        "method": {"type": "string", "pattern": r"^[a-z][a-z0-9-]{0,63}$"},
        "baseRevision": {"type": "string", "pattern": REVISION.pattern},
    },
}

# Per component, what the capture achieved (§6.6).
CONSISTENCY_SCHEMA = {
    "type": "object",
    "maxProperties": 1000,
    "additionalProperties": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "requested": {"enum": [c for c, _ in enums.DRConsistency.CHOICES]},
            "achieved": {"enum": [c for c, _ in enums.DRConsistency.CHOICES]},
            "method": {
                "enum": [
                    "fs-freeze",
                    "vm-poweroff",
                    "group-snapshot",
                    "independent-snapshots",
                    "unknown",
                ]
            },
            "skewObservedMs": _COUNT,
        },
    },
}

# The package's index.json, as package.PackageWriter writes it.
INDEX_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["artifacts"],
    "properties": {
        "packageFormatVersion": {"type": "string", "pattern": r"^\d+\.\d+\.\d+$"},
        "revision": {"type": "string", "pattern": REVISION.pattern},
        "infosystemId": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
        },
        "manifestApiVersion": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9./-]{0,63}$",
        },
        "capture": CAPTURE_SCHEMA,
        "encryption": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"mode": {"enum": list(dict(enums.DREncryption.CHOICES))}},
        },
        "artifacts": {
            "type": "object",
            "propertyNames": {
                "pattern": r"^(?=.{1,255}$)[A-Za-z0-9_-][A-Za-z0-9._-]*"
                r"(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$"
            },
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "required": ["sizeBytes", "sha256"],
                "properties": {
                    "sizeBytes": _COUNT,
                    "sha256": _SHA256,
                    "format": _WORD,
                    "compression": _WORD,
                    "uncompressedSizeBytes": _COUNT,
                    "uncompressedSha256": _SHA256,
                },
            },
        },
    },
}


def _schema_errors(value, schema) -> list[str]:
    # jsonschema loads its whole validator graph on import; only DR uses it.
    import jsonschema

    validator = jsonschema.Draft202012Validator(schema)
    return sorted(
        f"{'/'.join(str(p) for p in error.absolute_path) or '(root)'}: "
        f"{error.validator}"
        for error in validator.iter_errors(value)
    )[:10]


def dr_setting(name: str):
    return getattr(settings, "WALDUR_INFOSYSTEM", {})[name]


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
    # Why it stopped (§9.7), in failure_detail's vocabulary.
    enums.DREvents.ABORTED: ("detail",),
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
    store = operation.store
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
    if operation.operation in gates.GATED_OPERATIONS:
        # Recomputed on every fetch: a DR service waiting at a gate polls
        # the command until its gate shows cleared, then resumes. Only the
        # gates of the operation itself (§9.6).
        result["gates"] = gates.command_gates(operation)
    return result


def claim(operation: models.DROperation, user) -> bool:
    """Acknowledge an operation for the DR service acting as ``user``; True
    when this call claimed it. Fetching twice does not claim twice (§9.2)."""
    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        # Checked again under the lock: the caller read the operation before,
        # and it may have been claimed or aborted since.
        if locked.claimed_by_id is not None or locked.state != enums.DRStates.PENDING:
            operation.refresh_from_db()
            return False
        locked.claimed_by = user
        locked.claimed_at = timezone.now()
        locked.save(update_fields=["claimed_by", "claimed_at", "modified"])
        log.emit(
            locked.infosystem,
            EventType.DR_OPERATION_CLAIMED,
            "A DR service has picked up the {operation_kind} of infosystem "
            "{infosystem_name}.",
            dr_service=user,
            **log.operation_context(locked),
        )
    operation.refresh_from_db()
    return True


# What a progress or failure event may say about where the work is, for
# people watching it. Like the rest of an event, it stays inside the §9.5
# boundary: a component by its manifest name, an artifact by its package
# path, a step from a fixed list, and counters; never free text.
DETAIL_COUNTERS = ("bytesDone", "bytesTotal", "itemsDone", "itemsTotal")

# The package paths an artifact reference may take (§4): the fixed files at
# the package root and in representation-info/, and a component's snapshot,
# whose directory is the component's manifest name. Anything else could carry
# a host name or an address, so it is not a package path to the portal.
PACKAGE_FILES = frozenset(
    {
        "index.json",
        "manifest.yaml",
        "manifest.sig",
        "manifest-sha256.txt",
        "bag-info.txt",
        "logs/backup.log",
        "representation-info/format-notes.md",
        "representation-info/tool-versions.json",
        "representation-info/producer.json",
    }
)
SCHEMA_FILE = re.compile(r"^representation-info/drim-schema-v[0-9a-z]{1,16}\.json$")
SNAPSHOT_FILE = re.compile(r"^disk-\d{1,4}(?:\.meta\.json)?$")


def _manifest_spec(manifest: dict | None) -> dict:
    spec = (manifest or {}).get("spec")
    return spec if isinstance(spec, dict) else {}


def _manifest_names(manifest: dict | None) -> set:
    return {
        c.get("name")
        for c in _manifest_spec(manifest).get("components") or []
        if isinstance(c, dict) and isinstance(c.get("name"), str)
    }


def _manifest_gate_ids(manifest: dict | None) -> set:
    """The ids of the gates the manifest declares: in ``spec.gates`` as the
    specification places them (§9.6), and in ``spec.recovery.gates`` as the
    portal renders them."""
    entries = list(gates.manifest_gates(manifest))
    entries += _manifest_spec(manifest).get("gates") or []
    return {
        entry.get("id")
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }


def _manifest_profiles(manifest: dict | None) -> set:
    return {
        p.get("name")
        for p in _manifest_spec(manifest).get("profiles") or []
        if isinstance(p, dict) and isinstance(p.get("name"), str)
    }


def is_package_path(artifact, names: set) -> bool:
    """Whether ``artifact`` is a path of the package a manifest with the
    component ``names`` describes."""
    if not isinstance(artifact, str):
        return False
    if artifact in PACKAGE_FILES or SCHEMA_FILE.match(artifact):
        return True
    parts = artifact.split("/")
    return (
        len(parts) == 4
        and parts[:2] == ["snapshots", "vm"]
        and parts[2] in names
        and bool(SNAPSHOT_FILE.match(parts[3]))
    )


def _detail(value, manifest: dict | None) -> dict:
    if not isinstance(value, dict):
        return {}
    detail = {}
    names = _manifest_names(manifest)
    if value.get("component") in names:
        detail["component"] = value["component"]
    if is_package_path(value.get("artifact"), names):
        detail["artifact"] = value["artifact"]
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


# What a failed or aborted event may say about why (§9.7): an enumerated
# cause of the event's reason code, and references to names the manifest
# carries. Any other key, and any value that is not one of these, is dropped.
INCIDENT = re.compile(r"^[0-9a-f]{1,8}-\d{4}$")


def failure_detail(value, reason_code: str, manifest: dict | None) -> dict:
    """The §9.7 detail of a failed (``reason_code`` its reason code) or
    aborted (``reason_code`` aborted) event, with only what may be kept: a
    cause of that reason code, and references to what the operation's
    manifest names (components, package paths, gates, profiles) or to
    enumerated values. Never raises: an unknown key or value is dropped, not
    refused."""
    if not isinstance(value, dict):
        return {}
    detail = {}
    cause = value.get("cause")
    if (
        isinstance(cause, str)
        and cause not in enums.DRFailureCauses.WALDUR_ONLY
        and enums.DRFailureCauses.REASON_CODES.get(cause) == reason_code
    ):
        detail["cause"] = cause
    names = _manifest_names(manifest)
    if value.get("component") in names:
        detail["component"] = value["component"]
    if is_package_path(value.get("artifact"), names):
        detail["artifact"] = value["artifact"]
    # A recovery gate by its id, or a startup gate by its target component.
    gate = value.get("gate")
    if isinstance(gate, str) and (
        gate in _manifest_gate_ids(manifest) or gate in names
    ):
        detail["gate"] = gate
    profile = value.get("profile")
    if isinstance(profile, str) and profile in _manifest_profiles(manifest):
        detail["profile"] = profile
    if value.get("resource") in enums.DRFailureResources.ALL:
        detail["resource"] = value["resource"]
    if value.get("limit") in enums.DRFailureLimits.ALL:
        detail["limit"] = value["limit"]
    incident = value.get("incident")
    if isinstance(incident, str) and INCIDENT.match(incident):
        detail["incident"] = incident
    return detail


def _clean(event: str, payload: dict, manifest: dict | None = None) -> dict:
    if event == enums.DREvents.VALIDATION_SUMMARY:
        return validation.clean_summary(payload, manifest)
    allowed = EVENT_FIELDS[event]
    cleaned = {key: payload[key] for key in allowed if key in payload}
    if "detail" in cleaned:
        if event == enums.DREvents.FAILED:
            cleaned["detail"] = failure_detail(
                cleaned["detail"], cleaned.get("reasonCode", ""), manifest
            )
        elif event == enums.DREvents.ABORTED:
            cleaned["detail"] = failure_detail(
                cleaned["detail"], enums.DRReasonCodes.ABORTED, manifest
            )
        else:
            cleaned["detail"] = _detail(cleaned["detail"], manifest)
        if not cleaned["detail"]:
            del cleaned["detail"]
    return cleaned


def _emit_end(operation: models.DROperation, user=None):
    """The audit event of an operation that ended: completed, failed or
    aborted, with the cause and references of its terminal event."""
    infosystem = operation.infosystem
    context = log.operation_context(operation)
    if operation.state == enums.DRStates.COMPLETED:
        log.emit(
            infosystem,
            EventType.DR_OPERATION_COMPLETED,
            "The {operation_kind} of infosystem {infosystem_name} has completed.",
            **context,
        )
        return
    reason = failure(operation) or {}
    context.update(
        reason_code=operation.reason_code,
        cause=reason.get("cause") or "",
        **{f"failure_{k}": v for k, v in (reason.get("detail") or {}).items()},
    )
    if user is not None:
        context["user"] = user
    if operation.state == enums.DRStates.FAILED:
        log.emit(
            infosystem,
            EventType.DR_OPERATION_FAILED,
            "The {operation_kind} of infosystem {infosystem_name} has failed: "
            "{reason_code}.",
            **context,
        )
    else:
        log.emit(
            infosystem,
            EventType.DR_OPERATION_ABORTED,
            "The {operation_kind} of infosystem {infosystem_name} has been aborted.",
            **context,
        )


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
        _validate_package(data)


def _validate_package(data: dict):
    revision = data.get("revision")
    if not isinstance(revision, str) or not REVISION.match(revision):
        raise exceptions.ValidationError(
            {"revision": "A revision is a UTC time, such as 2026-01-31T04-12-00Z."}
        )
    checksum = data.get("indexChecksum")
    if not isinstance(checksum, str) or not SHA256_HEX.match(checksum):
        raise exceptions.ValidationError(
            {"indexChecksum": "The index's SHA-256, as 64 lowercase hex digits."}
        )
    size = data.get("sizeBytes")
    if size is not None and (
        not isinstance(size, int) or isinstance(size, bool) or size < 0
    ):
        raise exceptions.ValidationError({"sizeBytes": "A count of bytes."})
    version = data.get("packageFormatVersion")
    if version is not None and not (
        isinstance(version, str) and re.match(r"^\d+\.\d+\.\d+$", version)
    ):
        raise exceptions.ValidationError(
            {"packageFormatVersion": "A version such as 2.0.0."}
        )
    index = data.get("index")
    if not isinstance(index, dict):
        raise exceptions.ValidationError({"index": "A stored package has an index."})
    if len(json.dumps(index)) > MAX_INDEX_BYTES:
        raise exceptions.ValidationError({"index": "The index is too large."})
    for field, value, schema in (
        ("index", index, INDEX_SCHEMA),
        ("capture", data.get("capture"), CAPTURE_SCHEMA),
        ("consistency", data.get("consistency"), CONSISTENCY_SCHEMA),
    ):
        if value is None and field != "index":
            continue
        errors = _schema_errors(value, schema)
        if errors:
            raise exceptions.ValidationError({field: errors})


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
    if not 0 <= seq <= MAX_SEQ:
        raise exceptions.ValidationError({"seq": f"seq is 0 to {MAX_SEQ}."})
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
        if (
            event == enums.DREvents.PACKAGE_STORED
            and locked.operation != enums.DROperations.BACKUP
        ):
            raise exceptions.ValidationError(
                {"event": "Only a backup stores a package."}
            )
        payload = _clean(event, data, locked.manifest)
        if event == enums.DREvents.VALIDATION_SUMMARY:
            validation.check_report_key(locked, payload)
        models.DREvent.objects.create(
            operation=locked,
            seq=seq,
            event=event,
            # The index goes on the package; the timeline never shows it, and
            # each list of operations would read it again.
            payload={k: v for k, v in payload.items() if k != "index"},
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
            locked.reason_code = (
                enums.DRReasonCodes.ABORTED
                if event == enums.DREvents.ABORTED
                else payload.get("reasonCode", "")
            )
            locked.finished_at = timezone.now()
            if event == enums.DREvents.COMPLETED:
                locked.progress_percent = 100
            fields += ["state", "reason_code", "finished_at", "progress_percent"]
        locked.save(update_fields=sorted(set(fields)))
        if event in (enums.DREvents.FAILED, enums.DREvents.ABORTED):
            validation.record_unreported(locked)
        if event in TERMINAL_EVENTS:
            _emit_end(locked)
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
    revision = payload["revision"]
    if models.DRPackage.objects.filter(
        infosystem=operation.infosystem, revision=revision
    ).exists():
        # A revision is written once: a second report of it, from this or
        # another operation, would rewrite what the first one stored.
        raise exceptions.ValidationError(
            {"revision": f"Revision {revision} is already stored."}
        )
    models.DRPackage.objects.create(
        infosystem=operation.infosystem,
        revision=revision,
        operation=operation,
        store=operation.store,
        manifest=manifest,
        index=payload.get("index") or {},
        capture=payload.get("capture") or {},
        size_bytes=int(payload.get("sizeBytes") or 0),
        index_checksum=payload["indexChecksum"],
        package_format_version=str(payload.get("packageFormatVersion") or "")[:16],
    )


def _store_summary(operation, payload):
    """Keep the summary on its package, and record a validate operation's
    run with its levels."""
    revision = payload.get("revision") or (operation.parameters or {}).get("revision")
    package = None
    if operation.operation == enums.DROperations.RECOVER:
        # A recovery checks the copy it restored, not the package: what it
        # found says nothing of how the package itself validates.
        return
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


def last_heard(operation: models.DROperation):
    """When the operation's DR service last said anything: its latest event,
    or when it claimed the operation, or when the operation was made."""
    latest = (
        operation.events.filter(source=enums.DREventSources.SERVICE)
        .order_by("-received_at")
        .values_list("received_at", flat=True)
        .first()
    )
    return max(
        moment
        for moment in (latest, operation.claimed_at, operation.created)
        if moment is not None
    )


def abort(operation: models.DROperation, user=None):
    """Ask for an operation to stop: a pending one that no DR service took
    ends at once; a running one is told on its next poll. A DR service that
    has been silent for longer than DR_ABORT_SILENCE is not waited for, and
    staff need not wait at all: the operation ends at once."""
    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        if locked.state in enums.DRStates.TERMINAL:
            raise exceptions.ValidationError(
                {
                    "state": _("The operation has already ended (%(state)s).")
                    % {"state": locked.state}
                }
            )
        parameters = dict(locked.parameters or {})
        parameters["abortRequested"] = True
        locked.parameters = parameters
        fields = ["parameters", "modified"]
        ends_now = (
            (locked.state == enums.DRStates.PENDING and locked.claimed_by_id is None)
            or bool(user is not None and user.is_staff)
            or timezone.now() - last_heard(locked) > dr_setting("DR_ABORT_SILENCE")
        )
        if ends_now:
            locked.state = enums.DRStates.ABORTED
            locked.reason_code = enums.DRReasonCodes.ABORTED
            locked.finished_at = timezone.now()
            fields += ["state", "reason_code", "finished_at", "last_seq"]
            record_termination(
                locked,
                enums.DREvents.ABORTED,
                enums.DRReasonCodes.ABORTED,
                enums.DRFailureCauses.ABORT_REQUESTED,
                user=user,
            )
        locked.save(update_fields=fields)
        if locked.state == enums.DRStates.ABORTED:
            validation.record_unreported(locked)
            _emit_end(locked, user=user)
        else:
            # The DR service stops on its next poll and reports aborted.
            log.emit(
                locked.infosystem,
                EventType.DR_OPERATION_ABORT_REQUESTED,
                "An abort of the {operation_kind} of infosystem "
                "{infosystem_name} has been requested.",
                user=user,
                **log.operation_context(locked),
            )
    operation.refresh_from_db()


def fail_stale(now=None) -> list[models.DROperation]:
    """Fail the operations whose DR service has been silent for longer than
    DR_STALE_AFTER, so that a service that died does not hold its
    infosystem's queue forever. The operations failed."""
    now = now or timezone.now()
    stale_after: timedelta = dr_setting("DR_STALE_AFTER")
    failed = []
    candidates = models.DROperation.objects.exclude(
        state__in=enums.DRStates.TERMINAL
    ).filter(modified__lt=now - stale_after)
    for candidate in candidates:
        with transaction.atomic():
            locked = (
                models.DROperation.objects.select_for_update(of=("self",))
                .select_related("infosystem", "infosystem__customer")
                .get(pk=candidate.pk)
            )
            if locked.state in enums.DRStates.TERMINAL:
                continue
            # A recovery waiting at a gate is waiting for people, not for its
            # DR service: the gate's own deadline (gates.expire) ends it.
            if (
                locked.state == enums.DRStates.WAITING_INPUT
                and locked.gate_runs.filter(
                    state=enums.DRGateRunStates.PENDING
                ).exists()
            ):
                continue
            silent_since = last_heard(locked)
            if now - silent_since <= stale_after:
                continue
            locked.state = enums.DRStates.FAILED
            locked.reason_code = enums.DRReasonCodes.INTERNAL_ERROR
            locked.finished_at = now
            record_termination(
                locked,
                enums.DREvents.FAILED,
                enums.DRReasonCodes.INTERNAL_ERROR,
                enums.DRFailureCauses.SERVICE_SILENT,
            )
            locked.save(
                update_fields=[
                    "state",
                    "reason_code",
                    "finished_at",
                    "last_seq",
                    "modified",
                ]
            )
            validation.record_unreported(locked)
            infosystem = locked.infosystem
            event_logger.emit(
                "The {operation_kind} of infosystem {infosystem_name} failed: its "
                "DR service has been silent since {silent_since}.",
                event_type=EventType.DR_OPERATION_TIMED_OUT,
                event_context={
                    "infosystem": infosystem,
                    "customer": infosystem.customer,
                    "operation_kind": locked.operation,
                    "operation_uuid": locked.uuid.hex,
                    "silent_since": silent_since.isoformat(),
                },
                scopes=[infosystem, infosystem.customer],
            )
            failed.append(locked)
    return failed


def abort_requested(operation: models.DROperation) -> bool:
    operation.refresh_from_db(fields=["parameters"])
    return bool((operation.parameters or {}).get("abortRequested"))
