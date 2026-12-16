"""Metering and spending-limit commands.

Transactional functions that own reporting component usage, per-user usage
breakdowns, daily usage, and resource spending-limit updates. Views and
serializers check permissions and validate request shapes, then delegate here.

Locks
    The usage commands first lock the resource's ``ComponentUsage`` rows of
    the months they write, in primary key order, and only then the
    ``Resource`` row (``select_for_update(of=("self",))``, never the nullable
    joined ``plan`` side of an outer join). Every other writer of a
    ``ComponentUsage`` row (plugin usage sync tasks, invoice item edits,
    imports) holds that row when its ``post_save`` handler
    ``sync_current_usages_from_component_usage`` locks the ``Resource``, so
    taking the ``Resource`` first would deadlock against them. Concurrent
    reports for one resource still serialize on the ``Resource`` lock.
    ``set_resource_spending_limits`` writes no usage row and locks only the
    ``Resource``.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    MissingUsagePolicies,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.usage import (
    daily_usage,
    spending_limits,
)
from waldur_mastermind.marketplace.usage import log as usage_log
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import utils as usage_utils

logger = logging.getLogger(__name__)


def is_plan_period_closed(
    plan_period: resources_models.ResourcePlanPeriod,
    *,
    today: datetime.date | None = None,
) -> bool:
    """Whether usage can no longer be reported against ``plan_period``.

    A period stays open for the whole month it ended in: after a plan switch
    on the 10th, the usage of the 1st to the 10th is still reported against
    the old plan's period.
    """
    if plan_period.end is None:
        return False
    return plan_period.end < core_utils.month_start(today or datetime.date.today())


def _lock_usage_rows(
    *,
    resource_pk: int,
    billing_periods: Iterable[datetime.date],
    component_id: int | None = None,
    component_usage_pks: Iterable[int] = (),
) -> None:
    """Lock the resource's ``ComponentUsage`` rows a command is about to write.

    Takes the rows of ``billing_periods`` (of ``component_id`` only, when given)
    and the rows in ``component_usage_pks``, in primary key order, so that the
    ``Resource`` lock taken after them follows the order of every other
    ``ComponentUsage`` writer (see the module docstring).
    """
    rows = Q(
        billing_period__in={core_utils.month_start(p).date() for p in billing_periods}
    )
    if component_id is not None:
        rows &= Q(component_id=component_id)
    rows |= Q(pk__in=set(component_usage_pks))
    list(
        usage_models.ComponentUsage.objects.select_for_update()
        .filter(rows, resource_id=resource_pk)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def get_reportable_components_map(
    offering: catalog_models.Offering,
) -> dict[str, catalog_models.OfferingComponent]:
    """Return ``{component.type: OfferingComponent}`` for usage-reportable types.

    Allows reporting usage for usage-based, limit-based and prepaid (one-time)
    components. Only ``USAGE`` components feed usage-based invoicing; limit and
    prepaid usage is display-only (updates ``resource.current_usages`` and
    usage history), so accepting it does not affect billing.
    """
    components = offering.components.filter(
        billing_type__in=[
            BillingTypes.USAGE,
            BillingTypes.LIMIT,
            BillingTypes.ONE_TIME,
        ]
    )
    return {component.type: component for component in components}


def _record_single_monthly_usage(
    *,
    resource: resources_models.Resource,
    component: catalog_models.OfferingComponent,
    plan_period: resources_models.ResourcePlanPeriod | None,
    billing_period: datetime.date,
    amount: Decimal | int | float,
    description: str,
    missing_usage_policy: str,
    now: datetime.datetime,
    user: User | None,
) -> usage_models.ComponentUsage:
    effective = billing_mode.resolve_component(
        component, plan_period.plan if plan_period else resource.plan
    )
    if effective.billing_type == BillingTypes.USAGE:
        usage_utils.validate_component_usage_amount(component, resource, amount, now)

    month_rows = usage_models.ComponentUsage.objects.filter(
        resource=resource,
        component=component,
        billing_period=billing_period,
    )
    month_rows.update(missing_usage_policy=MissingUsagePolicies.NONE)

    # One row per plan; a legacy row without a period is adopted,
    # rows of other plans are never touched.
    existing = usage_utils._get_current_usage_row(
        resource, component, billing_period, plan_period
    )
    row_amount: Decimal | int | float = amount
    if effective.billing_type == BillingTypes.USAGE:
        # The report is the month's total. Rows of other plans stay frozen at
        # their value (they are invoiced at that plan's prices), so this plan's
        # row holds the remainder.
        others = month_rows.exclude(plan_period__isnull=True)
        if existing is not None:
            others = others.exclude(pk=existing.pk)
        if plan_period is not None:
            others = others.exclude(plan_period__plan=plan_period.plan)
        total = others.aggregate(total=Sum("usage"))["total"] or 0
        row_amount = max(Decimal(0), Decimal(amount) - total)

    if existing is not None:
        existing.plan_period = plan_period
        existing.usage = row_amount
        existing.date = now
        existing.description = description
        existing.missing_usage_policy = missing_usage_policy
        existing.modified_by = user
        existing.save()
        logger.info(
            "Usage has been updated for %s, component: %s, value: %s",
            resource,
            component.type,
            amount,
        )
        return existing

    created_usage = usage_models.ComponentUsage.objects.create(
        resource=resource,
        component=component,
        plan_period=plan_period,
        billing_period=billing_period,
        usage=row_amount,
        date=now,
        description=description,
        missing_usage_policy=missing_usage_policy,
        modified_by=user,
    )
    logger.info(
        "Usage has been created for %s, component: %s, value: %s",
        resource,
        component.type,
        amount,
    )
    return created_usage


def _record_daily_usages(
    *,
    resource: resources_models.Resource,
    components_map: Mapping[str, catalog_models.OfferingComponent],
    daily_usages: Sequence[Mapping[str, Any]],
    user: User | None,
) -> None:
    daily_amounts: dict[str, dict[datetime.date, Decimal]] = {}
    for entry in daily_usages:
        daily_amounts.setdefault(entry["type"], {})[entry["date"]] = entry["amount"]
    for component_type, amounts in daily_amounts.items():
        daily_usage.record(
            resource, components_map[component_type], amounts, user, timezone.now()
        )
        logger.info(
            "Daily usage has been recorded for %s, component: %s, days: %d",
            resource,
            component_type,
            len(amounts),
        )


REPORTABLE_RESOURCE_STATES = (
    ResourceStates.OK,
    ResourceStates.UPDATING,
    ResourceStates.TERMINATING,
)


def _check_daily_usage_items(
    *,
    resource: resources_models.Resource,
    components_map: Mapping[str, catalog_models.OfferingComponent],
    daily_usages: Sequence[Mapping[str, Any]],
) -> None:
    today = spending_limits.utc_today()
    seen: set[tuple[str, datetime.date]] = set()
    for entry in daily_usages:
        component = components_map[entry["type"]]
        if (
            billing_mode.resolve_component(component, resource.plan).billing_type
            != BillingTypes.USAGE
        ):
            raise rf_exceptions.ValidationError(
                {
                    "daily_usages": _(
                        "Daily usage is only accepted for usage-based "
                        "components; %s is not one."
                    )
                    % entry["type"]
                }
            )
        key = (str(entry["type"]), entry["date"])
        if key in seen:
            raise rf_exceptions.ValidationError(
                {
                    "daily_usages": _("%(type)s is reported twice for %(date)s.")
                    % {"type": entry["type"], "date": entry["date"]}
                }
            )
        seen.add(key)
        if entry["date"] > today:
            raise rf_exceptions.ValidationError(
                {"daily_usages": _("Cannot submit usage for future dates.")}
            )


def _check_monthly_usages_have_no_days(
    *,
    resource: resources_models.Resource,
    components_map: Mapping[str, catalog_models.OfferingComponent],
    usages: Sequence[Mapping[str, Any]],
    daily_usages: Sequence[Mapping[str, Any]],
    date: datetime.datetime | None,
) -> None:
    """Refuse a monthly total for a month that already records daily usage."""
    if not usages:
        return
    date_value = date if date is not None else timezone.now()
    billing_period = core_utils.month_start(timezone.localtime(date_value)).date()
    reported_days = {
        entry["type"]
        for entry in daily_usages
        if entry["date"].replace(day=1) == billing_period
    }
    for entry in usages:
        component = components_map[entry["type"]]
        if entry["type"] in reported_days or daily_usage.has_daily_usage(
            resource, component, billing_period
        ):
            raise rf_exceptions.ValidationError(
                {
                    "usages": _(
                        "Usage of %(type)s for %(month)s is reported per day; "
                        "report it in daily_usages instead."
                    )
                    % {
                        "type": entry["type"],
                        "month": billing_period.strftime("%Y-%m"),
                    }
                }
            )


def check_usage_report_invariants(
    *,
    resource: resources_models.Resource,
    usages: Sequence[Mapping[str, Any]],
    daily_usages: Sequence[Mapping[str, Any]] = (),
    date: datetime.datetime | None = None,
) -> dict[str, catalog_models.OfferingComponent]:
    """Validate domain invariants for a usage report and return the component map."""
    if resource.plan is None:
        raise rf_exceptions.ValidationError(
            {"resource": _("Resource must have a plan to report usage.")}
        )
    if resource.state not in REPORTABLE_RESOURCE_STATES:
        raise rf_exceptions.ValidationError(
            {"resource": _("Resource is not in valid state.")}
        )

    plan_components_map = get_reportable_components_map(resource.plan.offering)
    if resource.offering == resource.plan.offering:
        valid_components = set(plan_components_map)
    else:
        # record_usage writes against the plan's offering, and a child
        # offering's resources take their plan from the parent: a type must
        # exist on both.
        valid_components = set(get_reportable_components_map(resource.offering)) & set(
            plan_components_map
        )
    actual_components = {entry["type"] for entry in usages} | {
        entry["type"] for entry in daily_usages
    }
    invalid_components = ", ".join(sorted(actual_components - valid_components))
    if invalid_components:
        raise rf_exceptions.ValidationError(
            _("These components are invalid: %s.") % invalid_components
        )

    if date is not None and date > timezone.now():
        raise rf_exceptions.ValidationError(
            {
                "date": _(
                    "Cannot submit usage for future dates. Date must be current date or earlier."
                )
            }
        )

    if daily_usages:
        _check_daily_usage_items(
            resource=resource,
            components_map=plan_components_map,
            daily_usages=daily_usages,
        )
    _check_monthly_usages_have_no_days(
        resource=resource,
        components_map=plan_components_map,
        usages=usages,
        daily_usages=daily_usages,
        date=date,
    )
    return plan_components_map


def record_usage(
    *,
    usages: Sequence[Mapping[str, Any]] = (),
    daily_usages: Sequence[Mapping[str, Any]] = (),
    resource: resources_models.Resource | None = None,
    plan_period: resources_models.ResourcePlanPeriod | None = None,
    date: datetime.datetime | None = None,
    user: User | None = None,
) -> list[usage_models.ComponentUsage]:
    """Record monthly and/or daily component usage atomically under a resource lock."""
    if (
        plan_period is not None
        and resource is not None
        and plan_period.resource != resource
    ):
        raise rf_exceptions.ValidationError(
            _("plan_period does not belong to the given resource.")
        )
    if plan_period is not None and is_plan_period_closed(plan_period):
        raise rf_exceptions.ValidationError(_("Billing period is closed."))
    resolved_resource = plan_period.resource if plan_period is not None else resource
    if resolved_resource is None:
        raise rf_exceptions.ValidationError(
            _("Either plan_period or resource should be provided.")
        )
    if resolved_resource.plan is None:
        raise rf_exceptions.ValidationError(
            {"resource": _("Resource must have a plan to report usage.")}
        )

    now = date if date is not None else timezone.now()
    local_now = timezone.localtime(now)
    billing_period = core_utils.month_start(local_now)
    actor = None if (user is None or user.is_anonymous) else user

    recorded: list[usage_models.ComponentUsage] = []
    with transaction.atomic():
        _lock_usage_rows(
            resource_pk=resolved_resource.pk,
            billing_periods=(
                ([billing_period] if usages else [])
                + [entry["date"] for entry in daily_usages]
            ),
        )
        # of=("self",) because Resource.plan is nullable.
        locked_resource = (
            resources_models.Resource.objects.select_for_update(of=("self",))
            .select_related("offering", "plan", "plan__offering")
            .get(pk=resolved_resource.pk)
        )
        components_map = check_usage_report_invariants(
            resource=locked_resource,
            usages=usages,
            daily_usages=daily_usages,
            date=date,
        )
        active_plan_period = plan_period
        for item in usages:
            if active_plan_period is None:
                active_plan_period = resources_utils.get_plan_period_for_billing(
                    locked_resource, now
                )
            recorded.append(
                _record_single_monthly_usage(
                    resource=locked_resource,
                    component=components_map[item["type"]],
                    plan_period=active_plan_period,
                    billing_period=billing_period,
                    amount=item["amount"],
                    description=item.get("description", ""),
                    missing_usage_policy=item.get(
                        "missing_usage_policy", MissingUsagePolicies.NONE
                    ),
                    now=now,
                    user=actor,
                )
            )

        if daily_usages:
            _record_daily_usages(
                resource=locked_resource,
                components_map=components_map,
                daily_usages=daily_usages,
                user=actor,
            )

    return recorded


def sync_component_usage_total(
    component_usage: usage_models.ComponentUsage,
) -> None:
    """If total usage is zero but linked user usages are non-zero, set total to their sum.

    Guards against the case where ``record_user_usages`` creates a
    ``ComponentUsage`` container with ``usage=0`` before ``record_usage`` has
    run (or when ``record_usage`` is skipped), leaving the total display at 0
    while individual user records show correct values.
    """
    if component_usage.usage != 0:
        return
    total = usage_models.ComponentUserUsage.objects.filter(
        component_usage=component_usage
    ).aggregate(total=Sum("usage"))["total"]
    if total and total > 0:
        component_usage.usage = total
        component_usage.save(update_fields=["usage"])


def _resolve_target_component_usage(
    base_component_usage: usage_models.ComponentUsage,
    date_to_use: datetime.datetime | None,
    actor: User | None,
) -> usage_models.ComponentUsage:
    if date_to_use is None:
        return base_component_usage

    local_date = timezone.localtime(date_to_use)
    billing_period = core_utils.month_start(local_date)
    resource = base_component_usage.resource
    component = base_component_usage.component

    # Find existing ComponentUsage for the billing period, or create one.
    # Use filter().first() because multiple records may exist when
    # set_usage was called with different plan_periods.
    existing = usage_models.ComponentUsage.objects.filter(
        resource=resource,
        component=component,
        billing_period=billing_period,
    ).first()
    if existing is not None:
        return existing

    return usage_models.ComponentUsage.objects.create(
        resource=resource,
        component=component,
        billing_period=billing_period,
        usage=0,
        date=date_to_use,
        description="Created for user usage backfill",
        modified_by=actor,
    )


def record_user_usages(
    *,
    component_usage: usage_models.ComponentUsage,
    usages: Sequence[Mapping[str, Any]],
    actor: User | None = None,
) -> list[usage_models.ComponentUserUsage]:
    """Create or update per-user usage rows atomically and sync zero totals."""
    user = None if (actor is None or actor.is_anonymous) else actor
    results: list[usage_models.ComponentUserUsage] = []
    affected_component_usages: set[usage_models.ComponentUsage] = set()

    with transaction.atomic():
        # Lock the usage rows this call may write, then the parent Resource, so
        # record_usage and record_user_usages serialize on the same lock key and
        # concurrent backfills for the same past month cannot race on
        # ComponentUsage creation or total sync.
        resource_pk: int = (
            getattr(component_usage, "resource_id", None) or component_usage.resource.pk
        )
        _lock_usage_rows(
            resource_pk=resource_pk,
            billing_periods=[
                timezone.localtime(item["date"])
                for item in usages
                if item.get("date") is not None
            ],
            component_id=(
                getattr(component_usage, "component_id", None)
                or component_usage.component.pk
            ),
            component_usage_pks=[component_usage.pk],
        )
        resources_models.Resource.objects.select_for_update(of=("self",)).get(
            pk=resource_pk
        )
        locked_cu = usage_models.ComponentUsage.objects.select_related(
            "resource", "component"
        ).get(pk=component_usage.pk)
        for item in usages:
            target = _resolve_target_component_usage(locked_cu, item.get("date"), user)
            existing = usage_models.ComponentUserUsage.objects.filter(
                component_usage=target,
                username=item["username"],
            ).first()
            if existing is None:
                create_kwargs = {k: v for k, v in item.items() if k != "date"}
                create_kwargs["component_usage"] = target
                results.append(
                    usage_models.ComponentUserUsage.objects.create(**create_kwargs)
                )
            else:
                existing.usage = item["usage"]
                existing.save()
                results.append(existing)
            affected_component_usages.add(target)

        for affected in affected_component_usages:
            sync_component_usage_total(affected)

    return results


def record_user_usage(
    *,
    component_usage: usage_models.ComponentUsage,
    item: Mapping[str, Any],
    actor: User | None = None,
) -> usage_models.ComponentUserUsage:
    """Create or update a single per-user usage record atomically."""
    return record_user_usages(
        component_usage=component_usage,
        usages=(item,),
        actor=actor,
    )[0]


def set_resource_spending_limits(
    *,
    resource: resources_models.Resource,
    spending_limits_input: Mapping[str, Any],
) -> dict[str, dict[str, Decimal]]:
    """Replace a resource's spending limits under a row lock and re-evaluate restrictions."""
    with transaction.atomic():
        # of=("self",) because Resource.plan is nullable.
        locked = (
            resources_models.Resource.objects.select_for_update(of=("self",))
            .select_related("offering", "plan")
            .get(pk=resource.pk)
        )
        if locked.state not in spending_limits.EDITABLE_STATES:
            raise rf_exceptions.ValidationError(
                _("Spending limits cannot be changed in the current state.")
            )
        limits = spending_limits.validate_resource_limits(
            spending_limits_input,
            locked.offering,
            locked.plan,
        )
        old_limits = locked.spending_limits
        if limits != old_limits:
            locked.spending_limits = limits
            locked.save(update_fields=["spending_limits"])
            usage_log.log_resource_spending_limits_updated(locked, old_limits, limits)

    usage_utils.evaluate_usage_limit_restriction(locked)
    return limits
