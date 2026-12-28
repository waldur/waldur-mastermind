"""Enqueueing DR operations for an infosystem."""

from __future__ import annotations

from django.db import transaction
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from rest_framework import exceptions

from waldur_core.logging.enums import EventType

from .. import enums, log, models
from .. import permissions as environment_permissions
from . import gates
from . import manifest as manifest_module

NO_DR_SERVICE = gettext_lazy(
    "No DR service in the infosystem's team: an external DR service needs a "
    "team member with a role that lets it execute DR operations."
)


def has_dr_service(environment: models.InfosystemEnvironment) -> bool:
    return environment_permissions.dr_service_roles(environment).exists()


def dr_service_row(environment: models.InfosystemEnvironment) -> dict:
    """The pre-flight row saying whether an external DR service can pick
    the operation up."""
    if has_dr_service(environment):
        return {
            "area": "service",
            "item": _("DR service"),
            "support": enums.DRSupportLevels.FAITHFUL,
            "why": _("a team member acts as the external DR service"),
        }
    return {
        "area": "service",
        "item": _("DR service"),
        "support": enums.DRSupportLevels.UNSUPPORTED,
        "why": str(NO_DR_SERVICE),
    }


ACTIVE_STATES = (
    enums.DRStates.PENDING,
    enums.DRStates.RUNNING,
    enums.DRStates.WAITING_INPUT,
)


def package_to_validate(environment, revision: str | None) -> models.DRPackage | None:
    """The package of ``revision``, or the newest one a completed backup
    stored: one still being written is not validated."""
    packages = models.DRPackage.objects.filter(environment=environment)
    if revision:
        return packages.filter(revision=revision).first()
    return (
        packages.filter(operation__state=enums.DRStates.COMPLETED)
        .order_by("-created")
        .first()
    )


def policy_of(environment: models.InfosystemEnvironment) -> models.DRPolicy:
    try:
        return environment.dr_policy
    except models.DRPolicy.DoesNotExist:
        raise exceptions.ValidationError(
            {"environment": _("The infosystem has no DR policy yet.")}
        )


def enqueue(
    environment: models.InfosystemEnvironment,
    operation: str,
    user,
    parameters: dict | None = None,
) -> models.DROperation:
    """A new operation for the policy's DR service. A backup freezes the
    manifest as it is now: the package describes the system as it was. A
    validation names a stored package, the newest by default, and carries
    the manifest stored with it and the policy's validation gates. A
    recovery names one the same way, and carries its manifest with the
    policy's target profiles and recovery gates."""
    policy = policy_of(environment)
    parameters = dict(parameters or {})
    requested_profile = parameters.pop("profile", None)
    if requested_profile and operation != enums.DROperations.RECOVER:
        raise exceptions.ValidationError(
            {"profile": _("Only a recovery lands on a target profile.")}
        )
    if operation not in (
        enums.DROperations.BACKUP,
        enums.DROperations.VALIDATE,
        enums.DROperations.RECOVER,
    ):
        raise exceptions.ValidationError(
            {
                "operation": _("%(operation)s is not available yet.")
                % {"operation": operation}
            }
        )
    target = None
    if operation == enums.DROperations.RECOVER:
        if not policy.profiles.exists():
            raise exceptions.ValidationError(
                {
                    "profiles": _(
                        "A recovery needs a target: the DR policy names no profile."
                    )
                }
            )
        target = (
            policy.profiles.filter(uuid=requested_profile).first()
            if requested_profile
            else policy.profiles.first()
        )
        if target is None:
            raise exceptions.ValidationError(
                {"profile": _("Not one of the DR policy's target profiles.")}
            )
    if policy.store is None:
        raise exceptions.ValidationError(
            {"store": _("The DR policy names no package store.")}
        )
    if (
        operation == enums.DROperations.BACKUP
        and policy.store.encryption in enums.UNSUPPORTED_DR_ENCRYPTION
    ):
        raise exceptions.ValidationError(
            {"store": enums.UNSUPPORTED_DR_ENCRYPTION_MESSAGE}
        )
    if not has_dr_service(environment):
        raise exceptions.ValidationError({"dr_services": NO_DR_SERVICE})
    if operation in (enums.DROperations.VALIDATE, enums.DROperations.RECOVER):
        revision = parameters.get("revision")
        package = package_to_validate(environment, revision)
        if package is None:
            raise exceptions.ValidationError(
                {
                    "revision": _("No package of revision %(revision)s.")
                    % {"revision": revision}
                    if revision
                    else _("No complete package to %(operation)s yet.")
                    % {"operation": operation}
                }
            )
        parameters = {"revision": package.revision}
        gate_specs = {}
        if package.index_checksum:
            parameters["indexChecksum"] = package.index_checksum
        # The package as captured, with the gates the operation stops at
        # as the policy has them now; a recovery also with its target.
        operation_gates = gates.of_policy(policy, operation)
        manifest = manifest_module.for_operation(
            package, policy, operation, operation_gates
        )
        # The operation is held to the gates as they are now.
        gate_specs = gates.snapshot(operation_gates)
        if operation == enums.DROperations.RECOVER and target is not None:
            parameters["profile"] = manifest_module.slug(target.name, "profile")
    else:
        gate_specs = {}
        try:
            manifest = manifest_module.build(environment)
        except manifest_module.ManifestError as e:
            raise exceptions.ValidationError({"manifest": e.problems})
    with transaction.atomic():
        # The policy row serializes enqueues of one infosystem: locking the
        # busy operations alone locks nothing when there are none, and two
        # requests would each see a free queue.
        models.DRPolicy.objects.select_for_update().get(pk=policy.pk)
        busy = models.DROperation.objects.filter(
            environment=environment, state__in=ACTIVE_STATES
        )
        if busy.exists():
            raise exceptions.ValidationError(
                {"operation": _("Another DR operation of this infosystem is running.")}
            )
        created = models.DROperation.objects.create(
            environment=environment,
            operation=operation,
            parameters=parameters,
            manifest=manifest,
            gate_specs=gate_specs,
            # The store is fixed with the operation: the policy may name
            # another one while it runs, and the package stays where it went.
            store=policy.store,
            requested_by=user,
        )
        log.emit(
            environment,
            EventType.DR_OPERATION_REQUESTED,
            "A {operation_kind} of infosystem {infosystem_name} has been requested.",
            **log.operation_context(created),
        )
    return created
