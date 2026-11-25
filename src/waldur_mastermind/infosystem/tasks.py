from celery import shared_task
from django.db.models import Q

from waldur_core.core import features

from . import bindings, enums, models
from .drim import builtin, gates, protection, protocol, validation


@shared_task(name="waldur_mastermind.infosystem.reevaluate_bindings")
def reevaluate_bindings():
    """Catch whatever the resource save handler missed: bulk updates,
    imports and changes made while side effects were off."""
    if not features.is_enabled(enums.FEATURE):
        return
    for infosystem in models.Infosystem.objects.all().iterator():
        bindings.sync_infosystem(infosystem)


@shared_task(name="waldur_mastermind.infosystem.run_builtin_dr_operation")
def run_builtin_dr_operation(operation_uuid: str):
    """The built-in DR service picking up an operation enqueued for it."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    builtin.run(operation_uuid)


@shared_task(name="waldur_mastermind.infosystem.check_dr_rpo")
def check_dr_rpo():
    """Report each infosystem whose newest DR package is older than its
    RPO, once per breach, and its end."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    # A retired infosystem keeps no objective.
    for policy in (
        models.DRPolicy.objects.filter(
            Q(rpo_seconds__isnull=False) | Q(rpo_breach_reported_since__isnull=False)
        )
        .exclude(infosystem__state=enums.InfosystemStates.RETIRED)
        .iterator()
    ):
        protection.check(policy)


@shared_task(name="waldur_mastermind.infosystem.fail_stale_dr_operations")
def fail_stale_dr_operations():
    """Fail the DR operations whose DR service fell silent long ago."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    protocol.fail_stale()


@shared_task(name="waldur_mastermind.infosystem.schedule_dr_validations")
def schedule_dr_validations():
    """Validate the newest package of each infosystem whose policy asks for
    it every so often, once the interval has passed since the last one."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    validation.schedule()


@shared_task(name="waldur_mastermind.infosystem.check_dr_gate_timeouts")
def check_dr_gate_timeouts():
    """Fail each recovery that waited at a gate past the gate's timeout,
    with reason input-timeout."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    gates.expire()
