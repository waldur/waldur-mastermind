"""Gates: where a recovery stops for people.

A DR policy lists its gates, each at a position in the recovery. The
manifest a recovery carries names them in ``spec.recovery.gates`` and renders
their instructions as ``metadata.runbook``. The DR service pauses at a gate by
reporting ``state-changed`` to WAITING_INPUT with ``instructionsRef:
manifest:gates/<id>``; the portal opens a gate run and records who approves,
confirms or completes it. Once the gate's requirement is met, the run is
cleared and the operation's command says so in its ``gates`` section, which
the polling DR service reads before it moves on. A gate nobody clears before
its deadline fails the recovery with ``input-timeout``.

A recovery is held to its gates as they were when it was requested: the
operation keeps a snapshot of each (``DROperation.gate_specs``) and its runs
open from that snapshot, never from the policy's gates as they are now, so
editing or deleting a gate can neither strand a recovery nor loosen it.

What crosses into the manifest and the command stays inside the §9.5
boundary: ids, positions, kinds, titles, counts and secret names, never a
secret value or a person.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework import exceptions

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum

from .. import enums, models
from .. import permissions as infosystem_permissions
from . import timeline

INSTRUCTIONS_PREFIX = "manifest:gates/"
GATE_ID = re.compile(r"^[0-9a-f]{32}$")

POSITION_TEXT = {
    enums.DRGatePositions.BEFORE_TRANSFER: "before the transfer",
    enums.DRGatePositions.AFTER_RESTORE: "after the volumes are restored",
    enums.DRGatePositions.BEFORE_APPLICATIONS: "before the application checks",
    enums.DRGatePositions.BEFORE_HANDOVER: "before the hand-over",
}

REQUESTER_REFUSED = "Whoever requested a recovery may not act at its gates."

ACTION_FOR_KIND = {
    enums.DRGateActionKinds.APPROVE: enums.DRGateKinds.APPROVAL,
    enums.DRGateActionKinds.CONFIRM: enums.DRGateKinds.SECRET,
    enums.DRGateActionKinds.COMPLETE: enums.DRGateKinds.MANUAL,
}


def ordered(gates) -> list[models.DRGate]:
    """Gates in the order a recovery passes them: by position, then by
    their order among the policy's gates."""
    return sorted(
        gates,
        key=lambda gate: (
            enums.DRGatePositions.ALL.index(gate.position),
            gate.order,
            gate.created or timezone.now(),
            gate.pk or 0,
        ),
    )


def of_policy(policy) -> list[models.DRGate]:
    if policy is None or not policy.pk:
        return []
    return ordered(policy.gates.all())


def gate_id(gate: models.DRGate) -> str:
    return gate.uuid.hex


def manifest_entry(gate: models.DRGate) -> dict:
    """The gate as ``spec.recovery.gates`` names it: what the DR service
    needs to know where to pause, and nothing of who clears it."""
    entry = {
        "id": gate_id(gate),
        "position": gate.position,
        "kind": gate.kind,
        "title": gate.title,
        "timeoutSeconds": gate.timeout_seconds,
    }
    if gate.kind == enums.DRGateKinds.APPROVAL:
        entry["approvalsRequired"] = gate.approvals_required
    if gate.kind == enums.DRGateKinds.SECRET:
        entry["secrets"] = list(gate.secret_names or [])
        entry["confirmationsRequired"] = gate.confirmations_required
    return entry


def _requirement(gate: models.DRGate) -> str:
    where = POSITION_TEXT[gate.position]
    if gate.kind == enums.DRGateKinds.APPROVAL:
        count = gate.approvals_required
        people = "approver" if count == 1 else "approvers"
        return f"Approval by {count} DR {people}, {where}."
    if gate.kind == enums.DRGateKinds.SECRET:
        names = ", ".join(gate.secret_names or [])
        count = gate.confirmations_required
        people = "custodian" if count == 1 else "custodians"
        return f"{count} {people} confirm each of {names}, {where}."
    return f"Manual step, {where}."


def runbook(gates) -> str:
    """The runbook shown at WAITING_INPUT, from the gates in order."""
    sections = []
    for number, gate in enumerate(gates, start=1):
        lines = [f"## {number}. {gate.title}", "", _requirement(gate)]
        if gate.instructions.strip():
            lines += ["", gate.instructions.strip()]
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def apply(manifest: dict, gates) -> dict:
    """``manifest`` with its runbook and recovery gates rendered from
    ``gates``; without gates, with neither."""
    metadata = manifest.setdefault("metadata", {})
    spec = manifest.setdefault("spec", {})
    gates = list(gates)
    if gates:
        metadata["runbook"] = runbook(gates)
        spec["recovery"] = {"gates": [manifest_entry(gate) for gate in gates]}
    else:
        metadata.pop("runbook", None)
        spec.pop("recovery", None)
    return manifest


def manifest_gates(manifest: dict | None) -> list[dict]:
    return (((manifest or {}).get("spec") or {}).get("recovery") or {}).get(
        "gates"
    ) or []


def run_spec(gate: models.DRGate) -> dict:
    """What the gate asked for when the recovery reached it."""
    return {
        "title": gate.title,
        "kind": gate.kind,
        "position": gate.position,
        "instructions": gate.instructions,
        "approvals_required": gate.approvals_required,
        "secret_names": list(gate.secret_names or []),
        "confirmations_required": gate.confirmations_required,
        "owner_role": gate.owner_role,
        "timeout_seconds": gate.timeout_seconds,
    }


def snapshot(gates) -> dict:
    """What each gate asks for, by its manifest id, as a recovery keeps it
    from the moment it is requested."""
    return {gate_id(gate): run_spec(gate) for gate in gates}


def active_recovery_exists(infosystem) -> bool:
    """Whether a recovery of the infosystem is under way."""
    return (
        models.DROperation.objects.filter(
            infosystem=infosystem, operation=enums.DROperations.RECOVER
        )
        .exclude(state__in=enums.DRStates.TERMINAL)
        .exists()
    )


def required_count(spec: dict) -> int:
    kind = spec.get("kind")
    if kind == enums.DRGateKinds.APPROVAL:
        return spec.get("approvals_required") or 1
    if kind == enums.DRGateKinds.SECRET:
        return (spec.get("confirmations_required") or 1) * len(
            spec.get("secret_names") or []
        )
    return 1


def referenced_gate(instructions_ref: str) -> str | None:
    """The gate id of ``manifest:gates/<id>``, if that is what it is."""
    if not instructions_ref or not instructions_ref.startswith(INSTRUCTIONS_PREFIX):
        return None
    ref = instructions_ref[len(INSTRUCTIONS_PREFIX) :]
    return ref if GATE_ID.match(ref) else None


def _emit(run: models.DRGateRun, event_type, message):
    operation = run.operation
    infosystem = operation.infosystem
    spec = run.spec
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "infosystem": infosystem,
            "customer": infosystem.customer,
            "operation_uuid": operation.uuid.hex,
            "gate_uuid": run.gate_ref,
            "gate_title": spec.get("title", ""),
            "gate_kind": spec.get("kind", ""),
            "gate_position": spec.get("position", ""),
            "required": required_count(spec),
        },
        scopes=[infosystem, infosystem.customer],
    )


def open_run(operation: models.DROperation, ref: str) -> models.DRGateRun | None:
    """Open the run of the gate ``ref`` for a recovery reporting
    WAITING_INPUT there, once, from the gate as the recovery's own snapshot
    has it; None for any other operation, or when the recovery's manifest
    names no such gate. Called with the operation locked."""
    if operation.operation != enums.DROperations.RECOVER:
        return None
    if not any(entry.get("id") == ref for entry in manifest_gates(operation.manifest)):
        return None
    spec = (operation.gate_specs or {}).get(ref)
    if not spec:
        return None
    # Only a link for the record: the gate may have been changed or deleted
    # since, and the run follows the snapshot either way.
    gate = models.DRGate.objects.filter(
        policy__infosystem_id=operation.infosystem_id, uuid=ref
    ).first()
    now = timezone.now()
    run, created = models.DRGateRun.objects.get_or_create(
        operation=operation,
        gate_ref=ref,
        defaults={
            "gate": gate,
            "spec": dict(spec),
            "opened_at": now,
            "deadline": now
            + timedelta(
                seconds=spec.get("timeout_seconds")
                or models.DEFAULT_GATE_TIMEOUT_SECONDS
            ),
        },
    )
    if created:
        _emit(
            run,
            EventType.DR_GATE_WAITING,
            "Recovery of infosystem {infosystem_name} waits at gate {gate_title}.",
        )
    return run


def _met(run: models.DRGateRun, infosystem) -> bool:
    """Whether the run's requirement is met. Approvals and confirmations count
    only from people who still hold the approver role when counted: one whose
    role was revoked after acting no longer counts."""
    spec = run.spec
    kind = spec.get("kind")
    actions = list(run.actions.all())
    if kind in (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET):
        approvers = set(
            infosystem_permissions.roles_granting(
                infosystem, PermissionEnum.APPROVE_DR_GATE
            ).values_list("user_id", flat=True)
        )
        actions = [a for a in actions if a.user_id in approvers]
    if kind == enums.DRGateKinds.APPROVAL:
        approvers = {a.user_id for a in actions if a.kind == "approve"}
        return len(approvers) >= (spec.get("approvals_required") or 1)
    if kind == enums.DRGateKinds.SECRET:
        needed = spec.get("confirmations_required") or 1
        return all(
            len({a.user_id for a in actions if a.secret_name == name}) >= needed
            for name in spec.get("secret_names") or []
        )
    return any(a.kind == enums.DRGateActionKinds.COMPLETE for a in actions)


def pending_run(operation: models.DROperation, ref: str) -> models.DRGateRun:
    run = models.DRGateRun.objects.filter(operation=operation, gate_ref=ref).first()
    if run is None or run.state != enums.DRGateRunStates.PENDING:
        raise exceptions.ValidationError(
            {"gate": "The recovery is not waiting at this gate."}
        )
    return run


def act(
    operation: models.DROperation,
    user,
    ref: str,
    kind: str,
    secret_name: str = "",
    comment: str = "",
) -> models.DRGateRun:
    """Record ``user`` approving, confirming a secret or completing a step
    at the gate ``ref``, and clear the gate once its requirement is met.
    The caller has checked that ``user`` may act there."""
    with transaction.atomic():
        locked = models.DROperation.objects.select_for_update().get(pk=operation.pk)
        run = (
            models.DRGateRun.objects.select_for_update()
            .filter(operation=locked, gate_ref=ref)
            .first()
        )
        if (
            run is None
            or run.state != enums.DRGateRunStates.PENDING
            or locked.state in enums.DRStates.TERMINAL
        ):
            raise exceptions.ValidationError(
                {"gate": "The recovery is not waiting at this gate."}
            )
        if run.deadline <= timezone.now():
            raise exceptions.ValidationError(
                {"gate": "The time to act at this gate has run out."}
            )
        spec = run.spec
        if spec.get("kind") != ACTION_FOR_KIND[kind]:
            raise exceptions.ValidationError(
                {"gate": f"This is a {spec.get('kind')} gate."}
            )
        if locked.requested_by_id == user.pk:
            raise exceptions.PermissionDenied(REQUESTER_REFUSED)
        if kind == enums.DRGateActionKinds.CONFIRM and secret_name not in (
            spec.get("secret_names") or []
        ):
            raise exceptions.ValidationError(
                {"secret_name": "This gate does not wait for that secret."}
            )
        if run.actions.filter(user=user, kind=kind, secret_name=secret_name).exists():
            raise exceptions.ValidationError(
                {"gate": "You have already done this at this gate."}
            )
        models.DRGateAction.objects.create(
            run=run,
            user=user,
            user_name=user.full_name or user.username,
            kind=kind,
            secret_name=secret_name,
            comment=comment,
        )
        if _met(run, locked.infosystem):
            run.state = enums.DRGateRunStates.CLEARED
            run.cleared_at = timezone.now()
            run.save(update_fields=["state", "cleared_at", "modified"])
            _emit(
                run,
                EventType.DR_GATE_CLEARED,
                "Gate {gate_title} of the recovery of infosystem "
                "{infosystem_name} is cleared.",
            )
    operation.refresh_from_db()
    return run


def expire(now=None) -> list[models.DRGateRun]:
    """Fail each recovery still waiting at a gate past its deadline with
    ``input-timeout``, once. A recovery the DR service has moved on from the
    gate is left alone."""
    now = now or timezone.now()
    expired = []
    candidates = models.DRGateRun.objects.filter(
        state=enums.DRGateRunStates.PENDING,
        deadline__lt=now,
        operation__state=enums.DRStates.WAITING_INPUT,
    ).values_list("pk", "operation_id")
    for pk, operation_id in list(candidates):
        with transaction.atomic():
            # The operation first, then the run: the order act() and the
            # event handler lock them in, so the two never wait on each other.
            operation = models.DROperation.objects.select_for_update().get(
                pk=operation_id
            )
            run = models.DRGateRun.objects.select_for_update(of=("self",)).get(pk=pk)
            if (
                run.state != enums.DRGateRunStates.PENDING
                or operation.state != enums.DRStates.WAITING_INPUT
                or referenced_gate(operation.instructions_ref) != run.gate_ref
            ):
                continue
            run.state = enums.DRGateRunStates.TIMED_OUT
            run.save(update_fields=["state", "modified"])
            operation.state = enums.DRStates.FAILED
            operation.reason_code = enums.DRReasonCodes.INPUT_TIMEOUT
            operation.finished_at = now
            timeline.record_termination(
                operation,
                enums.DREvents.FAILED,
                enums.DRReasonCodes.INPUT_TIMEOUT,
                enums.DRFailureCauses.GATE_TIMED_OUT,
                gate=run.gate_ref,
            )
            operation.save(
                update_fields=[
                    "state",
                    "reason_code",
                    "finished_at",
                    "last_seq",
                    "modified",
                ]
            )
            run.operation = operation
            _emit(
                run,
                EventType.DR_GATE_TIMED_OUT,
                "Nobody cleared gate {gate_title} in time: the recovery of "
                "infosystem {infosystem_name} failed.",
            )
            expired.append(run)
    return expired


def command_gates(operation: models.DROperation) -> list[dict]:
    """The ``gates`` section of a recovery's command: each gate of its
    manifest with its state now, so a polling DR service learns when the
    gate it waits at is cleared."""
    runs = {run.gate_ref: run for run in operation.gate_runs.all()}
    result = []
    for entry in manifest_gates(operation.manifest):
        run = runs.get(entry.get("id"))
        result.append(
            {
                "id": entry.get("id"),
                "position": entry.get("position"),
                "kind": entry.get("kind"),
                "state": run.state if run else enums.DRGateRunStates.PENDING,
                "clearedAt": run.cleared_at.isoformat()
                if run and run.cleared_at
                else None,
            }
        )
    return result


def progress(run: models.DRGateRun, now=None) -> dict:
    """A gate run as the gate card shows it: who has acted, against what it
    needs, and how long it has waited of its limit."""
    now = now or timezone.now()
    spec = run.spec
    actions = list(run.actions.all())
    end = run.cleared_at or (
        run.deadline if run.state == enums.DRGateRunStates.TIMED_OUT else now
    )
    approvals = [a for a in actions if a.kind == enums.DRGateActionKinds.APPROVE]
    completions = [a for a in actions if a.kind == enums.DRGateActionKinds.COMPLETE]
    kind = spec.get("kind")
    return {
        "uuid": run.uuid.hex,
        "gate": run.gate_ref,
        "title": spec.get("title", ""),
        "kind": kind,
        "position": spec.get("position", ""),
        "instructions": spec.get("instructions", ""),
        "state": run.state,
        "opened_at": run.opened_at,
        "deadline": run.deadline,
        "cleared_at": run.cleared_at,
        "waited_seconds": max(0, int((end - run.opened_at).total_seconds())),
        "timeout_seconds": spec.get("timeout_seconds"),
        "approvals_given": len(approvals),
        "approvals_required": spec.get("approvals_required")
        if kind == enums.DRGateKinds.APPROVAL
        else 0,
        "approvers": [a.user_name for a in approvals],
        "confirmations": [
            {
                "secret_name": name,
                "given": len(
                    [
                        a
                        for a in actions
                        if a.kind == enums.DRGateActionKinds.CONFIRM
                        and a.secret_name == name
                    ]
                ),
                "required": spec.get("confirmations_required") or 1,
                "confirmed_by": [
                    a.user_name
                    for a in actions
                    if a.kind == enums.DRGateActionKinds.CONFIRM
                    and a.secret_name == name
                ],
            }
            for name in (spec.get("secret_names") or [])
        ]
        if kind == enums.DRGateKinds.SECRET
        else [],
        "owner_role": spec.get("owner_role", ""),
        "completed_by": completions[0].user_name if completions else "",
    }


def viewer(
    run: models.DRGateRun,
    operation: models.DROperation,
    request,
    is_approver: bool | None = None,
) -> dict:
    """What the caller may do at this gate run, and why not, by the rules the
    gate actions enforce, so a client never has to guess from names.
    ``is_approver``, when the caller has worked it out for the infosystem
    already, saves asking again for every run."""
    user = request.user
    spec = run.spec
    kind = spec.get("kind")
    done = [a for a in run.actions.all() if a.user_id == user.pk]
    result = {"can_act": False, "secrets": [], "reason": ""}
    if (
        run.state != enums.DRGateRunStates.PENDING
        or operation.state in enums.DRStates.TERMINAL
    ):
        result["reason"] = "The recovery is not waiting at this gate."
        return result
    if run.deadline <= timezone.now():
        result["reason"] = "The time to act at this gate has run out."
        return result
    if operation.requested_by_id == user.pk:
        result["reason"] = REQUESTER_REFUSED
        return result
    if kind in (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET):
        if is_approver is None:
            is_approver = infosystem_permissions.is_gate_approver(
                request, operation.infosystem
            )
        if not is_approver:
            result["reason"] = (
                "Only the infosystem's DR approvers may act at this gate."
            )
            return result
    if kind == enums.DRGateKinds.APPROVAL:
        if any(a.kind == enums.DRGateActionKinds.APPROVE for a in done):
            result["reason"] = "You have already approved this gate."
        else:
            result["can_act"] = True
    elif kind == enums.DRGateKinds.SECRET:
        confirmed = {
            a.secret_name for a in done if a.kind == enums.DRGateActionKinds.CONFIRM
        }
        result["secrets"] = [
            name for name in (spec.get("secret_names") or []) if name not in confirmed
        ]
        result["can_act"] = bool(result["secrets"])
        if not result["can_act"]:
            result["reason"] = "You have confirmed every secret this gate waits for."
    elif kind == enums.DRGateKinds.MANUAL:
        role = spec.get("owner_role")
        allowed = (
            infosystem_permissions.holds_role(user, operation.infosystem, role)
            if role
            else infosystem_permissions.can(
                request, PermissionEnum.UPDATE_INFOSYSTEM, operation.infosystem
            )
        )
        if not allowed:
            result["reason"] = (
                "Only the step's owners may mark it done."
                if role
                else "Only the infosystem's managers may mark this step done."
            )
        else:
            result["can_act"] = True
    return result
