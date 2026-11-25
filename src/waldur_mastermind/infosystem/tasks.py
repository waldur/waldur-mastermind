from celery import shared_task

from waldur_core.core import features

from . import bindings, enums, models
from .drim import builtin, protocol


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


@shared_task(name="waldur_mastermind.infosystem.fail_stale_dr_operations")
def fail_stale_dr_operations():
    """Fail the DR operations whose DR service fell silent long ago."""
    if not (
        features.is_enabled(enums.FEATURE)
        and features.is_enabled(enums.DISASTER_RECOVERY)
    ):
        return
    protocol.fail_stale()
