from celery import shared_task
from django.db.models import Q

from . import bindings, dependencies, enums, gating, models
from .drim import gates, protection, protocol, validation


@shared_task(name="waldur_mastermind.infosystem.reevaluate_bindings")
def reevaluate_bindings():
    """Catch whatever the resource events missed: resources that erred
    before they were ever in service, deleted resources, bulk updates,
    imports and changes made while side effects were off."""
    if not gating.is_on_for_anyone(enums.FEATURE):
        return
    for environment in models.InfosystemEnvironment.objects.all().iterator():
        bindings.sync_environment(environment)


@shared_task(name="waldur_mastermind.infosystem.check_dr_rpo")
def check_dr_rpo():
    """Report each infosystem whose newest DR package is older than its
    RPO, once per breach, and its end."""
    if not gating.is_on_for_anyone(enums.DISASTER_RECOVERY):
        return
    # A retired infosystem keeps no objective.
    for policy in (
        models.DRPolicy.objects.filter(
            Q(rpo_seconds__isnull=False) | Q(rpo_breach_reported_since__isnull=False)
        )
        .exclude(environment__state=enums.InfosystemStates.RETIRED)
        .iterator()
    ):
        protection.check(policy)


@shared_task(name="waldur_mastermind.infosystem.fail_stale_dr_operations")
def fail_stale_dr_operations():
    """Fail the DR operations whose DR service fell silent long ago."""
    if not gating.is_on_for_anyone(enums.DISASTER_RECOVERY):
        return
    protocol.fail_stale()


@shared_task(name="waldur_mastermind.infosystem.schedule_dr_validations")
def schedule_dr_validations():
    """Validate the newest package of each infosystem whose policy asks for
    it every so often, once the interval has passed since the last one."""
    if not gating.is_on_for_anyone(enums.DISASTER_RECOVERY):
        return
    validation.schedule()


@shared_task(name="waldur_mastermind.infosystem.check_dr_gate_timeouts")
def check_dr_gate_timeouts():
    """Fail each recovery that waited at a gate past the gate's timeout,
    with reason input-timeout."""
    if not gating.is_on_for_anyone(enums.DISASTER_RECOVERY):
        return
    gates.expire()


@shared_task(name="waldur_mastermind.infosystem.redetect_dependencies")
def redetect_dependencies(environment_uuid):
    """Detect an environment's dependencies again after a security-group
    change: new suggestions, and tracked ones marked or cleared as the rules
    admit them (see dependencies.update_backing)."""
    environment = models.InfosystemEnvironment.objects.filter(
        uuid=environment_uuid
    ).first()
    if environment is not None:
        dependencies.detect_for_environment(environment)
