"""Enqueueing DR operations for an infosystem."""

from __future__ import annotations

from django.db import transaction
from rest_framework import exceptions

from .. import enums, models, tasks
from .. import permissions as infosystem_permissions
from . import manifest as manifest_module

NO_DR_SERVICE = (
    "No DR service in the infosystem's team: an external DR service needs a "
    "team member with a role that lets it execute DR operations."
)


def has_dr_service(infosystem: models.Infosystem) -> bool:
    return infosystem_permissions.dr_service_roles(infosystem).exists()


def dr_service_row(infosystem: models.Infosystem) -> dict:
    """The pre-flight row saying whether an external DR service can pick
    the operation up."""
    if has_dr_service(infosystem):
        return {
            "area": "service",
            "item": "DR service",
            "support": "faithful",
            "why": "a team member acts as the external DR service",
        }
    return {
        "area": "service",
        "item": "DR service",
        "support": "unsupported",
        "why": NO_DR_SERVICE,
    }


def policy_of(infosystem: models.Infosystem) -> models.DRPolicy:
    try:
        return infosystem.dr_policy
    except models.DRPolicy.DoesNotExist:
        raise exceptions.ValidationError(
            {"infosystem": "The infosystem has no DR policy yet."}
        )


def enqueue(
    infosystem: models.Infosystem, operation: str, user, parameters: dict | None = None
) -> models.DROperation:
    """A new operation for the policy's DR service. A backup freezes the
    manifest as it is now: the package describes the system as it was."""
    policy = policy_of(infosystem)
    if operation not in (enums.DROperations.BACKUP,):
        raise exceptions.ValidationError(
            {"operation": f"{operation} is not available yet."}
        )
    if policy.store is None:
        raise exceptions.ValidationError(
            {"store": "The DR policy names no package store."}
        )
    if policy.executor == enums.DRExecutors.AGENT and not has_dr_service(infosystem):
        raise exceptions.ValidationError({"executor": NO_DR_SERVICE})
    try:
        manifest = manifest_module.build(infosystem)
    except manifest_module.ManifestError as e:
        raise exceptions.ValidationError({"manifest": e.problems})
    with transaction.atomic():
        # The policy row serializes enqueues of one infosystem: locking the
        # busy operations alone locks nothing when there are none, and two
        # requests would each see a free queue.
        models.DRPolicy.objects.select_for_update().get(pk=policy.pk)
        busy = models.DROperation.objects.filter(
            infosystem=infosystem,
            state__in=(
                enums.DRStates.PENDING,
                enums.DRStates.RUNNING,
                enums.DRStates.WAITING_INPUT,
            ),
        )
        if busy.exists():
            raise exceptions.ValidationError(
                {"operation": "Another DR operation of this infosystem is running."}
            )
        created = models.DROperation.objects.create(
            infosystem=infosystem,
            operation=operation,
            parameters=parameters or {},
            manifest=manifest,
            executor=policy.executor,
            requested_by=user,
        )
    if created.executor == enums.DRExecutors.BUILTIN:
        transaction.on_commit(
            lambda: tasks.run_builtin_dr_operation.delay(created.uuid.hex)
        )
    return created
