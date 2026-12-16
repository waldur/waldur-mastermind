from functools import partial

from django.db import transaction

from waldur_mastermind.marketplace import model_lists

from . import key_models, service, tasks
from .options import ApiKeysPluginOptions


def update_api_keys_on_resource_models_change(
    sender, instance, created=False, **kwargs
):
    """Send a resource's keys the models its changed selection leaves them."""
    if created or not instance.tracker.has_changed("options"):
        return
    offering = instance.offering
    before = key_models.allowed(
        offering.plugin_options,
        offering.resource_options,
        instance.tracker.previous("options"),
    )
    service.resource_models_changed(
        instance, before, model_lists.offered_models(offering)
    )


def update_api_keys_when_offering_models_change(
    sender, instance, created=False, **kwargs
):
    """Schedule an update of the offering's API keys when its settings change their models.

    Their models change when key management is turned on, the models option
    becomes or stops being a multiple choice, or models are added to or
    removed from its choices. Turning key management off sends nothing: its
    keys take no governed command.

    The keys are looked at by a task once the save commits, one resource at a
    time, so the save neither waits for them nor holds their locks.
    """
    if (
        created
        or not ApiKeysPluginOptions.of(instance).enable_api_key_provisioning
        or not (
            instance.tracker.has_changed("plugin_options")
            or instance.tracker.has_changed("resource_options")
        )
    ):
        return
    plugin_options = instance.tracker.previous("plugin_options")
    resource_options = instance.tracker.previous("resource_options")
    if (
        not ApiKeysPluginOptions.from_dict(plugin_options).enable_api_key_provisioning
        or key_models.narrows(plugin_options, resource_options)
        != key_models.narrows_keys(instance)
        or not key_models.same_choices(
            model_lists.offered(resource_options),
            model_lists.offered_models(instance),
        )
    ):
        transaction.on_commit(
            partial(
                tasks.send_offering_api_key_models.delay,
                instance.uuid.hex,
                plugin_options,
                resource_options,
            )
        )


def revoke_api_keys_of_deleted_user(sender, instance, **kwargs):
    """Withdraw the API keys assigned to a user before the account is deleted.

    The deletion clears their assignee, which would share each with the
    whole project while the departed person's copy still works.
    """
    service.revoke_keys_of_deleted_user(instance)
