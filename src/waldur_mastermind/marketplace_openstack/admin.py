"""OpenStack actions on the marketplace's resource admin.

Marketplace registers that admin and does not know this app, so
``MarketplaceOpenStackConfig.ready()`` adds them with ``add_resource_actions()``
and they exist exactly where marketplace_openstack is installed.
"""

from typing import TYPE_CHECKING, cast

from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from waldur_core.core.admin import ExecutorAdminAction
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models

from . import executors, tasks

if TYPE_CHECKING:
    from collections.abc import Callable

    class _ResourceAdmin(admin.ModelAdmin):
        """What marketplace's resource admin, not importable here, declares."""

        actions: list[Callable | str]
        extra_actions: list[Callable]


class RestoreLimits(ExecutorAdminAction):
    executor = executors.RestoreTenantLimitsExecutor
    short_description = "Restore Openstack limits"
    confirmation_description = "Openstack limits will be restored."
    confirmation = True

    def validate(self, resource):
        if resource.state != ResourceStates.OK:
            raise ValidationError(_("Resource has to be in OK state."))


restore_limits = RestoreLimits(name="restore_limits")


def create_resources_for_lost_instances_and_volumes(request):
    tasks.create_resources_for_lost_instances_and_volumes.delay()
    messages.info(
        request,
        _("Creating resources for lost instances and volumes has been scheduled."),
    )
    return redirect(reverse("admin:marketplace_resource_changelist"))


def add_resource_actions() -> None:
    """Add the actions to the registered resource admin.

    Called from ``ready()`` rather than at import: django.contrib.admin
    precedes this app, so autodiscovery has registered every admin by then
    whatever the order of the apps after it.
    """
    resource_admin = cast(
        "_ResourceAdmin", admin.site.get_model_admin(resources_models.Resource)
    )
    if restore_limits not in resource_admin.actions:
        resource_admin.actions = [*resource_admin.actions, restore_limits]
    if create_resources_for_lost_instances_and_volumes not in (
        resource_admin.extra_actions
    ):
        resource_admin.extra_actions = [
            *resource_admin.extra_actions,
            create_resources_for_lost_instances_and_volumes,
        ]
