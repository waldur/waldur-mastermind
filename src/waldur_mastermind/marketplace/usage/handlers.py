from django.db import transaction
from django.db.models import F

from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog.models import Offering, OfferingComponent
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OfferingStates,
    ResourceStates,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import tasks as usage_tasks
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.marketplace.usage.models import (
    ComponentDailyUsage,
    ComponentUsage,
)


def update_category_quota_when_offering_is_created(
    sender, instance: Offering, created=False, **kwargs
):
    """Update category quota when an offering is created or its state changes."""

    def get_delta():
        if created:
            if instance.state == OfferingStates.ACTIVE:
                return 1
        else:
            if instance.tracker.has_changed("state"):
                if instance.state == OfferingStates.ACTIVE:
                    return 1
                elif instance.tracker.previous("state") == OfferingStates.ACTIVE:
                    return -1

    delta = get_delta()
    if delta:
        instance.category.add_quota_usage("offering_count", delta)


def update_category_quota_when_offering_is_deleted(
    sender, instance: Offering, **kwargs
):
    """Update category quota when an offering is deleted."""
    if instance.state == OfferingStates.ACTIVE:
        instance.category.add_quota_usage("offering_count", -1)


def sync_current_usages_from_component_usage(
    sender, instance: usage_models.ComponentUsage, **kwargs
):
    """Update resource.current_usages for the saved component.

    Triggered on every ComponentUsage save. Uses the latest record
    (by billing_period) for the component that was just saved, and
    updates only that entry in current_usages.

    Replaces the pattern where each backend handler manually set
    current_usages — that approach caused stale values because the
    snapshot was never reset across period boundaries.
    """
    resource = instance.resource
    component_type = instance.component.type

    # The map holds every component, but the in-memory resource may be stale:
    # one request can save rows through different Resource instances (a fresh
    # lazy load for an updated row, the caller's object for a created one), and
    # concurrent reports race the same way. Writing the whole stale map back
    # would revert other components, so re-read it under a row lock and change
    # only this component's entry. The latest row is read under the same lock
    # so that two reports for one component cannot store the older value last.
    with transaction.atomic():
        # no_key: a plain FOR UPDATE would also block, and deadlock against,
        # concurrent inserts of rows referencing this resource (they take
        # FOR KEY SHARE), such as another report creating its ComponentUsage.
        locked = Resource.objects.select_for_update(no_key=True).get(pk=resource.pk)
        # A month may hold one row per plan period after a plan switch; the
        # row of the latest period is the current one.
        latest = (
            usage_models.ComponentUsage.objects.filter(
                resource=resource, component=instance.component
            )
            .order_by("-billing_period", F("plan_period__start").desc(nulls_last=True))
            .first()
        )
        if not latest:
            return

        new_value = float(latest.usage)
        current = dict(locked.current_usages or {})
        if current.get(component_type) != new_value:
            current[component_type] = new_value
            locked.current_usages = current
            locked.save(update_fields=["current_usages"])
    resource.current_usages = current


def evaluate_usage_limit_on_usage_report(
    sender, instance: ComponentUsage, created=False, **kwargs
):
    """Pause or downscale a resource when reported usage reaches a component limit.

    Enqueued on every ComponentUsage save; the async task is a no-op unless the
    offering opts in via plugin_options["action_on_usage_limit"]. Runs on commit
    so the just-saved usage is visible to the period aggregation.
    """
    if not (created or instance.tracker.has_changed("usage")):
        return
    component = instance.component
    resource = instance.resource
    if component.billing_type == BillingTypes.LIMIT:
        # The limit is the per-resource limit when set, otherwise the
        # component's limit_amount. Without any limit the outcome cannot change.
        if usage_utils.get_effective_component_limit(resource, component) is None:
            return
    elif component.billing_type == BillingTypes.USAGE:
        # A usage-based component restricts only through its spending limits.
        if not (resource.spending_limits or {}).get(component.type):
            return
    else:
        return
    _schedule_usage_limit_evaluation(resource)


def evaluate_usage_limit_on_daily_usage_report(
    sender, instance: ComponentDailyUsage, created=False, **kwargs
):
    """Re-evaluate a resource with spending limits when a day's usage changes.

    The month row derived from the days is saved too, but moving usage between
    days changes a day or week figure without changing the month.
    """
    if not (created or instance.tracker.has_changed("usage")):
        return
    resource = instance.resource
    if not (resource.spending_limits or {}).get(instance.component.type):
        return
    _schedule_usage_limit_evaluation(resource)


def _schedule_usage_limit_evaluation(resource: Resource):
    action = LifecyclePluginOptions.of(resource.offering).action_on_usage_limit
    if action not in (UsageLimitAction.PAUSE, UsageLimitAction.DOWNSCALE):
        return

    # Local import mirrors the existing tasks imports in this module (avoids the
    # handlers <-> tasks import cycle).

    resource_id = resource.pk
    transaction.on_commit(
        lambda: usage_tasks.evaluate_usage_limit_restriction_task.delay(resource_id)
    )


def evaluate_usage_limit_on_component_change(
    sender, instance: OfferingComponent, created=False, **kwargs
):
    """Re-evaluate an offering's resources when a component's limit_amount changes.

    Raising the limit should lift an automatically applied restriction; lowering
    it may introduce one. Only relevant for offerings that opt in.
    """
    if created or not instance.tracker.has_changed("limit_amount"):
        return
    if instance.billing_type != BillingTypes.LIMIT:
        return
    action = LifecyclePluginOptions.of(instance.offering).action_on_usage_limit
    if action not in (UsageLimitAction.PAUSE, UsageLimitAction.DOWNSCALE):
        return

    resource_ids = list(
        Resource.objects.filter(offering=instance.offering)
        .exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))
        .values_list("pk", flat=True)
    )

    def _schedule():
        for resource_id in resource_ids:
            usage_tasks.evaluate_usage_limit_restriction_task.delay(resource_id)

    transaction.on_commit(_schedule)


def evaluate_usage_limit_on_resource_limit_change(
    sender, instance: Resource, created=False, **kwargs
):
    """Re-evaluate a resource's usage-limit restriction when its limits change.

    Lowering a per-resource limit may push reported usage over it (introducing a
    restriction); raising it should lift one previously applied here. Only
    relevant for offerings that opt in.
    """
    if created or not instance.tracker.has_changed("limits"):
        return
    action = LifecyclePluginOptions.of(instance.offering).action_on_usage_limit
    if action not in (UsageLimitAction.PAUSE, UsageLimitAction.DOWNSCALE):
        return

    resource_id = instance.pk
    transaction.on_commit(
        lambda: usage_tasks.evaluate_usage_limit_restriction_task.delay(resource_id)
    )


def evaluate_usage_limit_on_action_change(
    event: catalog_events.OfferingPluginOptionsChanged,
):
    """Re-evaluate an offering's resources when its action on usage limit changes.

    Subscribed in the transaction to
    ``catalog.events.OfferingPluginOptionsChanged``. Turning the action on
    restricts resources already over a limit, switching it moves their
    restriction to the new flag, and turning it off lifts the restrictions it
    applied, without waiting for the next usage report.
    """
    instance = event.offering
    previous = usage_utils.usage_limit_flag(event.previous_plugin_options)
    current = usage_utils.usage_limit_flag(instance.plugin_options)
    # Compared by the flag each sets: a missing, blank or unknown action is off.
    if previous == current:
        return

    resources = Resource.objects.filter(offering=instance).exclude(
        state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)
    )
    if current is None:
        # Turning it off changes only the resources it restricted.
        resources = resources.exclude(usage_limit_restriction="")
    resource_ids = list(resources.values_list("pk", flat=True))

    def _schedule():
        for resource_id in resource_ids:
            usage_tasks.evaluate_usage_limit_restriction_task.delay(resource_id)

    transaction.on_commit(_schedule)


def update_or_create_quotas(resource: Resource):
    components_map = resource.offering.get_limit_components(resource.plan)
    for key, value in resource.limits.items():
        component = components_map.get(key)
        if component:
            usage_models.ComponentQuota.objects.update_or_create(
                resource=resource, component=component, defaults={"limit": value}
            )
