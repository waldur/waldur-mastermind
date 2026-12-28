"""The plan of a recover, validate or failback operation, as Steps & settings
shows it: the steps the operation runs in order, the policy's gates between
them, the places a gate may still be added, and what stands in the way.

Each operation is a fixed sequence of steps (DRIM §9.6, §9.8), with the boot
one step per level of the dependency DAG, in two phases when the components
have roles. A gate stops the operation at a position between two steps; a
``before-level`` gate before the first boot step of its level or a deeper
one, and one whose level the boot does not reach after the last level,
before the ``before-checks`` gates. Where ``before-level`` and
``before-applications`` gates fall between the same two steps, the
``before-level`` gates come first; gates at one position run in their order
among the policy's gates.

The estimates are those of the recovery plan (recovery.derive) where it
makes one; a step it does not estimate has none, and the total is the sum
of those known. Gates are left out of the total: how long people take is
not known in advance.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from waldur_core.core.enums import FindingSeverities
from waldur_core.permissions.enums import PermissionEnum

from .. import enums, models
from .. import permissions as environment_permissions
from . import durations, gates, recovery, service
from . import manifest as manifest_module

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


ROW_STEP = enums.DRPlanRowTypes.STEP
ROW_GATE = enums.DRPlanRowTypes.GATE

ERROR = FindingSeverities.ERROR
WARNING = FindingSeverities.WARNING
INFO = FindingSeverities.INFO


STEP_TITLES = {
    enums.DRPlanStages.FREEZE: gettext_lazy("Stop writes at the DR site"),
    enums.DRPlanStages.CAPTURE: gettext_lazy("Capture the final package"),
    enums.DRPlanStages.TRANSFER: gettext_lazy("Transfer the package"),
    enums.DRPlanStages.RESTORE: gettext_lazy("Restore the volumes"),
    enums.DRPlanStages.CHECKS: gettext_lazy("Application checks"),
    enums.DRPlanStages.SWITCHOVER: gettext_lazy("Move traffic back"),
    enums.DRPlanStages.HANDOVER: gettext_lazy("Hand over"),
    enums.DRPlanStages.TEARDOWN: gettext_lazy("Delete the validation clone"),
    enums.DRPlanStages.DECOMMISSION: gettext_lazy("Delete the DR site's copy"),
}

# The stage a gate at each position belongs to: the step it stops before,
# or for after-restore the step it follows.
POSITION_STAGES = {
    enums.DRGatePositions.BEFORE_FREEZE: enums.DRPlanStages.FREEZE,
    enums.DRGatePositions.BEFORE_TRANSFER: enums.DRPlanStages.TRANSFER,
    enums.DRGatePositions.AFTER_RESTORE: enums.DRPlanStages.RESTORE,
    enums.DRGatePositions.BEFORE_LEVEL: enums.DRPlanStages.BOOT,
    enums.DRGatePositions.BEFORE_APPLICATIONS: enums.DRPlanStages.BOOT,
    enums.DRGatePositions.BEFORE_CHECKS: enums.DRPlanStages.CHECKS,
    enums.DRGatePositions.BEFORE_SWITCHOVER: enums.DRPlanStages.SWITCHOVER,
    enums.DRGatePositions.BEFORE_HANDOVER: enums.DRPlanStages.HANDOVER,
    enums.DRGatePositions.BEFORE_TEARDOWN: enums.DRPlanStages.TEARDOWN,
    enums.DRGatePositions.BEFORE_DECOMMISSION: enums.DRPlanStages.DECOMMISSION,
}

# The slot labels in the portal's language; gates.POSITION_TEXT keeps the
# English phrases the manifest's runbook is written in. A before-level slot
# names its level and components (_boot).
SLOT_LABELS: dict[str, StrOrPromise] = {
    enums.DRGatePositions.BEFORE_FREEZE: gettext_lazy(
        "Before writes stop at the DR site"
    ),
    enums.DRGatePositions.BEFORE_TRANSFER: gettext_lazy("Before the transfer"),
    enums.DRGatePositions.AFTER_RESTORE: gettext_lazy("After the volumes are restored"),
    enums.DRGatePositions.BEFORE_APPLICATIONS: gettext_lazy(
        "Before the applications boot"
    ),
    enums.DRGatePositions.BEFORE_CHECKS: gettext_lazy("Before the application checks"),
    enums.DRGatePositions.BEFORE_SWITCHOVER: gettext_lazy("Before traffic moves back"),
    enums.DRGatePositions.BEFORE_HANDOVER: gettext_lazy("Before the hand-over"),
    enums.DRGatePositions.BEFORE_TEARDOWN: gettext_lazy(
        "Before the validation clone is deleted"
    ),
    enums.DRGatePositions.BEFORE_DECOMMISSION: gettext_lazy(
        "Before the DR site's copy is deleted"
    ),
}

_P = enums.DRGatePositions
# Each operation in run order: a gate position, a step, or the boot (where
# the before-level and before-applications positions are).
SEQUENCES: dict[str, tuple[str, ...]] = {
    enums.DRGateOperations.RECOVER: (
        _P.BEFORE_TRANSFER,
        enums.DRPlanStages.TRANSFER,
        enums.DRPlanStages.RESTORE,
        _P.AFTER_RESTORE,
        enums.DRPlanStages.BOOT,
        _P.BEFORE_CHECKS,
        enums.DRPlanStages.CHECKS,
        _P.BEFORE_HANDOVER,
        enums.DRPlanStages.HANDOVER,
    ),
    enums.DRGateOperations.VALIDATE: (
        _P.BEFORE_TRANSFER,
        enums.DRPlanStages.TRANSFER,
        enums.DRPlanStages.RESTORE,
        _P.AFTER_RESTORE,
        enums.DRPlanStages.BOOT,
        _P.BEFORE_CHECKS,
        enums.DRPlanStages.CHECKS,
        _P.BEFORE_TEARDOWN,
        enums.DRPlanStages.TEARDOWN,
    ),
    enums.DRGateOperations.FAILBACK: (
        _P.BEFORE_FREEZE,
        enums.DRPlanStages.FREEZE,
        enums.DRPlanStages.CAPTURE,
        _P.BEFORE_TRANSFER,
        enums.DRPlanStages.TRANSFER,
        enums.DRPlanStages.RESTORE,
        _P.AFTER_RESTORE,
        enums.DRPlanStages.BOOT,
        _P.BEFORE_CHECKS,
        enums.DRPlanStages.CHECKS,
        _P.BEFORE_SWITCHOVER,
        enums.DRPlanStages.SWITCHOVER,
        _P.BEFORE_HANDOVER,
        enums.DRPlanStages.HANDOVER,
        _P.BEFORE_DECOMMISSION,
        enums.DRPlanStages.DECOMMISSION,
    ),
}

FAILBACK_UNAVAILABLE = gettext_lazy(
    "No DR service runs a failback yet: its steps and gates can be prepared, not run."
)
NO_POLICY = gettext_lazy("The infosystem has no DR policy yet.")


def _step(key, stage, estimate, level=None, phase=None, components=()):
    return {
        "type": ROW_STEP,
        "key": key,
        "stage": stage,
        "title": str(STEP_TITLES[key])
        if key in STEP_TITLES
        else _("Boot level %(level)s") % {"level": level},
        "level": level,
        "phase": phase,
        "components": list(components),
        "estimate_seconds": estimate,
        "gate": None,
    }


def _gate_row(gate: models.DRGate) -> dict:
    return {
        "type": ROW_GATE,
        "key": f"gate:{gate.uuid.hex}",
        "stage": POSITION_STAGES.get(gate.position, ""),
        "title": gate.title,
        "level": gate.level,
        "phase": None,
        "components": [],
        "estimate_seconds": None,
        "gate": gate,
    }


def _finding(code, severity, message, gate=None) -> dict:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "gate": gate.uuid.hex if gate is not None else None,
    }


def _manifest(environment, policy, package):
    """The manifest the operation would carry, and why there is none."""
    if package is not None:
        return package.manifest or {}, []
    try:
        return manifest_module.build(environment), []
    except manifest_module.ManifestError as e:
        return None, e.problems


def _availability(environment, policy, operation) -> str:
    """Why the operation cannot be requested now; empty when it can."""
    if operation == enums.DRGateOperations.FAILBACK:
        return str(FAILBACK_UNAVAILABLE)
    if policy is None:
        return str(NO_POLICY)
    if not service.has_dr_service(environment):
        return str(service.NO_DR_SERVICE)
    return ""


def _estimates(manifest, descriptor, rto_seconds, measured):
    """The estimate of each step recovery.derive makes, by key; a boot step
    by its place in the boot."""
    if manifest is None:
        return {}, []
    derived = recovery.derive(manifest, descriptor, rto_seconds, measured)
    steps = {
        stage["key"]: stage["estimate_seconds"]
        for stage in derived["stages"]
        if stage["kind"] == enums.DRPlanRowTypes.STEP
    }
    boots = [
        stage["estimate_seconds"]
        for stage in derived["stages"]
        if stage["kind"] == enums.DRPlanRowTypes.STEP
        and stage["key"].startswith("boot-")
    ]
    return steps, boots


def derive(
    operation: str,
    manifest: dict | None,
    operation_gates,
    descriptor: dict | None = None,
    rto_seconds: int | None = None,
    measured: recovery.Measured | None = None,
) -> dict:
    """The rows and slots of ``operation`` on ``manifest`` with
    ``operation_gates`` (the policy's gates of the operation, in order,
    disabled ones too), its total and RTO, and the findings that come from
    the plan itself. A pure function, but for the gates."""
    measured = measured or recovery.Measured()
    spec = (manifest or {}).get("spec") or {}
    rto = recovery.rto_of(manifest or {}, rto_seconds)
    findings = []
    try:
        steps = recovery.boot_steps(spec) if manifest is not None else []
    except manifest_module.ManifestError as e:
        steps = []
        findings += [
            _finding(enums.DRPlanFindingCodes.UNSUPPORTED, ERROR, problem)
            for problem in e.problems
        ]
    estimates, boot_estimates = (
        _estimates(manifest, descriptor, rto_seconds, measured) if steps else ({}, [])
    )
    by_position = {position: [] for position in enums.DRGatePositions.values}
    for gate in operation_gates:
        if gate.position in by_position:
            by_position[gate.position].append(gate)

    rows, slots = [], []
    last_step = [None]

    def add_gates(position, found):
        rows.extend(_gate_row(gate) for gate in found)

    def add_slot(position, label, level=None):
        slots.append(
            {
                "position": position,
                "level": level,
                "after_key": last_step[0],
                "label": label,
            }
        )

    def add_step(row):
        rows.append(row)
        last_step[0] = row["key"]

    for item in SEQUENCES[operation]:
        if item in by_position:
            add_slot(item, str(SLOT_LABELS[item]))
            add_gates(item, by_position[item])
        elif item == enums.DRPlanStages.BOOT:
            _boot(
                steps,
                by_position,
                boot_estimates,
                spec,
                add_gates,
                add_slot,
                add_step,
                findings,
            )
        else:
            add_step(_step(item, item, estimates.get(item)))

    findings += _level_conflicts(
        steps, by_position[enums.DRGatePositions.BEFORE_APPLICATIONS]
    )
    known = [
        row["estimate_seconds"]
        for row in rows
        if row["type"] == ROW_STEP and row["estimate_seconds"] is not None
    ]
    total = sum(known) if known else None
    if operation == enums.DRGateOperations.RECOVER and rto and total is not None:
        findings += _rto_findings(total, rto, operation_gates)
    return {
        "rto_seconds": rto,
        "total_seconds": total,
        "rows": rows,
        "slots": slots,
        "findings": findings,
    }


def _components_text(names) -> str:
    return ", ".join(names)


def _boot(
    steps, by_position, boot_estimates, spec, add_gates, add_slot, add_step, findings
):
    """The boot rows, with the before-level and before-applications gates
    and slots among them."""
    level_gates = {index: [] for index in range(len(steps) + 1)}
    for gate in by_position[enums.DRGatePositions.BEFORE_LEVEL]:
        index = recovery.level_index(steps, gate.level or 0)
        if index is None:
            index = len(steps)
            if gate.is_enabled:
                deepest = max((step["level"] for step in steps), default=0)
                findings.append(
                    _finding(
                        enums.DRPlanFindingCodes.MISSING_LEVEL,
                        WARNING,
                        ngettext(
                            "The boot has %(deepest)s level, not %(level)s: "
                            "gate %(gate)s stops after the last level, before "
                            "the application checks.",
                            "The boot has %(deepest)s levels, not %(level)s: "
                            "gate %(gate)s stops after the last level, before "
                            "the application checks.",
                            deepest,
                        )
                        % {"deepest": deepest, "level": gate.level, "gate": gate.title},
                        gate,
                    )
                )
        level_gates[index].append(gate)
    # One slot per level from 2, before the first step it stops at.
    level_slots = {index: [] for index in range(len(steps) + 1)}
    for level in sorted({step["level"] for step in steps if step["level"] >= 2}):
        names = [
            name
            for step in steps
            if step["level"] == level
            for name in step["components"]
        ]
        # The level is one of the steps', so it has an index.
        index = cast("int", recovery.level_index(steps, level))
        level_slots[index].append((level, names))
    split = recovery.applications_index(steps)
    applications = [
        name
        for step in steps[split:]
        if step["phase"] == recovery.PHASE_APPLICATIONS
        for name in step["components"]
    ]
    roles = recovery.has_roles(spec)
    for index in range(len(steps) + 1):
        for level, names in level_slots[index]:
            add_slot(
                enums.DRGatePositions.BEFORE_LEVEL,
                _("Before boot level %(level)s (%(components)s)")
                % {"level": level, "components": _components_text(names)},
                level,
            )
        add_gates(enums.DRGatePositions.BEFORE_LEVEL, level_gates[index])
        if index == split:
            if applications:
                label = _("Before the applications (%(components)s)") % {
                    "components": _components_text(applications)
                }
            elif not roles:
                label = _(
                    "Before the applications (the components have no roles: "
                    "after the whole boot)"
                )
            else:
                label = _(
                    "Before the applications (none is web or application: "
                    "after the whole boot)"
                )
            add_slot(enums.DRGatePositions.BEFORE_APPLICATIONS, label)
            found = by_position[enums.DRGatePositions.BEFORE_APPLICATIONS]
            add_gates(enums.DRGatePositions.BEFORE_APPLICATIONS, found)
            if not roles and steps and any(gate.is_enabled for gate in found):
                findings.append(
                    _finding(
                        enums.DRPlanFindingCodes.NO_ROLES,
                        INFO,
                        _(
                            "The components have no roles: the before-applications "
                            "gates stop after the whole boot, before the "
                            "application checks."
                        ),
                    )
                )
        if index < len(steps):
            step = steps[index]
            add_step(
                _step(
                    f"boot-{index + 1}",
                    enums.DRPlanStages.BOOT,
                    boot_estimates[index] if index < len(boot_estimates) else None,
                    level=step["level"],
                    phase=step["phase"],
                    components=step["components"],
                )
            )


def _level_conflicts(steps, applications_gates) -> list[dict]:
    """Boot levels win the boot order (§9.6): a component the applications
    do not need at a deeper level than the first web or application
    component would boot after it, so a before-applications gate cannot
    stop between the two and a DR service refuses the operation."""
    enabled = [gate for gate in applications_gates if gate.is_enabled]
    late = [step for step in steps if step["phase"] == recovery.PHASE_APPLICATIONS]
    if not enabled or not late:
        return []
    first = min(step["level"] for step in late)
    conflicts = sorted(
        (step["level"], name)
        for step in steps
        if step["phase"] == recovery.PHASE_INFRASTRUCTURE and step["level"] > first
        for name in step["components"]
    )
    if not conflicts:
        return []
    level, name = conflicts[0]
    message = _(
        "%(name)s boots at level %(level)s, after the applications at level "
        "%(first)s, so the gate cannot stop between them."
    ) % {"name": name, "level": level, "first": first}
    if len(conflicts) > 1:
        others = ", ".join(n for _level, n in conflicts[1:])
        message += " " + _("The same holds for %(others)s.") % {"others": others}
    return [
        _finding(enums.DRPlanFindingCodes.LEVEL_CONFLICT, ERROR, message, gate)
        for gate in enabled
    ]


def _rto_findings(total, rto, operation_gates) -> list[dict]:
    if total > rto:
        return [
            _finding(
                enums.DRPlanFindingCodes.OVER_RTO,
                WARNING,
                _("The steps alone take about %(total)s, more than the RTO of %(rto)s.")
                % {
                    "total": durations.normalize(total),
                    "rto": durations.normalize(rto),
                },
            )
        ]
    findings = []
    for gate in operation_gates:
        if gate.is_enabled and total + gate.timeout_seconds > rto:
            findings.append(
                _finding(
                    enums.DRPlanFindingCodes.TIMEOUT_OVER_RTO,
                    WARNING,
                    _(
                        "A recovery that waits at gate %(gate)s until its "
                        "timeout of %(timeout)s misses the RTO of %(rto)s."
                    )
                    % {
                        "gate": gate.title,
                        "timeout": durations.normalize(gate.timeout_seconds),
                        "rto": durations.normalize(rto),
                    },
                    gate,
                )
            )
    return findings


def _people_findings(environment, operation_gates) -> list[dict]:
    """Gates the infosystem's DR approvers are too few to clear."""
    enabled = [
        gate
        for gate in operation_gates
        if gate.is_enabled
        and gate.kind in (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET)
    ]
    if not enabled:
        return []
    approvers = (
        environment_permissions.roles_granting(
            environment, PermissionEnum.APPROVE_DR_GATE
        )
        .values("user_id")
        .distinct()
        .count()
    )
    findings = []
    for gate in enabled:
        if gate.kind == enums.DRGateKinds.APPROVAL:
            needed = gate.approvals_required
            if approvers < needed:
                findings.append(
                    _finding(
                        enums.DRPlanFindingCodes.NO_APPROVER,
                        ERROR,
                        ngettext(
                            "Gate %(gate)s needs %(needed)s DR approver; the "
                            "infosystem has %(approvers)s, and whoever requests "
                            "the operation does not count.",
                            "Gate %(gate)s needs %(needed)s distinct DR "
                            "approvers; the infosystem has %(approvers)s, and "
                            "whoever requests the operation does not count.",
                            needed,
                        )
                        % {
                            "gate": gate.title,
                            "needed": needed,
                            "approvers": approvers,
                        },
                        gate,
                    )
                )
        else:
            needed = gate.confirmations_required
            if approvers < needed:
                findings.append(
                    _finding(
                        enums.DRPlanFindingCodes.NO_CUSTODIAN,
                        ERROR,
                        ngettext(
                            "Gate %(gate)s needs %(needed)s custodian to "
                            "confirm each secret; the infosystem has "
                            "%(approvers)s DR approver(s) to act as custodians.",
                            "Gate %(gate)s needs %(needed)s custodians to "
                            "confirm each secret; the infosystem has "
                            "%(approvers)s DR approver(s) to act as custodians.",
                            needed,
                        )
                        % {
                            "gate": gate.title,
                            "needed": needed,
                            "approvers": approvers,
                        },
                        gate,
                    )
                )
    return findings


def plan_for(
    environment: models.InfosystemEnvironment,
    operation: str,
    profile: models.DRProfile | None = None,
) -> dict:
    """The plan of ``operation`` for the infosystem now: on the package an
    operation would restore, else the infosystem as it is; the policy's
    first profile's target unless ``profile`` is given."""
    policy = models.DRPolicy.objects.filter(environment=environment).first()
    if profile is None and policy is not None:
        profile = policy.profiles.first()
    descriptor = profile.capability if profile and profile.capability else None
    package = recovery.latest_package(environment)
    manifest, problems = _manifest(environment, policy, package)
    operation_gates = gates.of_policy(policy, operation, include_disabled=True)
    result = derive(
        operation,
        manifest,
        operation_gates,
        descriptor,
        policy.rto_seconds if policy else None,
        recovery.measure(environment, package),
    )
    reason = _availability(environment, policy, operation)
    findings = [
        _finding(enums.DRPlanFindingCodes.UNSUPPORTED, ERROR, problem)
        for problem in problems
    ]
    if reason:
        findings.append(
            _finding(
                enums.DRPlanFindingCodes.UNSUPPORTED,
                INFO if operation == enums.DRGateOperations.FAILBACK else WARNING,
                reason,
            )
        )
    findings += _people_findings(environment, operation_gates)
    result["findings"] = findings + result["findings"]
    return {
        "operation": operation,
        "available": not reason,
        "unavailable_reason": reason,
        **result,
    }
