"""Validation runs of DR packages (DRIM §8) and what is reported of them.

A DR service validates a package revision and sends one
``validation-summary`` event. What crosses into Waldur is held to the §9.5
boundary: verdicts from a fixed list, levels from §8.1, durations, the
signed report's location and digest, and check names made of the manifest's
own words. A check named after an address or a host is dropped, and so is
any field outside this vocabulary.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import re
import secrets
from datetime import timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from rest_framework import exceptions

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType

from .. import enums, models
from . import durations, preflight, protection, service

logger = logging.getLogger(__name__)

MAX_CHECKS = 500
MAX_NAME = 160
# A week is far beyond any validation; anything longer is not a duration a DR
# service measured.
MAX_SECONDS = 7 * 86400
# How often the scheduler runs (its beat entry in extension.py; change the
# two together), and how early a validation may start: the beat ticks a
# little before the previous request was created, so comparing with the bare
# interval would postpone every validation by a whole tick.
SCHEDULE_INTERVAL = timedelta(hours=1)
SCHEDULE_TOLERANCE = SCHEDULE_INTERVAL / 2

ARROWS = ("->", "-/->")
# Who probes a check with no `from`, as the DR service names it in a summary.
DR_SERVICE = "dr-service"
NUMBERED = re.compile(r"^#\d{1,4}$")
# A target as the manifest writes it: name, port and an http path.
TARGET = re.compile(
    r"^(?P<name>[^:/\s]{1,63})(?::(?P<port>\d{1,5}))?(?P<path>/[A-Za-z0-9._~/-]{0,128})?$"
)
MODE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
REPORT_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,255}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
ALGORITHM = re.compile(r"^[a-z0-9-]{1,32}$")
FINGERPRINT = re.compile(r"^[A-Za-z0-9:+/=_-]{1,128}$")

SUMMARY_FIELDS = (
    "revision",
    "verdict",
    "executed",
    "checks",
    "levels",
    "cloneSeconds",
    "tornDown",
    "report",
)


def manifest_names(manifest: dict | None) -> set:
    spec = (manifest or {}).get("spec") or {}
    return {
        component.get("name")
        for component in spec.get("components") or []
        if isinstance(component.get("name"), str)
    }


@functools.cache
def check_types() -> frozenset:
    """The check types of the manifest schema's ``check`` definition."""
    check = preflight.schema()["$defs"]["check"]
    return frozenset(check["properties"]["type"]["enum"])


def check_name(value, names: set) -> str | None:
    """``value`` when it is a check in the manifest's form, None otherwise.

    A name is the check's type, optionally followed by what it checks: a
    manifest name (with a port and a path, as ``tcp`` and ``http`` targets
    are written) or a numbered check, and for a connectivity check an arrow
    and its target. Nothing else, so no prose, address or host name can be
    carried in a check name."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME:
        return None
    check_type, *rest = value.split(" ")
    if check_type not in check_types():
        return None
    if len(rest) == 3 and rest[1] in ARROWS:
        subjects = [rest[0], rest[2]]
    elif len(rest) <= 1:
        subjects = rest
    else:
        return None
    for word in subjects:
        # The DR service itself probes a check that names no source (§6).
        if NUMBERED.match(word) or word == DR_SERVICE:
            continue
        match = TARGET.match(word)
        if not match or match.group("name") not in names:
            return None
        if ".." in (match.group("path") or ""):
            return None
    return value


def _seconds(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not 0 <= value <= MAX_SECONDS:
        return None
    return round(value)


def _checks(value, names: set) -> list:
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:MAX_CHECKS]:
        if not isinstance(item, dict):
            continue
        level = item.get("level")
        verdict = item.get("verdict")
        name = check_name(item.get("name"), names)
        if (
            level not in enums.DRValidationLevels.values
            or verdict not in enums.DRCheckVerdicts.values
            or name is None
        ):
            continue
        row = {"level": level, "name": name, "verdict": verdict}
        mode = item.get("modeAchieved")
        if isinstance(mode, str) and MODE.match(mode):
            row["modeAchieved"] = mode
        result.append(row)
    return result


def _levels(value) -> list:
    if not isinstance(value, list):
        return []
    seen = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        level = item.get("level")
        verdict = item.get("verdict")
        if (
            level not in enums.DRValidationLevels.values
            or verdict not in enums.DRCheckVerdicts.values
            or level in seen
        ):
            continue
        row = {"level": level, "verdict": verdict}
        seconds = _seconds(item.get("durationSeconds"))
        if seconds is not None:
            row["durationSeconds"] = seconds
        seen[level] = row
    return [seen[level] for level in enums.DRValidationLevels.values if level in seen]


def _report(value) -> dict:
    if not isinstance(value, dict):
        return {}
    report = {}
    path = value.get("path")
    if isinstance(path, str) and REPORT_PATH.match(path) and ".." not in path:
        report["path"] = path
    for key, pattern in (
        ("sha256", SHA256),
        ("signatureAlgorithm", ALGORITHM),
        ("publicKeyFingerprint", FINGERPRINT),
    ):
        found = value.get(key)
        if isinstance(found, str) and pattern.match(found):
            report[key] = found
    return report


def clean_summary(payload: dict, manifest: dict | None) -> dict:
    """The part of a ``validation-summary`` Waldur keeps."""
    names = manifest_names(manifest)
    cleaned = {}
    if isinstance(payload.get("revision"), str):
        cleaned["revision"] = payload["revision"][:64]
    if payload.get("verdict") in enums.DRValidationVerdicts.values:
        cleaned["verdict"] = payload["verdict"]
    executed = payload.get("executed")
    if isinstance(executed, int) and not isinstance(executed, bool) and executed >= 0:
        cleaned["executed"] = executed
    if "checks" in payload:
        cleaned["checks"] = _checks(payload["checks"], names)
    if "levels" in payload:
        cleaned["levels"] = _levels(payload["levels"])
    clone = _seconds(payload.get("cloneSeconds"))
    if clone is not None:
        cleaned["cloneSeconds"] = clone
    if isinstance(payload.get("tornDown"), bool):
        cleaned["tornDown"] = payload["tornDown"]
    report = _report(payload.get("report"))
    if report:
        cleaned["report"] = report
    return cleaned


def _aggregate(verdicts) -> str:
    ran = [v for v in verdicts if v != enums.DRCheckVerdicts.SKIPPED]
    if not ran:
        return enums.DRCheckVerdicts.SKIPPED
    for verdict in (enums.DRCheckVerdicts.FAILED, enums.DRCheckVerdicts.INCONCLUSIVE):
        if verdict in ran:
            return verdict
    return enums.DRCheckVerdicts.PASSED


def _started_at(operation):
    started = (
        operation.events.filter(event=enums.DREvents.STARTED)
        .order_by("seq")
        .values_list("received_at", flat=True)
        .first()
    )
    return started or operation.claimed_at or operation.created


def record(
    operation: models.DROperation, summary: dict, package
) -> models.DRValidationRun:
    """The run a validate operation's summary describes, with its levels.
    Called with the operation locked; a repeated summary replaces the
    levels of the same run."""
    environment = operation.environment
    report = summary.get("report") or {}
    values = {
        "environment": environment,
        "package": package,
        "revision": summary.get("revision")
        or (operation.parameters or {}).get("revision", ""),
        "verdict": summary["verdict"],
        "started_at": _started_at(operation),
        "finished_at": timezone.now(),
        "executed": summary.get("executed"),
        "clone_seconds": summary.get("cloneSeconds"),
        "torn_down": summary.get("tornDown"),
        "report_path": report.get("path", ""),
        "report_sha256": report.get("sha256", ""),
        "signature_algorithm": report.get("signatureAlgorithm", ""),
        "public_key_fingerprint": report.get("publicKeyFingerprint", ""),
    }
    run = models.DRValidationRun.objects.filter(operation=operation).first()
    if run is None:
        last = models.DRValidationRun.objects.filter(environment=environment).aggregate(
            last=Max("number")
        )["last"]
        run = models.DRValidationRun.objects.create(
            operation=operation, number=(last or 0) + 1, **values
        )
    else:
        for key, value in values.items():
            setattr(run, key, value)
        run.save()
        run.levels.all().delete()

    checks = summary.get("checks") or []
    reported = {row["level"]: row for row in summary.get("levels") or []}
    for position, level in enumerate(enums.DRValidationLevels.values):
        level_checks = [
            {key: value for key, value in check.items() if key != "level"}
            for check in checks
            if check["level"] == level
        ]
        row = reported.get(level)
        if row is None and not level_checks:
            continue
        models.DRValidationLevel.objects.create(
            run=run,
            level=level,
            position=position,
            verdict=row["verdict"]
            if row
            else _aggregate(c["verdict"] for c in level_checks),
            seconds=row.get("durationSeconds") if row else None,
            checks=level_checks,
        )
    emit(run)
    return run


def record_unreported(operation: models.DROperation):
    """The run of a validate operation that ended without a summary: failed
    when the DR service said the validation failed, inconclusive otherwise.
    Called with the operation locked and ended; nothing when it is not a
    validation or its summary was recorded."""
    if operation.operation != enums.DROperations.VALIDATE:
        return None
    if models.DRValidationRun.objects.filter(operation=operation).exists():
        return None
    environment = operation.environment
    reason_code = operation.reason_code or enums.DRReasonCodes.ABORTED
    revision = (operation.parameters or {}).get("revision", "")
    last = models.DRValidationRun.objects.filter(environment=environment).aggregate(
        last=Max("number")
    )["last"]
    run = models.DRValidationRun.objects.create(
        operation=operation,
        environment=environment,
        number=(last or 0) + 1,
        package=models.DRPackage.objects.filter(
            environment=environment, revision=revision
        ).first()
        if revision
        else None,
        revision=revision,
        verdict=enums.DRValidationVerdicts.FAILED
        if reason_code == enums.DRReasonCodes.VALIDATION_FAILED
        else enums.DRValidationVerdicts.INCONCLUSIVE,
        reason_code=reason_code,
        started_at=_started_at(operation),
        finished_at=operation.finished_at or timezone.now(),
    )
    emit(run)
    return run


def check_report_key(operation: models.DROperation, summary: dict):
    """Refuse a summary that names another key than the one the policy pins,
    or that does not say where its report is, when the policy pins a key.

    This compares what the DR service *reports*; Waldur never reads the
    report and does not check its signature. The signature is verified
    offline, against the pinned key, from the report the summary locates
    (its path and SHA-256), so a pinned policy requires both."""
    policy = models.DRPolicy.objects.filter(
        environment_id=operation.environment_id
    ).first()
    pinned = policy.report_key_fingerprint if policy else ""
    if not pinned:
        return
    report = summary.get("report") or {}
    if report.get("publicKeyFingerprint") != pinned:
        raise exceptions.ValidationError(
            {
                "report": "The report names another key than the one the "
                "policy pins (publicKeyFingerprint)."
            }
        )
    if not report.get("path") or not report.get("sha256"):
        raise exceptions.ValidationError(
            {
                "report": "With a pinned key, the summary says where the signed "
                "report is and its digest (path, sha256), so that its "
                "signature can be verified."
            }
        )


def emit(run: models.DRValidationRun):
    """Tell the subscribers of the infosystem's events how a run ended:
    ``dr_validation_completed`` when it passed, ``dr_validation_failed``
    otherwise."""
    environment = run.environment
    passed = run.verdict == enums.DRValidationVerdicts.PASSED
    event_type = (
        EventType.DR_VALIDATION_COMPLETED if passed else EventType.DR_VALIDATION_FAILED
    )
    message = (
        "Validation {validation_number} of infosystem {infosystem_name} passed."
        if passed
        else "Validation {validation_number} of infosystem {infosystem_name} "
        "ended {verdict}."
    )
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "infosystem": environment.infosystem,
            "environment": environment,
            "customer": environment.customer,
            "validation_uuid": run.uuid.hex,
            "validation_number": run.number,
            "revision": run.revision,
            "verdict": run.verdict,
            "levels": {level.level: level.verdict for level in run.levels.all()},
            "report_path": run.report_path,
            "report_sha256": run.report_sha256,
            "reason_code": run.reason_code,
        },
        scopes=[environment, environment.customer],
    )


def last_run(environment) -> models.DRValidationRun | None:
    return (
        models.DRValidationRun.objects.filter(environment=environment)
        .order_by("-number")
        .first()
    )


def due(policy: models.DRPolicy, now=None) -> bool:
    """Whether the policy's interval has passed since its last validation
    was requested. A validation that failed to report still counts, so a
    broken DR service is not asked again every hour."""
    if not policy.validate_every_seconds:
        return False
    last = (
        models.DROperation.objects.filter(
            environment_id=policy.environment_id,
            operation=enums.DROperations.VALIDATE,
        )
        .order_by("-created")
        .values_list("created", flat=True)
        .first()
    )
    if last is None:
        return True
    return (now or timezone.now()) - last >= timedelta(
        seconds=policy.validate_every_seconds
    ) - SCHEDULE_TOLERANCE


def schedule(now=None) -> list[models.DROperation]:
    """Enqueue a validation for each policy whose interval has passed and
    whose DR service is idle."""
    enqueued = []
    policies = models.DRPolicy.objects.filter(
        validate_every_seconds__isnull=False,
        store__isnull=False,
    ).select_related("environment")
    for policy in policies.iterator():
        environment = policy.environment
        if environment.state == enums.InfosystemStates.RETIRED or not due(policy, now):
            continue
        if models.DROperation.objects.filter(
            environment=environment, state__in=service.ACTIVE_STATES
        ).exists():
            continue
        if service.package_to_validate(environment, None) is None:
            continue
        try:
            with transaction.atomic():
                enqueued.append(
                    service.enqueue(environment, enums.DROperations.VALIDATE, None)
                )
        except exceptions.ValidationError as e:
            logger.warning(
                "Scheduled DR validation of infosystem %s not enqueued: %s",
                environment.uuid.hex,
                e,
            )
    return enqueued


# Status links: a token shown once, kept as its hash.


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def active_link(token: str) -> models.DRStatusLink | None:
    if not token or len(token) > 128:
        return None
    return (
        models.DRStatusLink.objects.filter(
            token_hash=token_hash(token),
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .select_related("environment", "environment__customer")
        .first()
    )


PUBLIC_HISTORY = 10


def public_status(environment) -> dict:
    """What a status link shows: the objectives, whether the packages keep
    to them, and the verdicts of the latest validations. Nothing that names
    a resource or an internal id."""
    policy = models.DRPolicy.objects.filter(environment=environment).first()
    if policy is None:
        policy = models.DRPolicy(environment=environment)
    state = protection.protection(policy)
    runs = list(
        models.DRValidationRun.objects.filter(environment=environment).order_by(
            "-number"
        )[:PUBLIC_HISTORY]
    )
    latest = runs[0] if runs else None
    return {
        "environment_name": environment.name,
        "organization_name": environment.customer.name,
        "rpo": durations.normalize(policy.rpo_seconds) or None,
        "rto": durations.normalize(policy.rto_seconds) or None,
        "protection_status": state.status,
        "last_backup_at": state.last_backup_at,
        "last_validation": {
            "verdict": latest.verdict,
            "finished_at": latest.finished_at,
        }
        if latest
        else None,
        "validations": [
            {"verdict": run.verdict, "finished_at": run.finished_at} for run in runs
        ],
        "generated_at": timezone.now(),
    }
