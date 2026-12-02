import collections
import datetime
import decimal
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from celery import shared_task
from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Q, Sum
from django.utils import timezone

from waldur_core.configuration import config
from waldur_core.core import utils as core_utils
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    ResourceStates,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.usage import models as usage_models

# Delayed import to avoid circular import with handlers.py
from waldur_mastermind.marketplace.usage.utils import evaluate_usage_limit_restriction

logger = logging.getLogger(__name__)


@shared_task(name="waldur_mastermind.marketplace.evaluate_usage_limit_restriction")
def evaluate_usage_limit_restriction_task(resource_id):
    """Re-evaluate the usage-limit restriction for a single resource."""
    resource = resources_models.Resource.objects.filter(pk=resource_id).first()
    if resource is not None:
        evaluate_usage_limit_restriction(resource)


@shared_task(name="waldur_mastermind.marketplace.re_evaluate_usage_limit_restrictions")
def re_evaluate_usage_limit_restrictions():
    """Lift usage-limit restrictions when a new period resets reported usage.

    A restriction applied by ``evaluate_usage_limit_restriction`` is normally
    lifted on the next usage report. When a new billing period begins and no new
    usage is reported, this periodic task re-evaluates every currently restricted
    resource so month/quarter/annual restrictions clear on rollover. ``total``
    restrictions never roll over and are only lifted when the limit is raised.
    Resources of offerings that no longer act on usage limits are included, so
    a restriction the grace period or a policy kept past that change is lifted
    once nothing holds it.
    """
    restricted = (
        resources_models.Resource.objects.exclude(usage_limit_restriction="")
        .exclude(state__in=(ResourceStates.TERMINATING, ResourceStates.TERMINATED))
        .select_related("offering", "project")
    )
    for resource in restricted:
        evaluate_usage_limit_restriction(resource)


def _bulk_aggregate_reported_usage(start, end, scope_field):
    """Aggregate reported usage in bulk, grouped by scope and component."""
    queryset = (
        usage_models.ComponentUsage.objects.filter(
            date__date__gte=start, date__date__lte=end
        )
        .exclude(component__parent=None)
        .values(scope_id=F(scope_field), component_parent_id=F("component__parent_id"))
        .annotate(total=Sum("usage"))
    )
    result = collections.defaultdict(dict)
    for row in queryset:
        result[row["scope_id"]][row["component_parent_id"]] = row["total"]
    return result


def _bulk_aggregate_fixed_usage(start, end, scope_field):
    """Aggregate fixed usage in bulk, grouped by scope and component."""
    queryset = (
        resources_models.ResourcePlanPeriod.objects.filter(
            Q(start__gte=start, end__lte=end)
            | Q(end__isnull=True)
            | Q(end__gte=start, end__lte=end)
        )
        .values(
            scope_id=F(scope_field),
            component_parent_id=F("plan__components__component__parent_id"),
        )
        .annotate(total=Sum("plan__components__amount"))
    )
    result = collections.defaultdict(dict)
    for row in queryset:
        result[row["scope_id"]][row["component_parent_id"]] = row["total"]
    return result


@shared_task(name="waldur_mastermind.marketplace.calculate_usage_for_current_month")
def calculate_usage_for_current_month():
    """Calculate marketplace resource usage for the current month across all customers and projects."""
    now = timezone.now()
    start = core_utils.month_start(now)
    end = core_utils.month_end(now)

    # Bulk aggregate for projects (4 queries instead of 2*N)
    project_reported = _bulk_aggregate_reported_usage(
        start, end, "resource__project_id"
    )
    project_fixed = _bulk_aggregate_fixed_usage(start, end, "resource__project_id")

    customer_reported = _bulk_aggregate_reported_usage(
        start, end, "resource__project__customer_id"
    )
    customer_fixed = _bulk_aggregate_fixed_usage(
        start, end, "resource__project__customer_id"
    )

    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    customer_ct = ContentType.objects.get_for_model(structure_models.Customer)

    # Collect the target usage values keyed by (content_type_id, object_id,
    # component_id) so the writes can be performed in bulk instead of issuing a
    # SELECT ... FOR UPDATE + UPDATE/INSERT per scope/component pair (N+1).
    desired = {}

    def collect(content_type, object_id, reported_usage, fixed_usage):
        fixed_usage.pop(None, None)
        for component_id in set(reported_usage.keys()) | set(fixed_usage.keys()):
            desired[(content_type.id, object_id, component_id)] = (
                reported_usage.get(component_id),
                fixed_usage.get(component_id),
            )

    for customer in structure_models.Customer.objects.all():
        collect(
            customer_ct,
            customer.id,
            customer_reported.get(customer.id, {}),
            customer_fixed.get(customer.id, {}),
        )

    # Every available project belongs to a customer, so iterating them once is
    # equivalent to the previous per-customer filtering without the extra query.
    for project in structure_models.Project.available_objects.all():
        collect(
            project_ct,
            project.id,
            project_reported.get(project.id, {}),
            project_fixed.get(project.id, {}),
        )

    existing = {
        (usage.content_type_id, usage.object_id, usage.component_id): usage
        for usage in usage_models.CategoryComponentUsage.objects.filter(
            date=start,
            content_type__in=[customer_ct, project_ct],
        )
    }

    to_create = []
    to_update = []
    for (content_type_id, object_id, component_id), (
        reported,
        fixed,
    ) in desired.items():
        usage = existing.get((content_type_id, object_id, component_id))
        if usage is None:
            to_create.append(
                usage_models.CategoryComponentUsage(
                    content_type_id=content_type_id,
                    object_id=object_id,
                    component_id=component_id,
                    date=start,
                    reported_usage=reported,
                    fixed_usage=fixed,
                )
            )
        else:
            usage.reported_usage = reported
            usage.fixed_usage = fixed
            to_update.append(usage)

    if to_create:
        usage_models.CategoryComponentUsage.objects.bulk_create(to_create)
    if to_update:
        usage_models.CategoryComponentUsage.objects.bulk_update(
            to_update, ["reported_usage", "fixed_usage"]
        )


@shared_task(name="waldur_mastermind.marketplace.sync_component_usage_summaries")
def sync_component_usage_summaries():
    """
    Runs nightly to keep the current month's ComponentUsageMonthly records up to date.
    """
    from django.core.management import call_command

    # Re-use the command, but only calculate the current month (months=0)
    call_command("init_component_usage_reporting", months=0)


def calculate_consumed_for_month(
    component: catalog_models.OfferingComponent, year: int, month: int
) -> Decimal:
    """
    Calculates the total consumption for a component in a specific billing period.
    Source of truth: ComponentUsage records for the specific month.
    """
    consumption_agg = usage_models.ComponentUsage.objects.filter(
        component=component,
        billing_period__year=year,
        billing_period__month=month,
    ).aggregate(total=Sum("usage"))

    total_consumed = consumption_agg["total"]

    if total_consumed is not None and total_consumed > 0:
        return Decimal(total_consumed)

    now = timezone.now()
    is_current_month = year == now.year and month == now.month

    if is_current_month:
        resources = resources_models.Resource.objects.filter(
            offering=component.offering,
            modified__year=year,
            modified__month=month,
        ).only("current_usages")

        fallback_total = Decimal("0")
        for resource in resources:
            # Safely check if current_usages is a dictionary and has the key
            if not resource.current_usages or not isinstance(
                resource.current_usages, dict
            ):
                continue

            if component.type in resource.current_usages:
                usage_val = resource.current_usages.get(component.type, 0)
                try:
                    fallback_total += Decimal(str(usage_val))
                except (ValueError, TypeError, decimal.InvalidOperation):
                    continue

        return fallback_total

    return Decimal("0")


def calculate_allocated_for_month(
    component: catalog_models.OfferingComponent, year: int, month: int
) -> Decimal:
    """
    Calculates the total allocated limit for a component in a specific billing period.

    Logic mapping:
    - Current Month: Reads live `Resource.limits` (JSONB). Falls back to `OfferingComponent.limit_amount`.
    - Historical TOTAL: Cumulative sum of all incremental `InvoiceItem.quantity` up to the target month.
    - Historical QUARTERLY/ANNUAL: Finds the latest `InvoiceItem` for each resource within the cycle window.
    - Historical MONTH: Sums `InvoiceItem.quantity` strictly for the target month.
    """
    now = timezone.now()
    is_current_month = year == now.year and month == now.month
    datetime.date(year, month, 1)

    # Global cap defined on the offering component level (common for USAGE billing types)
    global_limit = Decimal(str(component.limit_amount or 0))

    # --- 1. CURRENT MONTH LOGIC ---
    if is_current_month:
        valid_states = [
            ResourceStates.OK,
            ResourceStates.UPDATING,
            ResourceStates.TERMINATING,
            ResourceStates.ERRED,
        ]

        # We query resources that have an explicit limit set for this component
        resources = resources_models.Resource.objects.filter(
            offering=component.offering,
            state__in=valid_states,
            limits__has_key=component.type,
        ).only("limits")

        total_allocated = Decimal("0")
        has_custom_limits = False

        for resource in resources:
            limit_val = resource.limits.get(component.type, 0)
            try:
                total_allocated += Decimal(str(limit_val))
                has_custom_limits = True
            except (ValueError, TypeError, InvalidOperation):
                continue

        # If no individual resources have custom limits set, and the component provides
        # a global limit_amount (e.g., hard cap for USAGE components), we return that.
        if total_allocated == Decimal("0") and not has_custom_limits:
            return global_limit

        return total_allocated

    # --- 2. HISTORICAL MONTH LOGIC ---
    # For past months, the immutable InvoiceItem ledger is the source of truth.

    # If the component is not a LIMIT type, it doesn't generate limit-based InvoiceItems.
    # Therefore, its historical limit is simply the static global limit.
    if component.billing_type != BillingTypes.LIMIT:
        return global_limit

    return hooks.get_historical_allocated_for_component(component, year, month)


# The maximum value ComponentUsageMonthly's max_digits=20, decimal_places=2 holds.
MAX_USAGE_SUMMARY_DECIMAL = Decimal("999999999999999999.99")


def refresh_component_usage_summary(
    component: catalog_models.OfferingComponent,
    year: int,
    month: int,
    delete_empty=False,
) -> bool:
    """Recalculate the ComponentUsageMonthly row of one component and month.

    Returns True if a row was saved. A month with neither consumption nor
    allocation gets no row; with ``delete_empty`` an existing one is removed,
    so a component whose usage moved elsewhere does not keep a stale summary.
    """
    billing_period = datetime.date(year, month, 1)
    consumed = calculate_consumed_for_month(component, year, month)
    allocated = calculate_allocated_for_month(component, year, month)

    if consumed == Decimal("0") and allocated == Decimal("0"):
        if delete_empty:
            usage_models.ComponentUsageMonthly.objects.filter(
                component=component, billing_period=billing_period
            ).delete()
        return False

    usage_percent = None
    if allocated > 0:
        usage_percent = round((consumed * 100) / allocated, 2)

    # Safety clamp to prevent DB overflow from corrupted JSONB data
    consumed = min(consumed, MAX_USAGE_SUMMARY_DECIMAL)
    allocated = min(allocated, MAX_USAGE_SUMMARY_DECIMAL)

    usage_models.ComponentUsageMonthly.objects.update_or_create(
        component=component,
        billing_period=billing_period,
        defaults={
            "total_consumed": consumed,
            "total_allocated": allocated,
            "usage_percent": usage_percent,
        },
    )
    return True


@shared_task(
    name="waldur_mastermind.marketplace.cleanup_usage_poll_records",
)
def cleanup_usage_poll_records():
    """Delete ComponentUsagePollRecord entries older than the retention period."""
    retention_months = getattr(config, "USAGE_POLL_RECORD_RETENTION_MONTHS", 3)
    cutoff = timezone.now() - timedelta(days=retention_months * 30)
    deleted, _ = usage_models.ComponentUsagePollRecord.objects.filter(
        last_poll_time__lt=cutoff
    ).delete()
    if deleted:
        logger.info(
            "Deleted %d stale usage poll records older than %s", deleted, cutoff
        )


@shared_task(
    name="waldur_mastermind.marketplace.lift_reset_spending_limit_restrictions"
)
def lift_reset_spending_limit_restrictions():
    """Re-evaluate resources restricted by spending limits that have since reset.

    A daily or weekly limit resets at midnight UTC, usually without a usage
    report to trigger the lift; this runs every few minutes so the pause ends
    close to the reset rather than on the hourly re-evaluation.
    """
    restricted = (
        resources_models.Resource.objects.exclude(usage_limit_restriction="")
        .exclude(
            state__in=(
                ResourceStates.TERMINATING,
                ResourceStates.TERMINATED,
            )
        )
        .filter(
            usage_limit_resumes_at__lte=timezone.now(),
            offering__plugin_options__action_on_usage_limit__in=(
                UsageLimitAction.PAUSE,
                UsageLimitAction.DOWNSCALE,
            ),
        )
    )
    for resource in restricted:
        evaluate_usage_limit_restriction(resource)
