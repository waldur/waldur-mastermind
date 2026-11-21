from celery import shared_task

from waldur_core.core import features

from . import bindings, enums, models


@shared_task(name="waldur_mastermind.infosystem.reevaluate_bindings")
def reevaluate_bindings():
    """Catch whatever the resource save handler missed: bulk updates,
    imports and changes made while side effects were off."""
    if not features.is_enabled(enums.FEATURE):
        return
    for infosystem in models.Infosystem.objects.all().iterator():
        bindings.sync_infosystem(infosystem)
