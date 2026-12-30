import calendar
import datetime
import decimal
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, cast

from django.db import transaction
from django.db.models import (
    DateField,
    Exists,
    OuterRef,
    Q,
    Sum,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import utils as core_utils
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace import billing_mode, plugins
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.plugin_options import (
    LifecyclePluginOptions,
    OfferingResourceDisplayOptions,
)
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    USAGE_LIMIT_RESTRICTIONS,
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import spending_limits

logger = logging.getLogger(__name__)


def import_current_usages(
    resource, usages=None, hourly_accumulation=False
) -> dict[str, tuple[usage_models.ComponentUsage, decimal.Decimal]]:
    """Record the usages read from the backend.

    Returns, for every component accumulated hourly, its usage row and what this
    call added to it.
    """
    accumulated = {}
    now = timezone.now()
    date = now.date()
    if usages is None:
        usages = resource.current_usages

    resolved = billing_mode.resolve_for_resource(resource)

    for component_type, component_usage in usages.items():
        effective = resolved.get(component_type)
        if effective is None:
            logger.warning(
                "Skipping current usage synchronization because related "
                "OfferingComponent does not exist."
                "Resource ID: %s",
                resource.id,
            )
            continue
        offering_component = effective.component

        # Resolve with the datetime: plan periods open and close at the
        # switch instant, so on the day of a plan switch a date-based
        # lookup would still land on the previous period.
        plan_period = resources_utils.get_plan_period_for_billing(resource, now)
        billing_period = core_utils.month_start(date)

        use_accumulation = (
            hourly_accumulation and effective.billing_type == BillingTypes.USAGE
        )

        if use_accumulation:
            accumulated[component_type] = _accumulate_hourly_usage(
                resource,
                offering_component,
                component_usage,
                plan_period,
                billing_period,
                date,
                now,
            )
        else:
            _update_high_watermark_usage(
                resource,
                offering_component,
                component_usage,
                plan_period,
                billing_period,
                date,
            )
    return accumulated


def _mb_component_types(offering_type: str) -> frozenset[str]:
    """The types of the built-in components the offering type's plugin stores
    in MB and prices per GB (``Component.factor`` 1024); none for a type no
    installed plugin declares."""
    return frozenset(
        component.type
        for component in plugins.manager.get_components(offering_type)
        if component.factor == 1024
    )


def _get_current_usage_row(resource, offering_component, billing_period, plan_period):
    """The ComponentUsage row that the current report must update.

    Rows are identified by plan period as well as month: after a plan switch
    the pre-switch row stays attached to the old period (and is invoiced at
    that plan's prices) while a fresh row accumulates under the new one.
    Consecutive periods of the same plan within a month share one row, which
    the caller re-points to the current period. A legacy row without a plan
    period is adopted rather than duplicated, and deleted when it duplicates
    the current period's row. Rows of another plan are never touched.

    A report that resolves to no plan period (a date before any period of
    the resource) cannot be attributed to a plan, so the month keeps a
    single row: legacy duplicates are folded into it.
    """
    rows = usage_models.ComponentUsage.objects.filter(
        resource=resource,
        component=offering_component,
        billing_period=billing_period,
    )
    if plan_period is None:
        existing = rows.filter(plan_period__isnull=True).first() or rows.first()
        if existing is not None:
            rows.exclude(pk=existing.pk).delete()
        return existing
    existing = rows.filter(plan_period=plan_period).first()
    if existing is not None:
        rows.filter(plan_period__isnull=True).delete()
        return existing
    existing = rows.filter(plan_period__plan=plan_period.plan).first()
    if existing is not None:
        return existing
    return rows.filter(plan_period__isnull=True).first()


def _update_high_watermark_usage(
    resource, offering_component, component_usage, plan_period, billing_period, date
):
    """Original high-watermark logic: usage = max(new, existing)."""
    existing = _get_current_usage_row(
        resource, offering_component, billing_period, plan_period
    )
    if existing:
        existing.plan_period = plan_period
        existing.usage = max(component_usage, existing.usage)
        existing.save()
    else:
        usage_models.ComponentUsage.objects.create(
            resource=resource,
            component=offering_component,
            billing_period=billing_period,
            plan_period=plan_period,
            usage=component_usage,
            date=date,
        )


def _accumulate_hourly_usage(
    resource,
    offering_component,
    component_usage,
    plan_period,
    billing_period,
    date,
    now,
) -> tuple[usage_models.ComponentUsage, decimal.Decimal]:
    """Hourly accumulation: usage += current_value × hours_since_last_poll.

    Returns the usage row and what was added to it, as stored.
    """
    # Read last poll time from the persistent poll record
    poll_record = usage_models.ComponentUsagePollRecord.objects.filter(
        resource=resource,
        component=offering_component,
    ).first()

    if poll_record and poll_record.last_poll_time:
        elapsed_seconds = (now - poll_record.last_poll_time).total_seconds()
        elapsed_hours = min(elapsed_seconds / 3600.0, 24.0)
    else:
        # First poll for this resource+component — default to 1 hour
        elapsed_hours = 1.0

    increment = decimal.Decimal(str(component_usage)) * decimal.Decimal(
        str(elapsed_hours)
    )

    existing = _get_current_usage_row(
        resource, offering_component, billing_period, plan_period
    )
    previous_total = existing.usage if existing else decimal.Decimal(0)
    if existing:
        existing.plan_period = plan_period
        new_total = existing.usage + increment
        existing.usage = new_total
        existing.save()
    else:
        new_total = increment
        existing = usage_models.ComponentUsage.objects.create(
            resource=resource,
            component=offering_component,
            billing_period=billing_period,
            plan_period=plan_period,
            usage=new_total,
            date=date,
        )

    # Upsert the poll record for staff observability and next-poll timestamp
    usage_models.ComponentUsagePollRecord.objects.update_or_create(
        resource=resource,
        component=offering_component,
        defaults={
            "last_poll_time": now,
            "raw_usage": component_usage,
            "elapsed_hours": decimal.Decimal(str(round(elapsed_hours, 2))),
            "increment": increment,
            "accumulated_total": new_total,
            "billing_period": billing_period,
        },
    )
    # The column keeps two decimals.
    return existing, new_total.quantize(decimal.Decimal("0.01")) - previous_total


def _billing_period_date(value):
    """The date a DateField lookup compares billing_period with for ``value``."""
    field = cast(
        DateField, usage_models.ComponentUsage._meta.get_field("billing_period")
    )
    return field.get_prep_value(value)


def _in_usage_period(billing_period, effective_period) -> bool:
    """``billing_period`` falls in the period ``get_current_period_usage`` sums."""
    if effective_period in (None, LimitPeriods.MONTH):
        return billing_period == _billing_period_date(
            core_utils.month_start(datetime.date.today())
        )
    if effective_period == LimitPeriods.QUARTERLY:
        return (
            _billing_period_date(core_utils.get_current_quarter_start())
            <= billing_period
            <= _billing_period_date(core_utils.get_current_quarter_end())
        )
    if effective_period == LimitPeriods.ANNUAL:
        return billing_period.year >= datetime.date.today().year
    return True


def load_current_period_usages(resources) -> dict:
    """The ComponentUsage rows ``get_current_period_usage`` reads, per resource id.

    One query for a page of resources instead of one per component of each.
    Only this year's rows are loaded, except for the components that sum their
    whole history: so one such resource on a page does not pull in the history
    of every other resource and component on it.
    """
    resources = [
        resource
        for resource in resources
        if resource.plan
        and (
            resource.is_limit_based or shows_prepaid_limits_as_total(resource.offering)
        )
    ]
    if not resources:
        return {}
    whole_history_components = set()
    for resource in resources:
        whole_history_components |= _whole_history_component_ids(resource)
    usages = usage_models.ComponentUsage.objects.filter(
        Q(component_id__in=list(whole_history_components))
        | Q(billing_period__gte=datetime.date(datetime.date.today().year, 1, 1)),
        resource__in=resources,
    ).select_related("plan_period__plan")
    result = {resource.id: [] for resource in resources}
    for usage in usages:
        result[usage.resource_id].append(usage)
    return result


def _whole_history_component_ids(resource) -> set[int]:
    """The components of ``resource`` whose usage counts over its whole history.

    One with a total limit period, and a prepaid one on an offering that shows
    prepaid limits as a total.
    """
    resolved = billing_mode.resolve_for_resource(resource)
    prepaid_types = (
        get_prepaid_total_types(resource, resolved=resolved)
        if shows_prepaid_limits_as_total(resource.offering)
        else set()
    )
    return {
        effective.component.id
        for effective in resolved.components.values()
        if effective.type in prepaid_types
        or effective.limit_period
        not in (None, LimitPeriods.MONTH, LimitPeriods.QUARTERLY, LimitPeriods.ANNUAL)
    }


def get_current_period_usage(
    resource, limit_period=None, usages=None, component_types=None, resolved=None
):
    """Get per-component usage for a resource in the current period.

    Shared between the resource serializer (panel display) and the
    SLURM policy (QOS enforcement), ensuring both show the same numbers.

    Always queries ComponentUsage records as the source of truth.
    For each component, the effective period is determined by:
    1. The ``limit_period`` argument (if provided)
    2. The component's own ``limit_period`` field

    Args:
        resource: Marketplace Resource instance
        limit_period: Override period for all components.
            If None, each component's own limit_period is used.

        usages: The resource's ComponentUsage rows, as loaded for a page by
            ``load_current_period_usages``. Queried per component when omitted.
        component_types: Only these component types, when given.
        resolved: The resource's ``billing_mode`` resolution, when the caller
            already has it.

    Returns:
        dict[str, float]: Component type → aggregated usage amount
    """
    result = {}

    resolved = resolved or billing_mode.resolve_for_resource(resource)
    for effective in resolved.components.values():
        if component_types is not None and effective.type not in component_types:
            continue
        component = effective.component
        effective_period = limit_period or effective.limit_period

        if usages is not None:
            period_rows = [
                row
                for row in usages
                if row.component_id == component.id
                and _in_usage_period(row.billing_period, effective_period)
            ]
        else:
            period_rows = _query_period_usages(resource, component, effective_period)

        # After a switch between a usage plan and a limit plan the month holds
        # rows of both semantics (accumulated core-hours next to a peak core
        # count). Only rows billed the same way as the current plan count.
        rows = [
            row
            for row in period_rows
            if billing_mode.resolve_component(
                component, row.plan_period.plan if row.plan_period else resource.plan
            ).billing_type
            == effective.billing_type
        ]
        if effective.billing_type == BillingTypes.USAGE:
            # Accumulated usage: every row adds up, including the rows of
            # two plan periods that share one month after a plan switch.
            total = sum(row.usage for row in rows)
        else:
            # High-water mark: one peak per month, then summed over months.
            peaks = {}
            for row in rows:
                peaks[row.billing_period] = max(
                    peaks.get(row.billing_period, 0), row.usage
                )
            total = sum(peaks.values())

        result[component.type] = float(total)

    return result


def shows_prepaid_limits_as_total(offering) -> bool:
    """Whether ``offering`` shows its prepaid limits as one total."""
    return OfferingResourceDisplayOptions.of(offering).display_prepaid_limits_as_total


def get_prepaid_total_types(resource, resolved=None) -> set[str]:
    """The components shown as one total for the subscription.

    One-time prepaid components as billed under the resource's plan; a plan's
    billing mode can turn a prepaid offering component into a plain one.
    """
    resolved = resolved or billing_mode.resolve_for_resource(resource)
    return {
        effective.type
        for effective in resolved.components.values()
        if effective.billing_type == BillingTypes.ONE_TIME and effective.is_prepaid
    }


def get_prepaid_total_usage(resource, usages=None):
    """Usage of each prepaid component summed over the whole subscription.

    An offering with ``display_prepaid_limits_as_total`` shows a prepaid
    component's limit as the monthly figure times the months ordered, which is
    the single budget the SLURM site agent sets, so its usage has to cover the
    same span. Only the resource panel reads this; QoS enforcement keeps the
    component's own period through ``get_current_period_usage``.

    Only one-time prepaid components count, as resolved under the resource's
    plan: a limit component may be prepaid too, and its usage stays monthly.
    """
    resolved = billing_mode.resolve_for_resource(resource)
    prepaid_types = get_prepaid_total_types(resource, resolved=resolved)
    if not prepaid_types:
        return {}
    return get_current_period_usage(
        resource,
        limit_period=LimitPeriods.TOTAL,
        usages=usages,
        component_types=prepaid_types,
        resolved=resolved,
    )


def shows_order_period_totals(offering) -> bool:
    """Whether ``offering`` offers its resources' order-period totals."""
    return OfferingResourceDisplayOptions.of(offering).show_order_period_totals


# Limit periods the order-period view applies to: a monthly limit, or none set,
# which is read as monthly (see _query_period_usages).
ORDER_PERIOD_LIMIT_PERIODS = (None, "", LimitPeriods.MONTH)


def get_order_period_usage(resource) -> dict[str, float]:
    """Usage of each monthly limit component summed since the resource was created.

    An offering with ``show_order_period_totals`` lets the UI set this against
    the current limit times the months of the order, next to the usual
    per-period view. Each month counts with its peak, as for a total limit
    period. Prepaid components are left out: they have their own total view.

    Only components whose limit refills monthly are totalled: the UI multiplies
    the limit by months, which is wrong for a quarterly or annual limit, and a
    total limit already covers the whole order.
    """
    resolved = billing_mode.resolve_for_resource(resource)
    limit_types = {
        effective.type
        for effective in resolved.components.values()
        if effective.billing_type == BillingTypes.LIMIT
        and not effective.is_prepaid
        and effective.limit_period in ORDER_PERIOD_LIMIT_PERIODS
    }
    if not limit_types:
        return {}
    return get_current_period_usage(
        resource,
        limit_period=LimitPeriods.TOTAL,
        component_types=limit_types,
        resolved=resolved,
    )


def _query_period_usages(resource, component, effective_period):
    """The rows of ``component`` in its current period, queried for one resource."""
    usages = usage_models.ComponentUsage.objects.filter(
        resource=resource, component=component
    )

    if effective_period in (None, LimitPeriods.MONTH):
        month_start = core_utils.month_start(datetime.date.today())
        usages = usages.filter(billing_period=month_start)
    elif effective_period == LimitPeriods.QUARTERLY:
        quarter_start = core_utils.get_current_quarter_start()
        quarter_end = core_utils.get_current_quarter_end()
        usages = usages.filter(
            billing_period__gte=quarter_start, billing_period__lte=quarter_end
        )
    elif effective_period == LimitPeriods.ANNUAL:
        usages = usages.filter(billing_period__year__gte=datetime.date.today().year)
    elif effective_period == LimitPeriods.TOTAL:
        pass  # Sum all usages

    return usages.select_related("plan_period__plan")


def get_effective_component_limit(resource, component):
    """The limit reported usage is checked against for a LIMIT component.

    The per-resource limit (``resource.limits[component.type]``, set when the
    resource is ordered) takes precedence, falling back to the offering
    component's ``limit_amount``. Returns ``None`` when neither is set, or
    when the per-resource limit is -1, which billing treats as unlimited. An
    explicit per-resource limit of 0 is a real limit and is returned as 0; only
    an absent one falls back. A ``limit_amount`` of 0 still means "not set".
    """
    resource_limit = (resource.limits or {}).get(component.type)
    if resource_limit == -1:
        return None
    if resource_limit is not None:
        return resource_limit
    return component.limit_amount or None


def is_usage_over_limit_component_limit(resource):
    """Whether current-period reported usage reaches any limit component's limit.

    Only limit-based components (``billing_type == LIMIT``) are considered, and
    each is compared against its effective limit — the per-resource limit when
    set, otherwise the component's ``limit_amount`` (see
    ``get_effective_component_limit``). Uses ``get_current_period_usage`` so each
    component is compared over its own ``limit_period`` (month / quarter /
    annual / total).
    """
    period_usage = get_current_period_usage(resource)
    for effective in billing_mode.resolve_for_resource(resource).components.values():
        # Only components the resource's plan bills as limits are enforced:
        # under a usage plan the accumulated core-hours are not a quota.
        if effective.billing_type != BillingTypes.LIMIT:
            continue
        component = effective.component
        limit = get_effective_component_limit(resource, component)
        if limit is None:
            continue
        usage = period_usage.get(component.type, 0)
        # A zero limit is reached by any usage, but not by the absence of it.
        if usage > 0 and usage >= limit:
            return True
    return False


_USAGE_LIMIT_EVENT_TYPES = {
    ("paused", True): EventType.REQUEST_PAUSING,
    ("paused", False): EventType.RESET_PAUSING,
    ("downscaled", True): EventType.REQUEST_DOWNSCALING,
    ("downscaled", False): EventType.RESET_DOWNSCALING,
}


def _emit_usage_limit_event(
    resource, flag, applied, reached=None, opted_out=False, switched=False
):
    if switched:
        message = (
            "Resource {resource_name} has been "
            + ("unpaused" if flag == "paused" else "restored from downscaling")
            + " because its offering switched its action on usage limit."
        )
    elif opted_out:
        message = (
            "Resource {resource_name} has been "
            + ("unpaused" if flag == "paused" else "restored from downscaling")
            + " because its offering no longer acts on usage limits."
        )
    elif applied and reached:
        message = (
            "Resource {resource_name} has been "
            + ("paused" if flag == "paused" else "downscaled")
            + " because reported usage reached the "
            + event_logger.literal(spending_limits.describe(reached))
            + "."
        )
    elif applied:
        message = (
            "Resource {resource_name} has been "
            + ("paused" if flag == "paused" else "downscaled")
            + " because reported usage reached the component limit."
        )
    elif resource.spending_limits:
        # A spending limit lifts on its reset as well as when it is raised.
        message = (
            "Resource {resource_name} has been "
            + ("unpaused" if flag == "paused" else "restored from downscaling")
            + " because reported usage is under every limit again."
        )
    else:
        message = (
            "Resource {resource_name} has been "
            + ("unpaused" if flag == "paused" else "restored from downscaling")
            + " because reported usage dropped below the component limit."
        )
    event_logger.emit(
        message,
        event_type=_USAGE_LIMIT_EVENT_TYPES[(flag, applied)],
        event_context={"resource": resource},
        scopes=[resource, resource.project, resource.project.customer],
    )


def evaluate_usage_limit_restriction(resource):
    """Pause/downscale a resource when reported usage reaches a component limit.

    Enabled per offering via ``plugin_options["action_on_usage_limit"]``
    (``pause`` or ``downscale``). When the current-period reported usage of any
    component reaches or exceeds that component's ``limit_amount``, the matching
    flag (``paused`` or ``downscaled``) is set; when usage falls back below every
    limit, a restriction previously applied here is lifted. A restriction
    applied by hand is never touched, and a pause or downscale that the grace
    period or a policy holds is never lifted here — tracked via
    ``Resource.usage_limit_restriction``.

    A reached spending limit of a usage-based component restricts the resource
    the same way. While spending limits alone hold the restriction,
    ``Resource.usage_limit_resumes_at`` is when they have all reset.

    A restriction applied here is lifted once the offering stops acting on
    usage limits, and moved to the new flag once it switches action.
    """
    if resource.state in (
        ResourceStates.TERMINATING,
        ResourceStates.TERMINATED,
    ):
        return
    if (
        usage_limit_flag(resource.offering.plugin_options) is None
        and not resource.usage_limit_restriction
    ):
        return

    with transaction.atomic():
        locked = resources_models.Resource.objects.select_for_update().get(
            pk=resource.pk
        )
        # The action is read with the locked row: an evaluation scheduled by an
        # action change waits for one that read the previous action.
        flag = usage_limit_flag(locked.offering.plugin_options)
        if flag is None:
            limit_over, reached = False, []
        else:
            # Decided from the locked row: the caller's copy may predate a limit
            # change (a task loaded before set_spending_limits committed).
            limit_over = is_usage_over_limit_component_limit(locked)
            reached = spending_limits.reached_limits(locked)
        # Never true without a flag.
        over_limit = limit_over or bool(reached)
        # Only spending limits have a known reset to wait for; a limit-based
        # component's restriction lifts on the hourly re-evaluation.
        resumes_at = None if limit_over else spending_limits.resumes_at(reached)

        if (
            flag
            and over_limit
            and not locked.usage_limit_restriction
            and getattr(locked, flag)
            and not _automatic_flag_holds(locked, flag)
        ):
            # Already restricted by hand. Marking it would make the automatic
            # lift, which runs at every daily reset, undo that restriction.
            # A pause the grace period holds, or a flag a policy holds, is
            # marked: the lift below leaves it to them, and their own release
            # then keeps the flag set while the resource is over the limit.
            return
        if flag and over_limit and locked.usage_limit_restriction != flag:
            update_fields = {"usage_limit_restriction", "usage_limit_resumes_at"}
            stale = locked.usage_limit_restriction
            if stale:
                # Offering switched action while a resource carried the old
                # restriction (e.g. pause -> downscale): clear the old flag.
                if _flag_held_elsewhere(locked, stale):
                    # Kept until nothing else holds it; the periodic
                    # re-evaluation then makes the switch.
                    return
                if not flag_attribution.set_by_staff(locked, stale):
                    setattr(locked, stale, False)
                    update_fields.add(stale)
                    if flag_attribution.drop_entry(
                        locked, stale, flag_attribution.USAGE_LIMIT_SOURCE
                    ):
                        update_fields.add("attributes")
                    _emit_usage_limit_event(locked, stale, applied=False, switched=True)
                if getattr(locked, flag) and not _automatic_flag_holds(locked, flag):
                    # The new flag was set by hand. Marking it would make the
                    # automatic lift undo that restriction.
                    locked.usage_limit_restriction = ""
                    locked.usage_limit_resumes_at = None
                    locked.save(update_fields=list(update_fields))
                    return
            update_fields.add(flag)
            if not getattr(locked, flag):
                # Set here, not taken over from a policy or the grace period
                # that holds it already: their entry stays.
                flag_attribution.record_source(
                    locked, flag, flag_attribution.USAGE_LIMIT_SOURCE
                )
                update_fields.add("attributes")
            setattr(locked, flag, True)
            locked.usage_limit_restriction = flag
            locked.usage_limit_resumes_at = resumes_at
            locked.save(update_fields=list(update_fields))
            _emit_usage_limit_event(
                locked, flag, applied=True, reached=None if limit_over else reached
            )
        elif over_limit:
            if locked.usage_limit_resumes_at != resumes_at:
                # Still restricted, by other limits or until a later reset.
                locked.usage_limit_resumes_at = resumes_at
                locked.save(update_fields=["usage_limit_resumes_at"])
        elif locked.usage_limit_restriction:
            # Lifted under the flag it was applied with, which differs from
            # ``flag`` once the offering has switched or dropped its action.
            stale = locked.usage_limit_restriction
            if flag_attribution.set_by_staff(locked, stale):
                # Set again by staff since: the flag is theirs to lift.
                locked.usage_limit_restriction = ""
                locked.usage_limit_resumes_at = None
                locked.save(
                    update_fields=["usage_limit_restriction", "usage_limit_resumes_at"]
                )
                return
            if _flag_held_elsewhere(locked, stale):
                # The project grace period or a registered keeper (a policy
                # that fired after the limit restricted the resource) still
                # wants it restricted. The restriction is kept, so the periodic
                # re-evaluation lifts it once nothing else holds the resource.
                if locked.usage_limit_resumes_at is not None:
                    locked.usage_limit_resumes_at = None
                    locked.save(update_fields=["usage_limit_resumes_at"])
                return
            setattr(locked, stale, False)
            locked.usage_limit_restriction = ""
            locked.usage_limit_resumes_at = None
            flag_attribution.drop_entry(
                locked, stale, flag_attribution.USAGE_LIMIT_SOURCE
            )
            locked.save(
                update_fields=[
                    stale,
                    "usage_limit_restriction",
                    "usage_limit_resumes_at",
                    "attributes",
                ]
            )
            _emit_usage_limit_event(
                locked, stale, applied=False, opted_out=flag is None
            )
        elif locked.usage_limit_resumes_at is not None:
            locked.usage_limit_resumes_at = None
            locked.save(update_fields=["usage_limit_resumes_at"])


def usage_limit_flag(plugin_options) -> str | None:
    """The resource flag an offering's action on usage limit sets, or None."""
    action = LifecyclePluginOptions.from_dict(plugin_options).action_on_usage_limit
    return USAGE_LIMIT_RESTRICTIONS.get(action) if action is not None else None


def _flag_held_elsewhere(resource, flag) -> bool:
    """Whether the project grace period or a registered keeper wants ``flag`` set.

    Such policies leave a flag to the usage limit while it is marked on the
    resource, so the usage limit does not clear the flag while they want it.
    """
    if flag == "paused":
        return resources_utils.is_held_by_project_grace(resource) or any(
            keeper(resource) for keeper in resources_utils.PAUSE_KEEPERS
        )
    return any(keeper(resource) for keeper in resources_utils.DOWNSCALE_KEEPERS)


def _automatic_flag_holds(resource, flag) -> bool:
    """Whether the grace period or a registered keeper set ``resource``'s ``flag``.

    Such a flag is lifted by its own mechanism, which leaves it set while a
    usage-limit restriction is marked on the resource. The grace period is
    known by its marker rather than by the project's state, so a pause set by
    hand during the grace period still counts as manual. So does a flag staff
    set that a policy wants as well.
    """
    if flag_attribution.set_by_staff(resource, flag):
        return False
    if flag == "paused":
        return resource.paused_by_grace_period or any(
            keeper(resource) for keeper in resources_utils.PAUSE_KEEPERS
        )
    return any(keeper(resource) for keeper in resources_utils.DOWNSCALE_KEEPERS)


def filter_resources_for_usage_stats(
    resources, include_terminated=False, for_current_month=False
):
    """Narrow `resources` to the ones the stats endpoints aggregate.

    Terminated resources are left out unless `include_terminated` is set, and
    even then only those with usage in a period `get_components_usage_data`
    can count are kept: this month for `for_current_month`, else the current
    limit period of the usage's component, as `_in_usage_period` checks it.
    Older usage is never counted, so loading every resource the scope ever
    had would only cost time and memory.

    The component's own `limit_period` is used, not the one a plan's billing
    mode resolves to. A plan only ever narrows it to a month, so the rows
    kept here are a superset of the rows counted.
    """
    terminated = resources_models.Resource.States.TERMINATED
    if not include_terminated:
        return resources.exclude(state=terminated)
    today = datetime.date.today()
    this_month = Q(billing_period__year=today.year, billing_period__month=today.month)
    if for_current_month:
        in_period = this_month
    else:
        in_period = (
            Q(component__limit_period=LimitPeriods.MONTH) & this_month
            | Q(
                component__limit_period=LimitPeriods.QUARTERLY,
                billing_period__gte=_billing_period_date(
                    core_utils.get_current_quarter_start()
                ),
                billing_period__lte=_billing_period_date(
                    core_utils.get_current_quarter_end()
                ),
            )
            | Q(
                component__limit_period=LimitPeriods.ANNUAL,
                billing_period__year__gte=today.year,
            )
            | ~Q(
                component__limit_period__in=(
                    LimitPeriods.MONTH,
                    LimitPeriods.QUARTERLY,
                    LimitPeriods.ANNUAL,
                )
            )
        )
    with_usage = usage_models.ComponentUsage.objects.filter(in_period).values(
        "resource_id"
    )
    return resources.filter(~Q(state=terminated) | Q(id__in=with_usage))


def _load_usage_totals(resources, for_current_month) -> dict:
    """What each usage-billed component of ``resources`` reported in one month.

    Keyed by resource and component id: the usage and its billing period, for
    this month or else for the latest month reported. A plan switch leaves a
    row per plan period in its month; accumulated usage, so they add up.
    """
    usages = usage_models.ComponentUsage.objects.filter(
        resource__in=resources, component__billing_type=BillingTypes.USAGE
    )
    if for_current_month:
        today = datetime.date.today()
        usages = usages.filter(
            billing_period__year=today.year, billing_period__month=today.month
        )
    else:
        later = usage_models.ComponentUsage.objects.filter(
            resource=OuterRef("resource"),
            component=OuterRef("component"),
            billing_period__gt=OuterRef("billing_period"),
        )
        usages = usages.filter(~Exists(later))
    totals = {}
    for resource_id, component_id, usage, billing_period in usages.values_list(
        "resource_id", "component_id", "usage", "billing_period"
    ):
        key = (resource_id, component_id)
        total, _period = totals.get(key, (0, None))
        totals[key] = (total + usage, billing_period)
    return totals


@dataclass(frozen=True)
class _PlanPeriodRow:
    plan: billing_mode.PlanModeStub


@dataclass(frozen=True)
class _UsageRow:
    """What ``get_current_period_usage`` reads of a ComponentUsage.

    A scope's whole history can be tens of thousands of rows, and building
    that many model instances takes far longer than querying them.
    """

    component_id: int
    billing_period: datetime.date
    usage: decimal.Decimal
    plan_period: _PlanPeriodRow | None


def _load_limit_component_usages(resources, limit_period=None) -> dict:
    """The rows ``get_current_period_usage`` reads for the limit-billed
    components of ``resources``, per resource id.

    Unlike ``load_current_period_usages``, which serves the resource panel, it
    covers resources without a plan and leaves out other components. A plan
    only ever narrows a component's own limit period to a month, so the rows
    loaded by the own period are a superset of the rows counted.
    """
    usages = usage_models.ComponentUsage.objects.filter(
        resource__in=resources, component__billing_type=BillingTypes.LIMIT
    )
    today = datetime.date.today()
    if limit_period == LimitPeriods.MONTH:
        usages = usages.filter(billing_period=core_utils.month_start(today))
    else:
        usages = usages.filter(
            Q(billing_period__gte=datetime.date(today.year, 1, 1))
            | ~Q(
                component__limit_period__in=(
                    LimitPeriods.MONTH,
                    LimitPeriods.QUARTERLY,
                    LimitPeriods.ANNUAL,
                )
            )
        )
    result = defaultdict(list)
    for (
        resource_id,
        component_id,
        billing_period,
        usage,
        plan_period_id,
        mode,
    ) in usages.values_list(
        "resource_id",
        "component_id",
        "billing_period",
        "usage",
        "plan_period_id",
        "plan_period__plan__billing_mode",
    ):
        plan_period = (
            _PlanPeriodRow(billing_mode.PlanModeStub(mode)) if plan_period_id else None
        )
        result[resource_id].append(
            _UsageRow(component_id, billing_period, usage, plan_period)
        )
    return result


def get_components_usage_data(resources, for_current_month=False):
    """Aggregate per-component usage and limit stats across resources.

    Used by the Customer/Project stats endpoints. All usage data is
    sourced from ComponentUsage records (not current_usages snapshot).

    Child offerings (OpenStack VM/Volume sub-offerings) are excluded so that
    VPC-level allocation and individual-VM usage are not double-counted.
    OpenStack RAM and storage values are stored in MB; they are divided by
    1024 before returning so the caller always receives GB.

    Terminated resources (present only when the caller asked for them) never
    add to `limit`, which is the cap the scope holds now. Their usage counts
    over the same period as an active resource's, so a resource terminated
    earlier in a quarter or year still adds its usage of that period:
    a limit-billed component its usage in the component's limit period, and a
    usage-billed one its latest month, as long as that month lies in the
    component's current limit period, so that a resource gone for years does
    not keep its last month forever. A component with a total limit period
    has no such bound: its period is the whole history, so a terminated
    resource keeps its latest month there, as for a limit-billed one it keeps
    the sum of its history. Their share of `usage` and `limit_usage`
    is also reported as `usage_terminated` and `limit_usage_terminated`.
    """
    MB_COMPONENT_TYPES = _mb_component_types(OPENSTACK_TENANT_OFFERING)

    # Exclude child offerings (OpenStack VM/Volume) — their component usages
    # overlap with the parent tenant offering and must not be summed together.
    resources = resources.filter(offering__parent__isnull=True)

    offerings = catalog_models.Offering.objects.filter(
        id__in=resources.values_list("offering_id", flat=True)
    ).distinct()

    components = (
        catalog_models.OfferingComponent.objects.filter(offering__in=offerings)
        .select_related("offering")
        .distinct()
    )

    # Key by (component_type, billing_type) to avoid mixing usage and limit
    # components that share the same type name across different offerings.
    component_usage = defaultdict(float)
    component_limit = defaultdict(float)
    component_limit_usage = defaultdict(float)
    component_usage_terminated = defaultdict(float)
    component_limit_usage_terminated = defaultdict(float)

    # One query per relation for the whole scope; the loop below asks nothing.
    resources = list(resources.prefetch_related("offering__components", "plan"))
    usage_totals = _load_usage_totals(resources, for_current_month)
    limit_override = LimitPeriods.MONTH if for_current_month else None
    limit_usages = _load_limit_component_usages(resources, limit_override)

    for resource in resources:
        is_terminated = resource.state == resources_models.Resource.States.TERMINATED
        offering_components = resource.offering.components.all()
        usage_components = [
            c for c in offering_components if c.billing_type == BillingTypes.USAGE
        ]
        limit_components = [
            c for c in offering_components if c.billing_type == BillingTypes.LIMIT
        ]
        usage_types = {c.type for c in usage_components}

        for component_type, limit in resource.limits.items():
            if limit is None or is_terminated:
                continue
            # Assign limit to the correct billing_type bucket
            if component_type in usage_types:
                key = (component_type, BillingTypes.USAGE)
            else:
                key = (component_type, BillingTypes.LIMIT)
            component_limit[key] += float(limit)

        for component in usage_components:
            key = (component.type, BillingTypes.USAGE)
            usage, billing_period = usage_totals.get(
                (resource.id, component.id), (0, None)
            )
            total_usage = float(usage)
            if (
                billing_period
                and is_terminated
                and not _in_usage_period(billing_period, component.limit_period)
            ):
                total_usage = 0
            component_usage[key] += total_usage
            if is_terminated:
                component_usage_terminated[key] += total_usage

        if not limit_components:
            continue
        limit_period_usage = get_current_period_usage(
            resource,
            limit_period=limit_override,
            usages=limit_usages.get(resource.id, []),
            component_types={c.type for c in limit_components},
        )
        for component in limit_components:
            key = (component.type, BillingTypes.LIMIT)
            component_limit_usage[key] += limit_period_usage.get(component.type, 0)
            if is_terminated:
                component_limit_usage_terminated[key] += limit_period_usage.get(
                    component.type, 0
                )

    components_data: dict[tuple[str, str], dict[str, Any]] = {}
    # Track keys whose values need MB→GB conversion (OpenStack offerings only).
    # Only marked when the first-writing component belongs to an OpenStack tenant
    # offering, so a non-OpenStack offering that happens to share the same
    # (type, billing_type) key is never incorrectly divided by 1024.
    openstack_mb_keys: set[tuple[str, str]] = set()
    for component in components:
        key = (component.type, component.billing_type)
        if key not in components_data:
            components_data[key] = {
                "type": component.type,
                "name": component.name,
                "description": component.description,
                "measured_unit": component.measured_unit,
                "billing_type": component.billing_type,
                "usage": component_usage.get(key, 0),
                "limit_usage": component_limit_usage.get(key, 0),
                "usage_terminated": component_usage_terminated.get(key, 0),
                "limit_usage_terminated": component_limit_usage_terminated.get(key, 0),
                "limit": component_limit.get(key, None),
                "offering_name": component.offering.name,
                "offering_uuid": component.offering.uuid.hex,
            }
            if (
                component.offering.type == OPENSTACK_TENANT_OFFERING
                and component.type in MB_COMPONENT_TYPES
            ):
                openstack_mb_keys.add(key)

    # OpenStack persists RAM and storage in MB; convert to GB for the caller.
    for key in openstack_mb_keys:
        data = components_data[key]
        data["usage"] = round(data["usage"] / 1024, 2)
        data["limit_usage"] = round(data["limit_usage"] / 1024, 2)
        data["usage_terminated"] = round(data["usage_terminated"] / 1024, 2)
        data["limit_usage_terminated"] = round(data["limit_usage_terminated"] / 1024, 2)
        if data["limit"] is not None:
            data["limit"] = round(data["limit"] / 1024, 2)
        if data["measured_unit"] == "MB":
            data["measured_unit"] = "GB"

    return list(components_data.values())


def _resolve_period_bounds(limit_period, today=None, period_offset=0):
    """Return (start_date, end_date, label) for the given limit period.

    `start`/`end` are inclusive `date` objects suitable for filtering
    `ComponentUsage.billing_period` (which is always the first day of the
    month). `TOTAL` returns (None, None, "Total") to mean "no time bound".

    `period_offset` shifts the window backward by N periods — 0 is the
    current period, -1 the previous, etc. TOTAL ignores the offset since
    there is no concept of a "previous lifetime".
    """
    today = today or datetime.date.today()

    if limit_period == LimitPeriods.QUARTERLY:
        # Build the current quarter from today, then rewind by `offset` quarters.
        current_q = (today.month - 1) // 3 + 1
        target_q = current_q + period_offset
        target_year = today.year
        # Normalize quarter into [1, 4], rolling year as needed.
        while target_q < 1:
            target_q += 4
            target_year -= 1
        while target_q > 4:
            target_q -= 4
            target_year += 1
        start_month = (target_q - 1) * 3 + 1
        start = datetime.date(target_year, start_month, 1)
        end_month = start_month + 2
        last_day = calendar.monthrange(target_year, end_month)[1]
        end = datetime.date(target_year, end_month, last_day)
        return start, end, f"Q{target_q} {target_year}"

    if limit_period == LimitPeriods.ANNUAL:
        target_year = today.year + period_offset
        return (
            datetime.date(target_year, 1, 1),
            datetime.date(target_year, 12, 31),
            str(target_year),
        )

    if limit_period == LimitPeriods.TOTAL:
        return None, None, "Total"

    # MONTH or unspecified — shift the month back by `offset` months.
    target_year = today.year
    target_month = today.month + period_offset
    while target_month < 1:
        target_month += 12
        target_year -= 1
    while target_month > 12:
        target_month -= 12
        target_year += 1
    start = datetime.date(target_year, target_month, 1)
    label = start.strftime("%b %Y")
    return start, start, label


def _earliest_usage_window_start(components, period_offset=0):
    """Earliest billing period any of `components` can show usage from.

    Covers each component's own limit period shifted by `period_offset`, and
    for monthly components also the rolling six months the timeseries widens
    them to. None when a component counts lifetime usage (TOTAL).
    """
    today = datetime.date.today()
    starts = []
    for limit_period in {c.limit_period or LimitPeriods.MONTH for c in components}:
        if limit_period == LimitPeriods.TOTAL:
            return None
        start, _, _ = _resolve_period_bounds(limit_period, today, period_offset)
        starts.append(start)
        if limit_period == LimitPeriods.MONTH:
            six_months_back, _, _ = _resolve_period_bounds(
                LimitPeriods.MONTH, today, -5
            )
            starts.append(six_months_back)
    return min(starts) if starts else None


def narrow_terminated_to_usage_window(resources, period_offset=0):
    """Keep live resources, and terminated ones only if they can contribute.

    The per-offering views only count usage inside each component's limit
    period, so a terminated resource with no usage since the earliest such
    period adds nothing; leaving it out keeps an organization's whole
    history from being loaded. Lifetime (TOTAL) components keep every
    terminated resource that reported any usage.
    """
    components = catalog_models.OfferingComponent.objects.filter(
        offering_id__in=resources.values("offering_id")
    ).only("limit_period")
    start = _earliest_usage_window_start(components, period_offset)
    usage = usage_models.ComponentUsage.objects.filter(resource=OuterRef("pk"))
    if start is not None:
        usage = usage.filter(billing_period__gte=start)
    return resources.filter(
        ~Q(state=resources_models.Resource.States.TERMINATED) | Exists(usage)
    )


def get_components_usage_data_per_offering(resources):
    """Aggregate per-component usage and limit stats per offering.

    One row per (offering, component_type, billing_type). Each row's
    `usage` / `limit_usage` is computed using the offering's own
    `limit_period` — quarterly offerings report quarter-to-date,
    yearly report year-to-date, total report lifetime, monthly report
    current month. The current period bounds are returned alongside
    each row so callers can render period-correct labels.

    Child offerings (OpenStack VM/Volume sub-offerings) are excluded to
    prevent double-counting with the parent tenant offering.
    OpenStack RAM and storage values are stored in MB; they are divided
    by 1024 before returning so the caller always receives GB.

    Terminated resources, when present, are left out of `limit`; their share
    of the period's usage is reported as `usage_terminated` /
    `limit_usage_terminated`.
    """
    today = datetime.date.today()
    MB_COMPONENT_TYPES = _mb_component_types(OPENSTACK_TENANT_OFFERING)

    # Exclude child offerings (OpenStack VM/Volume) — same rationale as
    # get_components_usage_data: VPC-level and VM-level usages must not be summed.
    resources = resources.filter(offering__parent__isnull=True)

    resources_by_offering = defaultdict(list)
    for resource in resources:
        resources_by_offering[resource.offering_id].append(resource)

    if not resources_by_offering:
        return []

    components = (
        catalog_models.OfferingComponent.objects.filter(
            offering_id__in=list(resources_by_offering.keys())
        )
        .select_related("offering")
        .distinct()
    )

    rows = []
    for component in components:
        offering = component.offering
        offering_resources = resources_by_offering.get(offering.id, [])
        if not offering_resources:
            continue

        period_start, period_end, period_label = _resolve_period_bounds(
            component.limit_period or LimitPeriods.MONTH, today
        )

        # A subquery rather than the Python list, so the IDs stay in SQL.
        usage_qs = usage_models.ComponentUsage.objects.filter(
            resource__in=resources.filter(offering_id=offering.id),
            component=component,
        )
        if period_start is not None:
            usage_qs = usage_qs.filter(billing_period__gte=period_start)
        if period_end is not None:
            usage_qs = usage_qs.filter(billing_period__lte=period_end)
        totals = usage_qs.aggregate(
            total=Sum("usage"),
            terminated=Sum(
                "usage",
                filter=Q(resource__state=resources_models.Resource.States.TERMINATED),
            ),
        )
        period_usage = float(totals["total"] or 0)
        period_usage_terminated = float(totals["terminated"] or 0)

        # An offering used only by terminated resources that reported nothing
        # in this period has nothing to show.
        if not period_usage and all(
            r.state == resources_models.Resource.States.TERMINATED
            for r in offering_resources
        ):
            continue

        limit_value = _sum_offering_limits(offering_resources, component.type)

        usage = limit_usage = 0.0
        usage_terminated = limit_usage_terminated = 0.0
        if component.billing_type == BillingTypes.USAGE:
            usage = period_usage
            usage_terminated = period_usage_terminated
        elif component.billing_type == BillingTypes.LIMIT:
            limit_usage = period_usage
            limit_usage_terminated = period_usage_terminated

        # OpenStack persists RAM and storage in MB; convert to GB for the caller.
        measured_unit = component.measured_unit
        if (
            offering.type == OPENSTACK_TENANT_OFFERING
            and component.type in MB_COMPONENT_TYPES
        ):
            usage = round(usage / 1024, 2)
            limit_usage = round(limit_usage / 1024, 2)
            usage_terminated = round(usage_terminated / 1024, 2)
            limit_usage_terminated = round(limit_usage_terminated / 1024, 2)
            if limit_value is not None:
                limit_value = round(limit_value / 1024, 2)
            if measured_unit == "MB":
                measured_unit = "GB"

        rows.append(
            {
                "type": component.type,
                "name": component.name,
                "description": component.description,
                "measured_unit": measured_unit,
                "billing_type": component.billing_type,
                "usage": usage,
                "limit_usage": limit_usage,
                "usage_terminated": usage_terminated,
                "limit_usage_terminated": limit_usage_terminated,
                "limit": limit_value,
                "offering_name": offering.name,
                "offering_uuid": offering.uuid.hex,
                "limit_period": component.limit_period,
                "current_period_label": period_label,
                "current_period_start": period_start,
                "current_period_end": period_end,
            }
        )

    return rows


def _select_offering_component(offering, component_type=None):
    """Pick the component the chart should track.

    LIMIT-billed components are preferred since they're the ones a cap is
    meaningful against. If `component_type` is given, narrow to that type
    first. Returns None if the offering has no matching component.
    """
    components = list(offering.components.all())
    if component_type:
        components = [c for c in components if c.type == component_type]
    if not components:
        return None
    return next(
        (c for c in components if c.billing_type == BillingTypes.LIMIT),
        components[0],
    )


def _sum_offering_limits(resources, component_type):
    """Sum per-resource limits for one component type across the queryset.

    Terminated resources are skipped: the cap is what the scope holds now.
    Returns the float total, or None if no resource declared a limit for
    that component type (so the caller can render "no cap" rather than 0).
    """
    total = 0.0
    any_limit = False
    for resource in resources:
        if resource.state == resources_models.Resource.States.TERMINATED:
            continue
        limit_val = (resource.limits or {}).get(component_type)
        if limit_val is None:
            continue
        try:
            total += float(limit_val)
            any_limit = True
        except (TypeError, ValueError):
            continue
    return total if any_limit else None


def _offering_usage_envelope(
    offering, component, period_start, period_end, period_label, today, limit
):
    """Common metadata block shared by the timeseries and by-project payloads."""
    return {
        "offering_uuid": offering.uuid.hex,
        "offering_name": offering.name,
        "type": component.type,
        "name": component.name,
        "measured_unit": component.measured_unit,
        "billing_type": component.billing_type,
        "limit_period": component.limit_period,
        "limit": limit,
        "current_period_label": period_label,
        "current_period_start": period_start,
        "current_period_end": period_end,
        "today": today,
    }


def get_offering_usage_timeseries(
    resources, offering, component_type=None, period_offset=0
):
    """Return monthly usage buckets for an offering's component.

    `resources` should already be scoped to a customer/project and to
    the given offering. Buckets cover the component's current
    `limit_period` (quarter / year / lifetime / current month) and are
    keyed by `ComponentUsage.billing_period` (always month-start).

    When `component_type` is given, that type is selected; otherwise
    the offering's first LIMIT-billed component is preferred (it is
    the one whose cap the chart is most useful against), falling back
    to the first defined component.

    `period_offset` shifts the window backward by N periods so callers
    can request a prior quarter / year / month.
    """
    today = datetime.date.today()

    component = _select_offering_component(offering, component_type)
    if component is None:
        return None

    effective_period = component.limit_period or LimitPeriods.MONTH

    if effective_period == LimitPeriods.MONTH:
        # A monthly cap resets every month, so cumulating across months
        # has no meaning. Widen the window to a rolling 6 months ending
        # at today's month so the chart shows a usable trend.
        end = datetime.date(
            today.year, today.month, calendar.monthrange(today.year, today.month)[1]
        )
        start_month = today.month - 5
        start_year = today.year
        while start_month < 1:
            start_month += 12
            start_year -= 1
        period_start = datetime.date(start_year, start_month, 1)
        period_end = end
        period_label = "Last 6 months"
    else:
        period_start, period_end, period_label = _resolve_period_bounds(
            effective_period, today, period_offset
        )

    usage_qs = usage_models.ComponentUsage.objects.filter(
        resource__in=resources, component=component
    )
    if period_start is not None:
        usage_qs = usage_qs.filter(billing_period__gte=period_start)
    if period_end is not None:
        usage_qs = usage_qs.filter(billing_period__lte=period_end)

    bucketed = (
        usage_qs.values("billing_period")
        .annotate(
            total=Sum("usage"),
            terminated=Sum(
                "usage",
                filter=Q(resource__state=resources_models.Resource.States.TERMINATED),
            ),
        )
        .order_by("billing_period")
    )
    buckets = [
        {
            "billing_period": b["billing_period"],
            "usage": float(b["total"] or 0),
            "usage_terminated": float(b["terminated"] or 0),
        }
        for b in bucketed
    ]

    return {
        **_offering_usage_envelope(
            offering,
            component,
            period_start,
            period_end,
            period_label,
            today,
            _sum_offering_limits(resources, component.type),
        ),
        "buckets": buckets,
    }


def get_offering_usage_by_project(
    resources, offering, component_type=None, period_offset=0
):
    """Return per-project usage breakdown for an offering's component.

    Same period semantics as `get_offering_usage_timeseries`. Each project
    that has at least one resource of the offering gets an entry with its
    in-period total `usage` and a `buckets` list of monthly contributions.
    Projects are ordered by `usage` descending so the caller can paginate
    or top-N from the front. `period_offset` shifts the window backward
    by N periods (same semantics as the timeseries endpoint).
    """
    today = datetime.date.today()

    component = _select_offering_component(offering, component_type)
    if component is None:
        return None

    period_start, period_end, period_label = _resolve_period_bounds(
        component.limit_period or LimitPeriods.MONTH, today, period_offset
    )

    usage_qs = usage_models.ComponentUsage.objects.filter(
        resource__in=resources, component=component
    ).select_related("resource__project")
    if period_start is not None:
        usage_qs = usage_qs.filter(billing_period__gte=period_start)
    if period_end is not None:
        usage_qs = usage_qs.filter(billing_period__lte=period_end)

    by_project: dict[int, dict] = {}
    total_usage = 0.0
    for cu in usage_qs:
        project = cu.resource.project
        usage_val = float(cu.usage or 0)
        total_usage += usage_val
        entry = by_project.setdefault(
            project.id,
            {
                "project_uuid": project.uuid.hex,
                "project_name": project.name,
                "is_removed": project.is_removed,
                "usage": 0.0,
                "usage_terminated": 0.0,
                "_buckets": defaultdict(
                    lambda: {"usage": 0.0, "usage_terminated": 0.0}
                ),
            },
        )
        bucket = entry["_buckets"][cu.billing_period]
        entry["usage"] += usage_val
        bucket["usage"] += usage_val
        if cu.resource.state == resources_models.Resource.States.TERMINATED:
            entry["usage_terminated"] += usage_val
            bucket["usage_terminated"] += usage_val

    projects = []
    for entry in by_project.values():
        bucket_dict = entry.pop("_buckets")
        entry["buckets"] = [
            {"billing_period": k, **v} for k, v in sorted(bucket_dict.items())
        ]
        projects.append(entry)
    projects.sort(key=lambda p: p["usage"], reverse=True)

    return {
        **_offering_usage_envelope(
            offering,
            component,
            period_start,
            period_end,
            period_label,
            today,
            _sum_offering_limits(resources, component.type),
        ),
        "total_usage": total_usage,
        "projects": projects,
    }


def sync_component_user_usage(allocation_user_usage, plugin_name):
    allocation = allocation_user_usage.allocation
    resource = resources_models.Resource.objects.filter(scope=allocation).first()
    if resource is None:
        logger.error(
            "The allocation %s does not have a linked resource, skipping processing",
            allocation,
        )
        return

    if resource.offering.type != plugin_name:
        return

    offering_user = None
    if allocation_user_usage.user is not None:
        offering_user = accounts_models.OfferingUser.objects.filter(
            offering=resource.offering, user=allocation_user_usage.user
        ).first()

    for offering_component in catalog_models.OfferingComponent.objects.filter(
        offering=resource.offering
    ):
        if not hasattr(allocation_user_usage, offering_component.type + "_usage"):
            continue

        usage = getattr(allocation_user_usage, offering_component.type + "_usage")

        component_usage = usage_models.ComponentUsage.objects.filter(
            resource=resource,
            billing_period__month=allocation_user_usage.month,
            billing_period__year=allocation_user_usage.year,
            component=offering_component,
        ).first()

        if component_usage is None:
            logger.warning(
                "The component usage for %s component of %s does not exist, skipping component user usage sync",
                offering_component,
                allocation,
            )
            continue

        component_user_usage, created = (
            usage_models.ComponentUserUsage.objects.update_or_create(
                username=allocation_user_usage.username,
                component_usage=component_usage,
                defaults={"usage": usage, "user": offering_user},
            )
        )

        if created:
            logger.info("%s has been created", component_user_usage)
        else:
            logger.info("%s has been updated, new usage: %s", component_usage, usage)


def update_component_quota(allocation, plugin_name):
    """Shared handler for syncing allocation component quotas to marketplace resources.

    Used by marketplace_openportal and marketplace_openportal_remote
    plugins to update ComponentQuota, ComponentUsage, and Resource.limits when an
    allocation's usage or limit fields change.
    """
    from waldur_mastermind.marketplace.plugins import manager

    try:
        resource = resources_models.Resource.objects.get(scope=allocation)
    except resources_models.Resource.DoesNotExist:
        return

    new_limits = {}
    new_usages = {}
    for component in manager.get_components(plugin_name):
        usage = float(getattr(allocation, component.type + "_usage"))
        limit = float(getattr(allocation, component.type + "_limit"))

        try:
            offering_component = catalog_models.OfferingComponent.objects.get(
                offering=resource.offering, type=component.type
            )
        except catalog_models.OfferingComponent.DoesNotExist:
            logger.warning(
                "Skipping Allocation synchronization because "
                "marketplace.OfferingComponent does not exist. "
                "Allocation ID: %s",
                allocation.id,
            )
            continue

        new_limits[component.type] = limit
        new_usages[component.type] = usage
        usage_models.ComponentQuota.objects.update_or_create(
            resource=resource,
            component=offering_component,
            defaults={"limit": limit, "usage": usage},
        )

        plan_periods = resources_models.ResourcePlanPeriod.objects.filter(
            resource=resource, end=None
        )

        if not plan_periods.exists():
            logger.warning(
                "Skipping component usage synchronization because valid "
                "ResourcePlanPeriod is not found. "
                "Allocation: %s, Resource: %s",
                allocation,
                resource,
            )
            continue

        if plan_periods.count() > 1:
            logger.warning(
                "More than one active ResourcePlanPeriod found for "
                "Allocation: %s, Resource: %s. Using the first plan only.",
                allocation,
                resource,
            )

        plan_period = plan_periods.first()

        date = timezone.now()
        usage_models.ComponentUsage.objects.update_or_create(
            resource=resource,
            component=offering_component,
            billing_period=core_utils.month_start(date),
            plan_period=plan_period,
            defaults={"usage": usage, "date": date},
        )

    if resource.limits != new_limits:
        logger.debug(
            "Syncing limits for %s. Allocation ID: %s. Old limits: %s. New limits: %s",
            plugin_name,
            allocation.id,
            resource.limits,
            new_limits,
        )
        resource.limits = new_limits
        resource.save(update_fields=["limits"])


def validate_component_usage_amount(component, resource, amount, date):
    """Refuse a usage report that takes the component's usage of ``resource``
    over the limit the offering sets on it (``limit_amount`` per
    ``limit_period``); for a usage-billed component, log it instead."""
    if not component.limit_period or not component.limit_amount:
        return

    usages = usage_models.ComponentUsage.objects.filter(
        component=component, resource=resource
    )

    if component.limit_period == LimitPeriods.MONTH:
        usages = usages.filter(billing_period=core_utils.month_start(date))
    elif component.limit_period == LimitPeriods.QUARTERLY:
        # Convert date to datetime for quarter calculations
        if isinstance(date, datetime.datetime):
            datetime_obj = date
        else:
            datetime_obj = datetime.datetime.combine(date, datetime.datetime.min.time())
            datetime_obj = timezone.make_aware(datetime_obj)

        quarter_start = core_utils.get_quarter_start(datetime_obj)
        quarter_end = core_utils.get_quarter_end(datetime_obj)
        usages = usages.filter(
            billing_period__gte=quarter_start.date(),
            billing_period__lte=quarter_end.date(),
        )
    elif component.limit_period == LimitPeriods.ANNUAL:
        usages = usages.filter(billing_period__year=date.year)

    total = usages.aggregate(Sum("usage"))["usage__sum"] or decimal.Decimal(0)
    # total is Decimal from ComponentUsage.usage; the reported amount may
    # arrive as a float, and Decimal + float is a TypeError.
    amount = decimal.Decimal(str(amount))

    if total + amount > component.limit_amount:
        message = _("Total amount exceeds limit. Total amount: %s, limit: %s.") % (
            total + amount,
            component.limit_amount,
        )
        if component.billing_type == BillingTypes.USAGE:
            logger.warning(message)
            return
        raise rf_exceptions.ValidationError(message)
