"""AI Assistant tool: when an allocation or a credit runs out at the current rate.

"At the current rate, project X uses up its GPU-hours on 14 March, six weeks
before the allocation ends." Everything needed is already stored — component
usage per billing period, the resource's limits and end date, the credit's live
balance and end date — so the tool is arithmetic. It returns the figures and
leaves the framing to the model.

The rate is an average over an explicit window: the current month to date plus
the ``lookback_months`` full calendar months before it. Usage is recorded per
billing period, so a month is the finest grain the data has; a window shorter
than ``MIN_HISTORY_DAYS`` gives no projection at all rather than one extrapolated
from a few days.
"""

import datetime
import decimal
import math
from collections import defaultdict
from decimal import Decimal
from typing import cast

from dateutil.relativedelta import relativedelta
from django.db.models import Q, Sum, prefetch_related_objects
from django.utils import timezone

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_customers,
    accessible_projects,
    consumer_resources,
    decimal_or_none,
    invalid_uuid_message,
    iso_or_none,
    text_arguments,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import (
    MAX_LIST_RESULTS,
    BaseTool,
    ToolDefinition,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    REF,
    STRING,
    TRUNCATION,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.billing_discount import ALLOCATION_KEY
from waldur_mastermind.invoices.compensations import MonthlyCompensation
from waldur_mastermind.invoices.models import (
    CreditTransaction,
    CustomerCredit,
    Invoice,
    InvoiceItem,
    ProjectCredit,
    creditable_items,
)
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_mastermind.marketplace.resources.utils import (
    is_resource_project_only_viewer,
)
from waldur_mastermind.marketplace.usage.models import ComponentUsage

#: Fewer observed days than this and the window says too little about the rate.
MIN_HISTORY_DAYS = 14

DEFAULT_LOOKBACK_MONTHS = 1
MAX_LOOKBACK_MONTHS = 6

#: A date further out than this is not a forecast. Usage, limits and credits
#: will all have changed by then, and a trickle against a large balance yields
#: dates that overflow ``datetime.date``.
MAX_PROJECTION_DAYS = 730

ZERO = Decimal(0)

#: Days in a nominal month, for turning a monthly credit floor into a rate.
DAYS_PER_MONTH = Decimal(30)


class Status:
    ENDED = "ended"
    EXHAUSTED = "exhausted"
    INSUFFICIENT_HISTORY = "insufficient_history"
    IDLE = "idle"
    RUNS_OUT_BEFORE_END = "runs_out_before_end"
    LASTS_TO_END = "lasts_to_end"
    OPEN_ENDED = "open_ended"

    ALL = (
        ENDED,
        EXHAUSTED,
        INSUFFICIENT_HISTORY,
        IDLE,
        RUNS_OUT_BEFORE_END,
        LASTS_TO_END,
        OPEN_ENDED,
    )


# Arithmetic


def rate_window(
    today: datetime.date, lookback_months: int, not_before: datetime.date | None
) -> tuple[datetime.date, int]:
    """The first day of the rate window and the number of days it spans.

    The window runs from the first day of the month ``lookback_months`` before
    the current one to today, inclusive, and never starts before ``not_before``
    (a resource or credit created inside it has no earlier history to average).
    """
    start = today.replace(day=1) - relativedelta(months=lookback_months)
    if not_before and not_before > start:
        start = min(not_before, today)
    return start, (today - start).days + 1


def project_exhaustion(
    *,
    remaining: Decimal,
    daily_rate: Decimal | None,
    observed_days: int,
    end: datetime.date | None,
    today: datetime.date,
    expiring: Decimal | None = None,
) -> dict:
    """When ``remaining`` runs out at ``daily_rate``, measured against ``end``.

    ``end`` is the last day the balance can be used, inclusive: credits expire
    once their end date is past, and a limit period's end is its last day.

    ``expiring`` is the part of ``remaining`` that ``end`` takes away; None
    means all of it. An organization credit loses only its granted part on its
    end date, while prepaid and earned money stays, so for it the end date is
    not where the balance ends but where some of it may be lost.

    Returns the status, the projected exhaustion date and its distance from
    today, the margin to ``end`` and, when the balance outlasts ``end``, how
    much of it is lost there. Fields that do not apply are None.
    """
    result = {
        "status": None,
        "projected_exhaustion_date": None,
        "days_until_exhaustion": None,
        "margin_days": None,
        "projected_unused_at_end": None,
    }
    soft_end = expiring is not None and expiring < remaining
    if end is not None and end < today:
        if not soft_end:
            result["status"] = Status.ENDED
            return result
        # The expiring part is gone; what does not expire carries on.
        remaining -= expiring
        end = expiring = None
        soft_end = False
    if remaining <= 0:
        result["status"] = Status.EXHAUSTED
        result["days_until_exhaustion"] = 0
        return result
    if observed_days < MIN_HISTORY_DAYS:
        result["status"] = Status.INSUFFICIENT_HISTORY
        return result
    if not daily_rate or daily_rate <= 0:
        result["status"] = Status.IDLE
        return result

    def dated(days):
        if days <= MAX_PROJECTION_DAYS:
            result["projected_exhaustion_date"] = today + datetime.timedelta(days=days)
            result["days_until_exhaustion"] = days

    # Rounded up: what runs out during a day is still there that morning.
    days = math.ceil(remaining / daily_rate)

    if end is None:
        result["status"] = Status.OPEN_ENDED
        dated(days)
        return result

    # Days of use left, today and the end date included.
    days_left = (end - today).days + 1

    if expiring is not None and soft_end:
        # Usage draws the expiring part first. What is left of it on the end
        # date is lost, and the rest runs on at the same rate.
        result["status"] = Status.OPEN_ENDED
        lost = max(Decimal(0), expiring - daily_rate * days_left)
        if lost:
            result["projected_unused_at_end"] = lost
            days = days_left + math.ceil((remaining - expiring) / daily_rate)
        dated(days)
        return result

    if days < days_left:
        exhaustion = today + datetime.timedelta(days=days)
        result.update(
            status=Status.RUNS_OUT_BEFORE_END,
            projected_exhaustion_date=exhaustion,
            days_until_exhaustion=days,
            margin_days=days_left - days,
        )
        return result

    result["status"] = Status.LASTS_TO_END
    result["projected_unused_at_end"] = max(
        Decimal(0), remaining - daily_rate * days_left
    )
    dated(days)
    return result


def limit_period_bounds(
    limit_period: str | None,
    today: datetime.date,
    first_usage: datetime.date | None,
    created: datetime.date,
    end_date: datetime.date | None,
) -> tuple[datetime.date, datetime.date | None]:
    """The period a component's limit applies to: (start, end), end inclusive.

    A periodic limit (month, quarter, year) resets at its calendar boundary; a
    total limit spans the allocation's life, from its first usage or creation
    to the resource's end date. Either way the resource's end date cuts it.
    """
    if limit_period == LimitPeriods.TOTAL:
        start = min(filter(None, [first_usage, created]))
        return start, end_date
    if limit_period == LimitPeriods.QUARTERLY:
        start = today.replace(month=3 * ((today.month - 1) // 3) + 1, day=1)
        end = start + relativedelta(months=3, days=-1)
    elif limit_period == LimitPeriods.ANNUAL:
        start = today.replace(month=1, day=1)
        end = today.replace(month=12, day=31)
    else:
        # OfferingComponent.save() defaults an unset period to a month.
        start = today.replace(day=1)
        end = start + relativedelta(months=1, days=-1)
    if end_date is not None and end_date < end:
        end = end_date
    return start, end


def _quantize(value: Decimal | None, places: str = "0.01") -> str | None:
    if value is None:
        return None
    return decimal_or_none(
        Decimal(value).quantize(Decimal(places), rounding=decimal.ROUND_HALF_UP)
    )


def _projection_fields(projection: dict) -> dict:
    return {
        "status": projection["status"],
        "projected_exhaustion_date": iso_or_none(
            projection["projected_exhaustion_date"]
        ),
        "days_until_exhaustion": projection["days_until_exhaustion"],
        "margin_days": projection["margin_days"],
        "projected_unused_at_end": _quantize(projection["projected_unused_at_end"]),
    }


# Output schema

PROJECTION = {
    "status": {"type": "string", "enum": list(Status.ALL)},
    "projected_exhaustion_date": nullable(STRING),
    "days_until_exhaustion": nullable(INTEGER),
    "margin_days": nullable(INTEGER),
    "projected_unused_at_end": nullable(STRING),
}

RATE_WINDOW = obj({"start": STRING, "end": STRING, "days": INTEGER})

COMPONENT = obj(
    {
        "resource": REF,
        "offering_name": STRING,
        "type": STRING,
        "name": STRING,
        "measured_unit": STRING,
        "limit": STRING,
        "limit_period": STRING,
        "period_start": STRING,
        "period_end": nullable(STRING),
        "used": STRING,
        "remaining": STRING,
        "daily_rate": nullable(STRING),
        "rate_window": RATE_WINDOW,
        "last_reported": nullable(STRING),
        **PROJECTION,
    }
)

CREDIT = obj(
    {
        "source": {"type": "string", "enum": ["project", "organization"]},
        "balance": STRING,
        "expiring_at_end": nullable(STRING),
        "observed_daily_draw": nullable(STRING),
        "minimal_consumption_per_month": STRING,
        "daily_rate": nullable(STRING),
        "rate_window": RATE_WINDOW,
        "end_date": nullable(STRING),
        "limited_by_organization_credit": BOOLEAN,
        "next_upfront_charge": nullable(
            obj({"date": STRING, "amount": STRING, "covered_by_balance": BOOLEAN})
        ),
        **PROJECTION,
    }
)

OUTPUT_SCHEMA = obj(
    {
        "scope": obj(
            {
                "type": {"type": "string", "enum": ["resource", "project", "customer"]},
                "uuid": STRING,
                "name": STRING,
            }
        ),
        "as_of": STRING,
        "lookback_months": INTEGER,
        "components": array(COMPONENT),
        "credit": nullable(CREDIT),
        "restricted_fields": array(STRING),
    },
    optional=TRUNCATION,
)


# Components


def _usage_rows(resources) -> dict[int, dict[int, list[dict]]]:
    """Usage rows of ``resources`` by resource and component, in one query."""
    rows: dict[int, dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for usage in ComponentUsage.objects.filter(resource__in=resources).values(
        "resource_id", "component_id", "billing_period", "usage", "date"
    ):
        rows[usage["resource_id"]][usage["component_id"]].append(usage)
    return rows


def _component_forecasts(
    resource,
    by_component: dict[int, list[dict]],
    today: datetime.date,
    lookback_months: int,
    component_type: str,
) -> list[dict]:
    """A forecast for each limited component of ``resource`` that reports usage.

    ``resource.offering.components`` is expected to be prefetched and
    ``by_component`` to come from ``_usage_rows``, so that a project with many
    resources costs no query per resource.
    """
    limits = resource.limits or {}
    components = sorted(
        (
            component
            for component in resource.offering.components.all()
            if component.type in limits
            and limits[component.type] is not None
            and (not component_type or component.type == component_type)
        ),
        key=lambda component: component.type,
    )
    if not components:
        return []

    created = timezone.localtime(resource.created).date()
    window_start, window_days = rate_window(today, lookback_months, created)
    window_month = window_start.replace(day=1)

    forecasts = []
    for component in components:
        rows = by_component.get(component.id, [])
        # A component billed on its limit that never reports usage (the cores
        # of a VM, say) is rented, not consumed: it has nothing to run out of.
        if not rows and component.billing_type != BillingTypes.USAGE:
            continue
        limit = Decimal(str(limits[component.type]))
        first_usage = min((row["billing_period"] for row in rows), default=None)
        period_start, period_end = limit_period_bounds(
            component.limit_period, today, first_usage, created, resource.end_date
        )
        used = sum(
            (
                row["usage"]
                for row in rows
                if row["billing_period"] >= period_start.replace(day=1)
                and (period_end is None or row["billing_period"] <= period_end)
            ),
            Decimal(0),
        )
        in_window = sum(
            (
                row["usage"]
                for row in rows
                if window_month <= row["billing_period"] <= today
            ),
            Decimal(0),
        )
        daily_rate = in_window / window_days if window_days else None
        remaining = limit - used
        projection = project_exhaustion(
            remaining=remaining,
            daily_rate=daily_rate,
            observed_days=window_days,
            end=period_end,
            today=today,
        )
        last_reported = max((row["date"] for row in rows), default=None)
        forecasts.append(
            {
                "resource": {"uuid": str(resource.uuid), "name": resource.name},
                "offering_name": resource.offering.name,
                "type": component.type,
                "name": component.name,
                "measured_unit": component.measured_unit,
                "limit": _quantize(limit),
                "limit_period": component.limit_period or LimitPeriods.MONTH,
                "period_start": period_start.isoformat(),
                "period_end": iso_or_none(period_end),
                "used": _quantize(used),
                "remaining": _quantize(remaining),
                "daily_rate": _quantize(daily_rate, "0.0001"),
                "rate_window": {
                    "start": window_start.isoformat(),
                    "end": today.isoformat(),
                    "days": window_days,
                },
                "last_reported": iso_or_none(
                    timezone.localtime(last_reported).date()
                    if isinstance(last_reported, datetime.datetime)
                    else last_reported
                ),
                **_projection_fields(projection),
            }
        )
    return forecasts


# Credit

#: Ledger rows that move a balance for a month's compensation: what an apply
#: took (usage and the minimal-consumption floor) and what a clear gave back.
#: The same set MonthlyCompensation restores a written month from.
MONTH_DRAW_TYPES = (
    CreditTransaction.Types.COMPENSATION,
    CreditTransaction.Types.MINIMAL_DRAW,
    CreditTransaction.Types.ROLLBACK,
)


def _ledger_draw(rows) -> Decimal:
    """What ledger ``rows`` took from a balance, summed in the database.

    The ledger records balance movements, which are net of tax, so a taxed
    invoice does not inflate the rate the way its items' totals would.
    """
    net = rows.filter(transaction_type__in=MONTH_DRAW_TYPES).aggregate(
        total=Sum("amount")
    )["total"]
    return max(ZERO, -Decimal(net or 0))


def _month_draws(rows):
    """Each billing period's net draw, and the floor's part of it.

    A month can be compensated more than once: staff may apply it mid-month,
    and every apply first rolls back the one before. The rollback row gives
    back usage and floor together, so a period is netted across all its rows
    before anything is split; the floor is the one the latest apply took,
    unless a rollback came after it.
    """
    periods: dict[datetime.date, list] = defaultdict(list)
    for row in rows.filter(transaction_type__in=MONTH_DRAW_TYPES).order_by(
        "created", "pk"
    ):
        periods[row.billing_period].append(row)
    for period, period_rows in periods.items():
        net = max(ZERO, -sum((Decimal(row.amount) for row in period_rows), ZERO))
        floor = ZERO
        for row in reversed(period_rows):
            if row.transaction_type == CreditTransaction.Types.ROLLBACK:
                break
            if row.transaction_type == CreditTransaction.Types.MINIMAL_DRAW:
                floor += max(ZERO, -Decimal(row.amount))
        yield period, net, min(floor, net)


def _is_usage(item) -> bool:
    """Whether an item bills reported usage, which accrues as it is reported,
    rather than a fixed or limit price booked up front.

    Every usage item, overage included, is written with a plan period in its
    details, and no limit item is. That is checked first: a plan's billing mode
    can bill a component as usage or as limit whatever the component's own
    billing type says. A limit item is recognised by its limit periods; the
    billing type is only the fallback for items that carry neither.
    """
    details = item.details or {}
    if "plan_period_uuid" in details:
        return True
    if "resource_limit_periods" in details:
        return False
    if item.plan_component_id and item.plan_component.component_id:
        return item.plan_component.component.billing_type == BillingTypes.USAGE
    return False


def _price_to_date(item, now, month_end) -> Decimal:
    """The part of an item's price the month's draw holds by ``now``.

    Fixed and limit items are booked up front, and the compensation run draws
    all of it when the month closes, so a month's simulated draw read on the
    20th already holds the rest of the month. Counted as drawn by today it both
    lowers the balance and speeds up the rate, and the same days get projected
    twice. An up-front charge for a longer period is drawn in full by this
    month's run whatever the date, so it counts in full.
    """
    price = Decimal(item.price)
    if _is_usage(item) or _is_upfront(item, month_end):
        return price
    if item.unit in (InvoiceItem.Units.PER_DAY, InvoiceItem.Units.PER_HOUR):
        return Decimal(item.price_current)
    if not item.start or not item.end:
        return price
    end = min(item.end, month_end)
    if end <= item.start:
        return price
    elapsed = (min(max(now, item.start), end) - item.start).total_seconds()
    return price * Decimal(elapsed) / Decimal((end - item.start).total_seconds())


class _ToDateShares:
    """The share of the simulated month's draw accrued by now, for the whole
    organization and per project, from one pass over the invoice."""

    def __init__(self, invoice, customer_credit):
        items, _ = creditable_items(invoice, customer_credit)
        prefetch_related_objects(items, "plan_component__component")
        now = timezone.now()
        month_start = timezone.make_aware(
            datetime.datetime(invoice.year, invoice.month, 1)
        )
        month_end = month_start + relativedelta(months=1)
        self._full: dict[int | None, Decimal] = defaultdict(lambda: ZERO)
        self._to_date: dict[int | None, Decimal] = defaultdict(lambda: ZERO)
        for item in items:
            price = Decimal(item.price)
            to_date = _price_to_date(item, now, month_end)
            # An item without a resource is not creditable.
            resource = cast(Resource, item.resource)
            for key in (None, resource.project_id):
                self._full[key] += price
                self._to_date[key] += to_date

    def of(self, project=None) -> Decimal:
        key = project.id if project is not None else None
        full = self._full[key]
        if full <= 0:
            return Decimal(1)
        return min(Decimal(1), max(ZERO, self._to_date[key] / full))


#: Details the billing code writes on prepaid lines, which are booked on one
#: month's invoice (ending at its end) for a term of several months.
PREPAID_DETAILS = (
    ALLOCATION_KEY,
    "extension_months",
    "renewal_order_uuid",
    "is_supplementary",
)


def _is_upfront(item, month_end) -> bool:
    """Whether an item pays up front for a period longer than its month: a
    quarterly or annual limit, booked to the end of its period, or a prepaid
    term, booked to the end of the month with details saying it is prepaid.
    The month it is booked in draws all of it, and nothing more is drawn for it
    until the period is renewed."""
    if _is_usage(item):
        return False
    if item.unit in (InvoiceItem.Units.PER_DAY, InvoiceItem.Units.PER_HOUR):
        return False
    details = item.details or {}
    if any(key in details for key in PREPAID_DETAILS):
        return True
    return bool(item.start and item.end and item.end > month_end)


def _month_end(year, month):
    return timezone.make_aware(datetime.datetime(year, month, 1)) + relativedelta(
        months=1
    )


def _renewal_date(item, month_end) -> datetime.date | None:
    """The day an up-front item's period runs out and would be charged again,
    where that is knowable."""
    if item.end and item.end > month_end:
        # The end is the period's last instant, or the first of the next one.
        moment = item.end + datetime.timedelta(seconds=1)
        return timezone.localtime(moment).date()
    paid_until = None
    new_end = (item.details or {}).get("new_end_date")
    if new_end:
        try:
            paid_until = datetime.date.fromisoformat(str(new_end)[:10])
        except ValueError:
            paid_until = None
    if paid_until is None and item.resource_id:
        paid_until = item.resource.end_date
    return paid_until + datetime.timedelta(days=1) if paid_until else None


class _CostMix:
    """What of each month's credit draw paid for recurring cost, and the next
    up-front charge.

    An up-front charge (a quarterly or annual limit, a prepaid term) is drawn
    in the month it is booked and then not again until the period is renewed,
    so it is left out of the rate: extrapolated day by day it would run the
    balance out in the stretch where nothing is drawn. It is reported as the
    next charge instead.

    A month's draw is split in the order the compensation run draws: items
    sorted by ``InvoiceItem._price``, each net of what already lowers it, until
    the draw is used up. A capped month therefore pays the cheap recurring
    items first, as the run did.
    """

    #: How far back an up-front charge can still be paying for today.
    UPFRONT_LOOKBACK_MONTHS = 12

    def __init__(self, customer, customer_credit, project, months, today):
        self.customer_credit = customer_credit
        self.project = project
        invoices = {
            datetime.date(invoice.year, invoice.month, 1): invoice
            for invoice in Invoice.objects.filter(customer=customer).filter(
                _months_q(months)
            )
        }
        self.items: dict[datetime.date, list] = {}
        for month, invoice in invoices.items():
            items, reduction_by_item = creditable_items(
                invoice, customer_credit, project
            )
            prefetch_related_objects(items, "plan_component__component")
            month_end = _month_end(invoice.year, invoice.month)
            self.items[month] = [
                (
                    item,
                    max(
                        Decimal(item.price)
                        + reduction_by_item.get(item.uuid.hex, ZERO),
                        ZERO,
                    ),
                    _is_upfront(item, month_end),
                    month_end,
                )
                for item in sorted(items, key=InvoiceItem._price)
            ]
        self.next_charge = self._next_charge(customer, today)

    def recurring_of(self, month, draw: Decimal) -> Decimal:
        """The part of ``month``'s draw that paid for recurring cost."""
        if month not in self.items:
            return draw
        remaining, recurring = draw, ZERO
        for _, cost, upfront, _ in self.items[month]:
            taken = min(cost, remaining)
            remaining -= taken
            if not upfront:
                recurring += taken
            if remaining <= 0:
                break
        return recurring + max(ZERO, remaining)

    def recurring_to_date(self, month, draw: Decimal, now) -> Decimal:
        """The recurring part of the open month's draw accrued by ``now``."""
        recurring = self.recurring_of(month, draw)
        full = to_date = ZERO
        for item, cost, upfront, month_end in self.items.get(month, []):
            if upfront:
                continue
            full += cost
            to_date += _price_to_date(item, now, month_end)
        if full <= 0:
            return recurring
        return recurring * min(Decimal(1), to_date / full)

    def _next_charge(self, customer, today):
        """The earliest renewal of an up-front charge whose period runs now."""
        since = today.replace(day=1) - relativedelta(
            months=self.UPFRONT_LOOKBACK_MONTHS
        )
        items = InvoiceItem.objects.filter(
            invoice__customer=customer,
            resource__isnull=False,
            credit__isnull=True,
            unit_price__gt=0,
        ).filter(
            Q(invoice__year__gt=since.year)
            | Q(invoice__year=since.year, invoice__month__gte=since.month)
        )
        if self.project is not None:
            items = items.filter(resource__project=self.project)
        offerings = list(self.customer_credit.offerings.values_list("id", flat=True))
        if offerings:
            items = items.filter(resource__offering_id__in=offerings)
        renewals: dict[datetime.date, Decimal] = defaultdict(lambda: ZERO)
        for item in items.select_related("invoice", "resource").prefetch_related(
            "plan_component__component"
        ):
            month_end = _month_end(item.invoice.year, item.invoice.month)
            if not _is_upfront(item, month_end):
                continue
            renewal = _renewal_date(item, month_end)
            if renewal is None or renewal <= today:
                continue
            renewals[renewal] += Decimal(item.price)
        if not renewals:
            return None
        date = min(renewals)
        return date, renewals[date]


def _months_q(months) -> Q:
    q = Q(pk__in=[])
    for month in months:
        q |= Q(year=month.year, month=month.month)
    return q


def credit_last_covered_day(end_date: datetime.date | None) -> datetime.date | None:
    """The last day a credit with ``end_date`` pays for.

    The month-end run (`invoices.tasks.finalize_previous_invoices`) zeroes
    credits with `end_date < effective_date`, the first day of the month after
    the one it closes, before it compensates that month. So a credit pays a
    month only when its end date is on or after the next month's first day: an
    end date of 1 February pays January, and one of 15 March pays February and
    nothing of March. (!7292's `expires_before_paying` applies the same
    predicate; keep the two in step.)
    """
    if end_date is None:
        return None
    return end_date.replace(day=1) - datetime.timedelta(days=1)


def _floor(credit, observed_monthly: Decimal) -> Decimal:
    """The monthly draw the minimal consumption guarantees.

    It is taken whether or not it is used. An organization credit takes it only
    from granted credit (see MonthlyCompensation), so prepaid and earned money
    left over does not make it larger.
    """
    floor = Decimal(credit.minimal_consumption or 0)
    if isinstance(credit, CustomerCredit):
        floor = min(floor, observed_monthly + max(ZERO, credit.granted_balance))
    return max(ZERO, floor)


def _credit_forecast(
    access: AccessContext,
    customer,
    project,
    today: datetime.date,
    lookback_months: int,
) -> dict | None:
    """The forecast for the credit funding ``project`` (or ``customer``).

    A project allocation is drawable only while the organization credit funding
    it lasts, so its balance is the lower of the two. A project member sees
    that lower figure, and whether the organization credit is the one that
    binds, but nothing else of the organization credit: REST's
    ``ProjectCredit.spendable_value`` and ``is_limited_by_organization_credit``
    already show them exactly that much. The organization credit is reported
    in its own right only to a caller who may see it.
    """
    project_credit = None
    if project is not None:
        project_credit = (
            access.scope(ProjectCredit.objects.all()).filter(project=project).first()
        )
    customer_credit = CustomerCredit.objects.filter(customer=customer).first()
    if project_credit is None:
        customer_credit = (
            access.scope(CustomerCredit.objects.all()).filter(customer=customer).first()
        )
        if customer_credit is None:
            return None

    simulation = (
        MonthlyCompensation(customer, restore_written=True)
        if customer_credit is not None
        else None
    )
    month_start = today.replace(day=1)
    simulated_month = simulation.billing_period if simulation else None
    shares = []

    def to_date_shares() -> _ToDateShares:
        if not shares:
            # Asked only for a simulated month.
            simulated = cast(MonthlyCompensation, simulation)
            shares.append(_ToDateShares(simulated.invoice, customer_credit))
        return shares[0]

    def balance_and_draw(credit, ledger_rows, restored, usage_draw, project=None):
        """The live balance, what recurring cost has drawn in the window so
        far, and the next up-front charge."""
        end_of_closed = simulated_month or month_start
        months = []
        month = window_month
        while month <= (simulated_month or month_start):
            months.append(month)
            month += relativedelta(months=1)
        mix = _CostMix(customer, customer_credit, project, months, today)
        closed = ZERO
        for period, net, floor in _month_draws(
            ledger_rows.filter(
                billing_period__gte=window_month, billing_period__lt=end_of_closed
            )
        ):
            closed += floor + mix.recurring_of(period, net - floor)
        if simulated_month is None:
            return Decimal(credit.value), closed, mix.next_charge
        usage_draw = Decimal(usage_draw)
        if simulated_month < month_start:
            # Early in a month the last one is still open and its draw not yet
            # written; it is a whole month, and the new one has drawn nothing.
            drawn_now = usage_draw
            recurring_now = mix.recurring_of(simulated_month, usage_draw)
        else:
            drawn_now = usage_draw * to_date_shares().of(project)
            recurring_now = mix.recurring_to_date(
                simulated_month, usage_draw, timezone.now()
            )
        # A floor staff already applied this month was taken for good; the
        # simulation adds it back with the rest of what was written.
        floor_written = _ledger_draw(
            ledger_rows.filter(
                billing_period=simulated_month,
                transaction_type=CreditTransaction.Types.MINIMAL_DRAW,
            )
        )
        balance = Decimal(credit.value) + Decimal(restored) - floor_written - drawn_now
        return balance, closed + recurring_now + floor_written, mix.next_charge

    # Set without a project credit: the function has returned otherwise.
    organization_credit = cast(CustomerCredit, customer_credit)
    limited = False
    if project_credit is not None:
        credit = project_credit
        source = "project"
    else:
        credit = organization_credit
        source = "organization"

    created = timezone.localtime(credit.created).date() if credit.created else None
    window_start, window_days = rate_window(today, lookback_months, created)
    window_month = window_start.replace(day=1)

    expiring = None
    organization = ZERO
    if project_credit is not None:
        if simulation is None:
            # Nothing funds the allocation, so nothing can be drawn from it.
            balance, drawn, next_charge = ZERO, ZERO, None
        else:
            balance, drawn, next_charge = balance_and_draw(
                project_credit,
                CreditTransaction.objects.filter(project_credit=project_credit),
                simulation.get_project_restored_draw(project),
                simulation.get_project_usage_draw(project),
                project,
            )
            organization, _, _ = balance_and_draw(
                customer_credit,
                CreditTransaction.objects.filter(credit=customer_credit),
                simulation.customer_restored_draw,
                simulation.customer_usage_draw,
            )
            if organization < balance:
                balance = organization
                limited = True
        end_date = _earliest(
            credit_last_covered_day(project_credit.end_date), project.end_date
        )
        organization_end = (
            credit_last_covered_day(customer_credit.end_date)
            if customer_credit is not None
            else None
        )
        if (
            customer_credit is not None
            and organization_end is not None
            and (end_date is None or organization_end < end_date)
        ):
            # The allocation draws on the organization credit, whose granted
            # part expires first: past that date it can draw only what the
            # organization holds that does not expire, prepaid and earned money.
            lasting = min(
                max(ZERO, organization),
                customer_credit.paid_balance + customer_credit.withdrawable_balance,
            )
            end_date = organization_end
            expiring = max(ZERO, balance - lasting)
    else:
        simulated = cast(MonthlyCompensation, simulation)
        balance, drawn, next_charge = balance_and_draw(
            organization_credit,
            CreditTransaction.objects.filter(credit=organization_credit),
            simulated.customer_restored_draw,
            simulated.customer_usage_draw,
        )
        end_date = credit_last_covered_day(organization_credit.end_date)
        if end_date is not None:
            # Only granted credit expires; prepaid and earned money stays.
            # Usage draws granted credit first, so whatever has been drawn
            # since the stored value came out of it.
            consumed = max(ZERO, Decimal(organization_credit.value) - balance)
            expiring = max(
                ZERO, min(balance, organization_credit.granted_balance - consumed)
            )

    # Recurring cost at its average over the window; up-front charges are
    # reported as the next charge, not extrapolated.
    observed = drawn / window_days if window_days else None
    floor = _floor(credit, (observed or ZERO) * DAYS_PER_MONTH)
    daily_rate = max(observed or ZERO, floor / DAYS_PER_MONTH)
    if window_days < MIN_HISTORY_DAYS:
        # Too little history to trust the observed draw, but the minimal
        # consumption is contractual: a fresh credit with one is drawn at least
        # that fast from its first month.
        daily_rate = floor / DAYS_PER_MONTH if floor else None

    projection = project_runway(
        balance=balance,
        daily_rate=daily_rate,
        observed_days=window_days,
        end=end_date,
        today=today,
        expiring=expiring,
    )
    return {
        "source": source,
        "balance": _quantize(max(ZERO, balance)),
        "expiring_at_end": _quantize(expiring),
        "observed_daily_draw": _quantize(observed, "0.0001"),
        "minimal_consumption_per_month": _quantize(floor),
        "daily_rate": _quantize(daily_rate, "0.0001"),
        "rate_window": {
            "start": window_start.isoformat(),
            "end": today.isoformat(),
            "days": window_days,
        },
        "end_date": iso_or_none(end_date),
        "limited_by_organization_credit": limited,
        "next_upfront_charge": _next_charge_fields(
            next_charge, balance, daily_rate, today
        ),
        **_projection_fields(projection),
    }


def _next_charge_fields(next_charge, balance, daily_rate, today) -> dict | None:
    """The next up-front charge, and whether the balance left by then covers
    it at the projected rate."""
    if next_charge is None:
        return None
    date, amount = next_charge
    left = balance - (daily_rate or ZERO) * max(0, (date - today).days)
    return {
        "date": date.isoformat(),
        "amount": _quantize(amount),
        "covered_by_balance": left >= amount,
    }


def _earliest(*dates):
    dates = [date for date in dates if date is not None]
    return min(dates) if dates else None


def project_runway(
    *, balance, daily_rate, observed_days, end, today, expiring=None
) -> dict:
    """``project_exhaustion`` for a credit, where a rate that survives too short
    a window is the contractual floor and so can be projected."""
    if daily_rate and observed_days < MIN_HISTORY_DAYS:
        observed_days = MIN_HISTORY_DAYS
    return project_exhaustion(
        remaining=balance,
        daily_rate=daily_rate,
        observed_days=observed_days,
        end=end,
        today=today,
        expiring=expiring,
    )


# Tool

USAGE_INSTRUCTIONS = (
    "Use for 'when will project X run out of GPU-hours / credit?', 'will this "
    "allocation last until it ends?', 'are we using our allocation fast "
    "enough?'. Pass one scope: resource_uuid/resource_name for one allocation, "
    "project_uuid/project_name for every limited resource of a project plus "
    "its credit, or customer_uuid/customer_name for the organization's credit. "
    "Each figure carries a `status`: `runs_out_before_end` (give "
    "projected_exhaustion_date and margin_days, e.g. 'runs out on 14 March, "
    "six weeks before the allocation ends'), `lasts_to_end` (give "
    "projected_unused_at_end: on a fixed-term allocation unused hours are "
    "usually lost), `open_ended` (no end date), `exhausted`, `ended`, `idle` "
    "(nothing used in the window) and `insufficient_history` (fewer than "
    f"{MIN_HISTORY_DAYS} days to average over: say so, do not guess a date). "
    "The rate is the average over rate_window (the current month to date "
    "plus lookback_months full months before it), not a trend; say 'at the "
    "current rate'. Usage arrives per billing period, so check last_reported "
    "before calling a resource idle. A credit's daily_rate is at least its "
    "minimal consumption, which is drawn whether or not it is used; when "
    "limited_by_organization_credit is true other projects draw the same "
    "organization credit, so it can run out sooner. A credit's end_date is "
    "the last day it pays for (a credit set to end on 1 February pays "
    "January, not February). An organization credit "
    "loses only its granted part after end_date (expiring_at_end); prepaid and "
    "earned money stays, so such a credit is `open_ended` and "
    "projected_unused_at_end is the granted credit projected to be lost. For "
    "a credit, charges made up front for a longer period (a quarterly or "
    "annual limit, a prepaid term) are in the balance once drawn but left out "
    "of daily_rate and the projection; next_upfront_charge gives the date "
    "and amount of the next one, if the period is renewed, and whether the "
    "balance projected for that day covers it. For "
    "a credit with linear "
    "minimal consumption the projection is approximate: say so. When "
    "restricted_fields names `components`, the usage is hidden from this user."
)


class ForecastAllocationTool(BaseTool):
    """Burn-rate forecast for resource allocations and credits."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.FORECAST_ALLOCATION,
            category=ToolCategory.ACCOUNT,
            description=(
                "Forecast when an allocation or a credit runs out at the "
                "current rate. For each limited resource component (e.g. "
                "GPU-hours, CPU-hours, storage) returns the limit, its period "
                "and end date, the amount used and remaining, the average daily "
                "rate over an explicit window, the projected exhaustion date "
                "and the margin to the end; for the credit funding a project or "
                "organization, the live balance, the daily draw and the same "
                "projection. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Resource UUID (exact match).",
                    },
                    "resource_name": {
                        "type": "string",
                        "description": "Resource name (icontains) when no UUID is known.",
                    },
                    "project_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Project UUID (exact match).",
                    },
                    "project_name": {
                        "type": "string",
                        "description": "Project name (icontains) when no UUID is known.",
                    },
                    "customer_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Organization UUID; forecasts its credit.",
                    },
                    "customer_name": {
                        "type": "string",
                        "description": "Organization name (icontains).",
                    },
                    "component_type": {
                        "type": "string",
                        "description": (
                            "Only this component type (e.g. 'gpu_hours'); "
                            "all limited components when omitted."
                        ),
                    },
                    "lookback_months": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": MAX_LOOKBACK_MONTHS,
                        "description": (
                            "Full months before the current one to average "
                            f"over (default {DEFAULT_LOOKBACK_MONTHS}). 0 "
                            "averages the current month to date only."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=USAGE_INSTRUCTIONS,
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        values, error = text_arguments(
            arguments,
            "resource_uuid",
            "resource_name",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "component_type",
        )
        if error:
            return {"type": "validation_error", "summary": error}

        lookback = arguments.get("lookback_months")
        if lookback is None:
            lookback = DEFAULT_LOOKBACK_MONTHS
        if (
            isinstance(lookback, bool)
            or not isinstance(lookback, int)
            or not 0 <= lookback <= MAX_LOOKBACK_MONTHS
        ):
            return {
                "type": "validation_error",
                "summary": (
                    f"lookback_months must be an integer from 0 to {MAX_LOOKBACK_MONTHS}."
                ),
            }

        for name in ("resource_uuid", "project_uuid", "customer_uuid"):
            if values[name] and not validate_uuid(values[name]):
                return {
                    "type": "validation_error",
                    "summary": invalid_uuid_message(name, values[name]),
                }

        scopes = [
            kind
            for kind in ("resource", "project", "customer")
            if values[f"{kind}_uuid"] or values[f"{kind}_name"]
        ]
        if not scopes:
            return {
                "type": "validation_error",
                "summary": (
                    "Pass one of resource_uuid/resource_name, "
                    "project_uuid/project_name or customer_uuid/customer_name."
                ),
            }
        if len(scopes) > 1:
            return {
                "type": "validation_error",
                "summary": "Pass only one scope: a resource, a project or an organization.",
            }

        today = timezone.localdate()
        kind = scopes[0]
        component_type = values["component_type"]
        components: list[dict] = []
        restricted: list[str] = []
        credit = None
        truncated = None

        if kind == "resource":
            qs = (
                consumer_resources(access)
                .select_related("offering", "project", "project__customer")
                .prefetch_related("offering__components")
            )
            resource = self._lookup(
                qs, values["resource_uuid"], values["resource_name"]
            )
            if resource is None:
                return {"type": "error", "summary": "Resource not found."}
            scope_obj = resource
            if is_resource_project_only_viewer(access.user, resource):
                # ResourceSerializer withholds usage from these viewers.
                restricted.append("components")
            else:
                components = _component_forecasts(
                    resource,
                    _usage_rows([resource])[resource.id],
                    today,
                    lookback,
                    component_type,
                )
        elif kind == "project":
            project = self._lookup(
                accessible_projects(access).select_related("customer"),
                values["project_uuid"],
                values["project_name"],
            )
            if project is None:
                return {"type": "error", "summary": "Project not found."}
            scope_obj = project
            resources = list(
                consumer_resources(access)
                .filter(project=project)
                .exclude(state=ResourceStates.TERMINATED)
                .exclude(limits={})
                .select_related("offering")
                .prefetch_related("offering__components")
                .order_by("name")
            )
            usage_rows = _usage_rows(resources)
            for resource in resources:
                if is_resource_project_only_viewer(access.user, resource):
                    if "components" not in restricted:
                        restricted.append("components")
                    continue
                components.extend(
                    _component_forecasts(
                        resource,
                        usage_rows[resource.id],
                        today,
                        lookback,
                        component_type,
                    )
                )
            if not component_type:
                credit = _credit_forecast(
                    access, project.customer, project, today, lookback
                )
        else:
            customer = self._lookup(
                accessible_customers(access),
                values["customer_uuid"],
                values["customer_name"],
            )
            if customer is None:
                return {
                    "type": "error",
                    "summary": (
                        "Organization not found. If this is a project name, "
                        "pass it as project_name instead."
                    ),
                }
            scope_obj = customer
            credit = _credit_forecast(access, customer, None, today, lookback)

        # Soonest to run out first: that is what the question is about.
        components.sort(key=_urgency)
        if len(components) > MAX_LIST_RESULTS:
            truncated = len(components)
            components = components[:MAX_LIST_RESULTS]

        data = {
            "scope": {
                "type": kind,
                "uuid": str(scope_obj.uuid),
                "name": scope_obj.name,
            },
            "as_of": today.isoformat(),
            "lookback_months": lookback,
            "components": components,
            "credit": credit,
            "restricted_fields": restricted,
        }
        if truncated is not None:
            data["_truncated"] = True
            data["_total_count"] = truncated

        return {
            "type": "success",
            "data": data,
            "summary": _summary(scope_obj.name, components, credit, restricted),
        }

    @staticmethod
    def _lookup(qs, uuid: str, name: str):
        if uuid:
            return qs.filter(uuid=uuid).first()
        return qs.filter(name__icontains=name).first()


_STATUS_ORDER = {
    Status.EXHAUSTED: 0,
    Status.RUNS_OUT_BEFORE_END: 1,
    Status.OPEN_ENDED: 2,
    Status.LASTS_TO_END: 3,
    Status.INSUFFICIENT_HISTORY: 4,
    Status.IDLE: 5,
    Status.ENDED: 6,
}


def _urgency(component: dict):
    days = component["days_until_exhaustion"]
    return (
        _STATUS_ORDER[component["status"]],
        days if days is not None else math.inf,
        component["resource"]["name"],
        component["type"],
    )


def _summary(name, components, credit, restricted) -> str:
    """One line of counts; the figures are in the data for the model to frame."""
    if not components and credit is None:
        if restricted:
            return f"Usage for {name} is hidden from this user."
        return (
            f"{name} has no limited component reporting usage and no credit "
            "to forecast."
        )
    parts = []
    if components:
        early = sum(1 for c in components if c["status"] == Status.RUNS_OUT_BEFORE_END)
        exhausted = sum(1 for c in components if c["status"] == Status.EXHAUSTED)
        parts.append(
            f"{len(components)} component(s): {early} projected to run out "
            f"before their end, {exhausted} exhausted"
        )
    if credit is not None:
        parts.append(f"credit: {credit['status']}")
    return f"Forecast for {name}: " + "; ".join(parts) + "."


tool_registry.register(ForecastAllocationTool())
