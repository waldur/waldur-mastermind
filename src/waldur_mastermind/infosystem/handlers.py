from django.db import transaction

from waldur_core.core.middleware import get_skip_side_effects
from waldur_mastermind.marketplace import models as marketplace_models

from . import bindings, models


def update_bindings_on_resource_save(sender, instance, created=False, **kwargs):
    """Bind a resource its components select, and end the bindings it no
    longer fits, once the save that changed it has committed."""
    if get_skip_side_effects():
        return
    resource_id = instance.pk

    def update():
        resource = (
            marketplace_models.Resource.objects.filter(pk=resource_id)
            .select_related("project", "offering", "plan")
            .first()
        )
        if resource is None:
            return
        customer_id = resource.project.customer_id
        if not (
            models.Binding.objects.filter(resource=resource).exists()
            or models.Component.objects.filter(
                infosystem__customer_id=customer_id
            ).exists()
        ):
            return
        bindings.sync_resource(resource)

    transaction.on_commit(update)
