"""What the resources of an offering refuse to have changed under them, for
the catalog actions that would change it (``marketplace.dependents``).

Registered in ``MarketplaceConfig.ready()``. Each refusal holds for staff too:
it is what keeps the resources' billing and limits consistent, or a promise
the offering made to its consumers.
"""

from django.utils.translation import gettext as _

from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models

Changes = dependents.Changes
Resource = resources_models.Resource


def _live():
    return Resource.objects.exclude(state=ResourceStates.TERMINATED)


def _refusal(summary):
    return dependents.Dependent(summary, blocks_staff=True)


def provider(change, obj, user=None):
    if change == Changes.OFFERING_DELETED:
        return _offering_deleted(obj)
    if change == Changes.COMPONENT_REMOVED:
        return _component_removed(obj)
    if change == Changes.BILLING_MODE_SWITCHED:
        return _billing_mode_switched(obj)
    if change == Changes.PLAN_UNIT_CHANGED:
        return _plan_unit_changed(obj)
    if change == Changes.OPTION_UNPAIRED:
        return _option_unpaired(obj)
    return None


def _offering_deleted(offering):
    # The offering promised its consumers not to go while they use it.
    if not LifecyclePluginOptions.of(offering).restrict_deletion_with_active_resources:
        return None
    if not _live().filter(offering=offering).exists():
        return None
    return _refusal(
        _(
            "Offering cannot be deleted since it has active resources and "
            "deletion restriction is enabled."
        )
    )


def _component_removed(component):
    # Any resource of the offering, terminated ones included.
    if not Resource.objects.filter(offering_id=component.offering_id).exists():
        return None
    return _refusal(
        _("The component %s cannot be removed because it is already used")
        % component.name
    )


def _billing_mode_switched(offering):
    # Switching under resources past creation would leave their billing
    # inconsistent.
    if (
        not Resource.objects.filter(offering=offering)
        .exclude(state__in=[ResourceStates.CREATING, ResourceStates.TERMINATED])
        .exists()
    ):
        return None
    return _refusal(
        _(
            "Cannot switch billing mode while there are active resources. "
            "All resources must be terminated first."
        )
    )


def _plan_unit_changed(plan):
    if not Resource.objects.filter(plan=plan).exists():
        return None
    return _refusal(_("Unit cannot be changed while resources use this plan."))


def _option_unpaired(option):
    """Without the pairing, a value changed after ordering stops counting and
    the resource's limits would fall back to the ordered value on their next
    change, without an order for it."""
    resources = (
        _live()
        .filter(offering=option.offering, options__has_key=option.name)
        .only("options", "attributes")
    )
    changed = sum(
        1
        for resource in resources
        if str(resource.options.get(option.name))
        != str((resource.attributes or {}).get(option.name))
    )
    if not changed:
        return None
    return _refusal(
        _(
            "Option %(name)s cannot be removed or re-paired: "
            "%(count)s resource(s) hold a value changed since "
            "ordering, which their limits are calculated from."
        )
        % {"name": option.name, "count": changed}
    )
