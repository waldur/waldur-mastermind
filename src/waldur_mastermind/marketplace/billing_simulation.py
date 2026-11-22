"""Price a change to a customer's resources the way the invoice will bill it.

A cost estimate built from plan prices (``Plan.get_estimate``) misses what the
invoice applies: the plan unit (a per-day plan is billed per day of the month),
volume discounts aggregated over the whole customer, promotion campaigns, and
the whole-GB rounding of OpenStack limits. Re-implementing those rules beside
the billing code would drift from it.

So an estimate runs the billing code itself. It creates the customer's invoice
for a reference month inside a savepoint, bills every billable resource of the
customer into it with the change applied in memory, applies the volume
discounts, reads the items and rolls everything back. It runs once for the
current state and once for the changed state; the difference is the cost of
the change.

The figures are those of a whole month in the steady state: the month in which
a change happens is prorated by the invoice and is not estimated. One-off fees
(one-time components of a new resource, the plan-switch fee) are reported
separately. Usage-based components are not estimated, since there is no usage
to bill; they are listed with the reason.

Signal handlers that would act on the simulated items (cost-policy
evaluation, price-estimate updates, carried-over usage) check
``invoices.simulation.is_active()`` and stand aside while a simulation runs.
"""

from __future__ import annotations

import dataclasses
import datetime
from calendar import monthrange
from collections import defaultdict
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.core.middleware import skip_side_effects
from waldur_core.structure.models import Customer
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices import simulation
from waldur_mastermind.marketplace import billing_discount, billing_mode
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.billing import MarketplaceBillingService
from waldur_mastermind.marketplace.billing_limit import LimitPeriodProcessor
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)

RESIZE = "resize"
SWITCH = "switch"
ADD = "add"
REMOVE = "remove"
ACTIONS = (RESIZE, SWITCH, ADD, REMOVE)

ONE_OFF_TYPES = (BillingTypes.ONE_TIME, BillingTypes.ON_PLAN_SWITCH)
CREATE = OrderTypes.CREATE
UPDATE = OrderTypes.UPDATE

DAYS_IN_YEAR = 365
HOURS_IN_YEAR = 365 * 24


class SimulationError(Exception):
    """The change cannot be simulated as given."""


@dataclasses.dataclass
class Change:
    """One change to a customer's resources.

    - ``resize``: ``resource`` gets ``limits`` (merged into its current limits).
    - ``switch``: ``resource`` moves to ``plan``.
    - ``add``: a new resource on ``plan`` in ``project`` with ``limits``.
    - ``remove``: ``resource`` is no longer billed.
    """

    action: str
    resource: marketplace_models.Resource | None = None
    plan: marketplace_models.Plan | None = None
    limits: dict | None = None
    project: object | None = None
    name: str = ""

    def __post_init__(self):
        if self.action not in ACTIONS:
            raise SimulationError(f"Unknown action {self.action!r}.")
        if self.action in (RESIZE, SWITCH, REMOVE) and self.resource is None:
            raise SimulationError(f"A {self.action} needs a resource.")
        if self.action == RESIZE and not self.limits:
            raise SimulationError("A resize needs new limits.")
        if self.action in (SWITCH, ADD) and self.plan is None:
            raise SimulationError(f"A {self.action} needs a plan.")
        if self.action == ADD and self.project is None:
            raise SimulationError("An add needs a project.")
        if (
            self.action == SWITCH
            and self.plan is not None
            and self.resource is not None
            and self.plan.offering_id != self.resource.offering_id
        ):
            raise SimulationError("A switch must stay within the offering.")


@dataclasses.dataclass
class Line:
    """One invoice item the simulated month would contain."""

    resource_uuid: str
    resource_name: str
    offering_name: str
    plan_name: str
    component_type: str
    billing_type: str
    unit: str
    quantity: Decimal
    unit_price: Decimal
    price: Decimal
    is_discount: bool
    is_one_off: bool
    is_added: bool
    # A quarterly or annual limit is billed once for its whole period.
    months: int = 1
    # The unit the line's price is counted in over the month: a discount
    # line is a single quantity, but it scales with the line it discounts.
    period_unit: str = ""

    @property
    def monthly_price(self) -> Decimal:
        """The line's share of one month."""
        return self.price / self.months

    @property
    def key(self):
        return (self.resource_uuid, self.component_type, self.is_discount)


@dataclasses.dataclass
class Simulation:
    """The items of one simulated month."""

    year: int
    month: int
    lines: list[Line]
    not_estimated: list[dict]
    # The resources the additions created, in the order of their changes.
    added: list[str] = dataclasses.field(default_factory=list)

    @property
    def recurring(self) -> list[Line]:
        return [line for line in self.lines if not line.is_one_off]

    @property
    def one_off(self) -> list[Line]:
        return [line for line in self.lines if line.is_one_off]

    @property
    def monthly_total(self) -> Decimal:
        return quantize_price(
            sum((line.monthly_price for line in self.recurring), Decimal(0))
        )

    @property
    def one_off_total(self) -> Decimal:
        return quantize_price(sum((line.price for line in self.one_off), Decimal(0)))

    @property
    def yearly_total(self) -> Decimal:
        return self.yearly_of(self.recurring)

    def yearly_of(self, lines: list[Line]) -> Decimal:
        """The recurring cost of ``lines`` over a year: per-day and per-hour
        items are scaled from this month's days or hours to a 365-day year,
        so the figure does not depend on the reference month; quarterly and
        annual items count as often as they recur in a year."""
        days = monthrange(self.year, self.month)[1]
        total = Decimal(0)
        for line in lines:
            unit = line.period_unit or line.unit
            if line.months > 1:
                total += line.price * 12 / line.months
            elif unit == invoice_models.Units.PER_DAY:
                total += line.price / days * DAYS_IN_YEAR
            elif unit == invoice_models.Units.PER_HOUR:
                total += line.price / (days * 24) * HOURS_IN_YEAR
            else:
                total += line.price * 12
        return quantize_price(total)


@dataclasses.dataclass
class Estimate:
    current: Simulation
    changed: Simulation

    @property
    def monthly_difference(self) -> Decimal:
        return self.changed.monthly_total - self.current.monthly_total

    @property
    def yearly_difference(self) -> Decimal:
        return self.changed.yearly_total - self.current.yearly_total

    @property
    def one_off_total(self) -> Decimal:
        return self.changed.one_off_total

    def differences(self) -> list[dict]:
        """Recurring cost per resource and component, before and after."""
        before = defaultdict(Decimal)
        after = defaultdict(Decimal)
        names = {}
        for line in self.current.recurring:
            before[line.key] += line.monthly_price
            names[line.key] = line
        for line in self.changed.recurring:
            after[line.key] += line.monthly_price
            names[line.key] = line
        rows = []
        for key in sorted(set(before) | set(after), key=lambda k: tuple(map(str, k))):
            difference = after[key] - before[key]
            if not difference and before[key] == after[key] == 0:
                continue
            line = names[key]
            rows.append(
                {
                    "resource_uuid": line.resource_uuid,
                    "resource_name": line.resource_name,
                    "component_type": line.component_type,
                    "billing_type": line.billing_type,
                    "unit": line.unit,
                    "is_discount": line.is_discount,
                    "current": quantize_price(before[key]),
                    "changed": quantize_price(after[key]),
                    "difference": quantize_price(difference),
                }
            )
        return rows


def _first_of_month(month: datetime.date) -> datetime.date:
    """Any day stands for its whole month, as an invoice covers one."""
    return datetime.date(month.year, month.month, 1)


def default_month(now=None) -> datetime.date:
    """The month after the current one: its invoice does not exist yet."""
    # Local time, as create_monthly_invoices decides which month is current.
    now = timezone.localtime(now or timezone.now())
    return (core_utils.month_end(now) + datetime.timedelta(days=1)).date()


def estimate(
    customer: Customer, changes: list[Change], month: datetime.date | None = None
) -> Estimate:
    """The monthly cost of ``customer`` before and after ``changes``."""
    month = _first_of_month(month or default_month())
    return Estimate(
        current=simulate(customer, [], month),
        changed=simulate(customer, changes, month),
    )


def simulate(
    customer: Customer, changes: list[Change], month: datetime.date | None = None
) -> Simulation:
    """Bill ``customer`` for ``month`` with ``changes`` applied, then undo it."""
    month = _first_of_month(month or default_month())
    for change in changes:
        if change.resource is not None and (
            change.resource.project.customer_id != customer.id
        ):
            raise SimulationError(
                f"Resource {change.resource.uuid.hex} belongs to another customer."
            )
        if change.project is not None and change.project.customer_id != customer.id:
            raise SimulationError("The project belongs to another customer.")
        if change.plan is not None and (
            change.plan.archived
            or change.plan.offering.state == OfferingStates.ARCHIVED
        ):
            raise SimulationError(f"Plan {change.plan.name} cannot be ordered.")
        if (
            change.action == SWITCH
            and change.resource is not None
            and change.plan is not None
            and change.plan.id == change.resource.plan_id
        ):
            raise SimulationError("The resource is already on this plan.")

    if invoice_models.Invoice.objects.filter(
        customer=customer, year=month.year, month=month.month
    ).exists():
        raise SimulationError(
            f"The invoice for {month.year}-{month.month:02d} already exists; "
            "pick a month that has not been invoiced yet."
        )

    with simulation.active(), skip_side_effects():
        with transaction.atomic():
            try:
                return _simulate(customer, changes, month)
            finally:
                transaction.set_rollback(True)


def _billable_resources(customer):
    return list(
        marketplace_models.Resource.objects.filter(project__customer=customer)
        .exclude(state__in=[ResourceStates.CREATING, ResourceStates.TERMINATED])
        .filter(offering__billable=True)
        .select_related("offering", "plan", "project", "project__customer")
        .distinct()
        .order_by("pk")
    )


def _simulate(customer, changes, month) -> Simulation:
    start = core_utils.month_start(
        timezone.make_aware(datetime.datetime(month.year, month.month, 1))
    )
    end = core_utils.month_end(start)

    not_estimated = []
    resources = {}
    for resource in _billable_resources(customer):
        if resource.end_date and resource.end_date < month:
            # Terminated by its end date before the month starts.
            continue
        resources[resource.pk] = resource
    switched, added, removed = set(), set(), set()
    added_uuids = []
    for change in changes:
        if change.action == ADD:
            resource = _add_resource(change, start)
            resources[resource.pk] = resource
            added.add(resource.pk)
            added_uuids.append(resource.uuid.hex)
            continue
        if change.resource.pk in removed:
            raise SimulationError(
                f"Resource {change.resource.uuid.hex} is removed by an earlier change."
            )
        resource = resources.get(change.resource.pk)
        if resource is None:
            raise SimulationError(
                f"Resource {change.resource.uuid.hex} is not billed: it is "
                "terminated, still being created, past its end date, or on an "
                "offering that is not billable."
            )
        if change.action == REMOVE:
            del resources[resource.pk]
            removed.add(resource.pk)
        elif change.action == RESIZE:
            not_estimated += _unpriced_limit_changes(resource, change.limits)
            resource.limits = {**(resource.limits or {}), **change.limits}
        elif change.action == SWITCH:
            resource.plan = change.plan
            switched.add(resource.pk)

    _apply_future_prices(resources.values(), month)

    try:
        invoice = invoice_models.Invoice.objects.create(
            customer=customer, year=month.year, month=month.month
        )
    except IntegrityError:
        # The month's invoice was created meanwhile. Only this one: any other
        # integrity error is a fault, not a month to pick again.
        raise SimulationError(
            f"The invoice for {month.year}-{month.month:02d} already exists; "
            "pick a month that has not been invoiced yet."
        )
    periods = {}
    for resource in resources.values():
        resource_end = end
        if resource.end_date and resource.end_date <= end.date():
            # Billed up to its end date, when it is terminated.
            resource_end = timezone.make_aware(
                datetime.datetime.combine(resource.end_date, datetime.time.max)
            )
            not_estimated.append(
                {
                    "resource_uuid": resource.uuid.hex,
                    "resource_name": resource.name,
                    "component_type": "",
                    "unit_price": Decimal(0),
                    "reason": f"ends on {resource.end_date}: billed up to that "
                    "day only",
                }
            )
        MarketplaceBillingService.bill_resource(resource, invoice, start, resource_end)
        periods.update(_bill_long_periods(resource, invoice, start))

    one_off_pks = set()
    for pk in added:
        one_off_pks |= _bill_one_off(resources[pk], invoice, start, end, CREATE)
    for pk in switched:
        one_off_pks |= _bill_one_off(resources[pk], invoice, start, end, UPDATE)

    billing_discount.apply_aggregated_volume_discounts(invoice, estimate=True)

    lines = _read_lines(invoice, one_off_pks, added, periods)
    return Simulation(
        year=month.year,
        month=month.month,
        lines=lines,
        not_estimated=not_estimated + _not_estimated(resources.values()),
        added=added_uuids,
    )


LONG_PERIODS = {LimitPeriods.QUARTERLY: 3, LimitPeriods.ANNUAL: 12}


def _apply_future_prices(resources, month):
    """The monthly task copies scheduled prices to the current ones before it
    bills a new month; do the same, inside the rolled-back transaction, for
    the plans in use."""
    if month <= timezone.localdate().replace(day=1):
        return
    plan_ids = {resource.plan_id for resource in resources if resource.plan_id}
    marketplace_models.PlanComponent.objects.filter(
        plan_id__in=plan_ids, future_price__isnull=False
    ).exclude(future_price=F("price")).update(price=F("future_price"))


def _bill_long_periods(resource, invoice, start) -> dict:
    """Quarterly and annual limits are billed once, in the first month of
    their period, so a single month shows either all of it or none. Bill the
    whole period containing the month instead, and remember how many months
    it covers so that each month carries its share."""
    periods = {}
    if not resource.plan:
        return periods
    for plan_component in resource.plan.components.all():
        component = plan_component.component
        if not component:
            continue
        effective = billing_mode.resolve_component(component, resource.plan)
        months = LONG_PERIODS.get(effective.limit_period)
        if effective.billing_type != BillingTypes.LIMIT or not months:
            continue
        invoice.items.filter(resource=resource, plan_component=plan_component).delete()
        before = set(invoice.items.values_list("pk", flat=True))
        LimitPeriodProcessor.bill_period(resource, plan_component, invoice, start)
        for pk in set(invoice.items.values_list("pk", flat=True)) - before:
            periods[pk] = months
    return periods


def _unpriced_limit_changes(resource, limits) -> list[dict]:
    """A change to a total limit or a prepaid one-time limit is charged at
    once, as a supplement for the rest of the period, which a steady month
    does not show."""
    result = []
    if not resource.plan:
        return result
    for plan_component in resource.plan.components.select_related("component"):
        component = plan_component.component
        if not component or component.type not in limits:
            continue
        if limits[component.type] == (resource.limits or {}).get(component.type):
            continue
        effective = billing_mode.resolve_component(component, resource.plan)
        if (
            effective.billing_type == BillingTypes.LIMIT
            and effective.limit_period == LimitPeriods.TOTAL
        ) or (effective.billing_type == BillingTypes.ONE_TIME and effective.is_prepaid):
            result.append(
                {
                    "resource_uuid": resource.uuid.hex,
                    "resource_name": resource.name,
                    "component_type": component.type,
                    "unit_price": plan_component.price,
                    "reason": "changing this limit is charged at once for the "
                    "rest of its period; that charge is not estimated",
                }
            )
    return result


def _add_resource(change: Change, start) -> marketplace_models.Resource:
    """A resource row for an addition, with the creation order that would
    bring it: billing looks for that order to apply a promotion campaign.
    ``bulk_create`` saves both without signals, so nothing reacts to a
    resource that will never exist."""
    plan = change.plan
    if plan is None:
        raise SimulationError("An add needs a plan.")
    resource = marketplace_models.Resource(
        name=change.name or "new resource",
        project=change.project,
        offering=plan.offering,
        plan=plan,
        limits=dict(change.limits or {}),
        state=ResourceStates.OK,
    )
    (resource,) = marketplace_models.Resource.objects.bulk_create([resource])
    marketplace_models.Order.objects.bulk_create(
        [
            marketplace_models.Order(
                type=CREATE,
                state=OrderStates.DONE,
                resource=resource,
                project=change.project,
                offering=plan.offering,
                plan=plan,
                limits=dict(change.limits or {}),
            )
        ]
    )
    marketplace_models.Resource.objects.filter(pk=resource.pk).update(created=start)
    resource.refresh_from_db()
    return resource


def _bill_one_off(resource, invoice, start, end, order_type) -> set[int]:
    """Bill what the order itself charges: one-time components and one-time
    limits of a new resource, the switch fee of a plan change. Returns the
    primary keys of the items created."""
    before = set(invoice.items.values_list("pk", flat=True))
    for plan_component in resource.plan.components.all():
        offering_component = plan_component.component
        if not offering_component:
            continue
        effective = billing_mode.resolve_component(offering_component, resource.plan)
        if effective.billing_type == BillingTypes.LIMIT:
            if order_type == CREATE and effective.limit_period == LimitPeriods.TOTAL:
                LimitPeriodProcessor.process_creation(
                    resource, plan_component, invoice, start, end, order_type
                )
        elif effective.billing_type in ONE_OFF_TYPES:
            MarketplaceBillingService.bill_component(
                resource, plan_component, invoice, start, end, order_type
            )
    return set(invoice.items.values_list("pk", flat=True)) - before


def _read_lines(invoice, one_off_pks, added, periods=None) -> list[Line]:
    periods = periods or {}
    lines = []
    items = list(
        invoice.items.select_related(
            "resource", "resource__offering", "plan_component", "plan_component__plan"
        ).order_by("pk")
    )
    # A discount line is spread and scaled like the line it discounts.
    by_uuid = {item.uuid.hex: item for item in items}
    # A discount line takes its kind from the line it discounts: it shares its
    # resource and plan component.
    one_off_components = {
        (item.resource_id, item.plan_component_id)
        for item in items
        if item.pk in one_off_pks
    }
    for item in items:
        details = item.details or {}
        plan_component = item.plan_component
        resource = item.resource
        is_discount = bool(details.get("is_discount"))
        discounted = (
            by_uuid.get(details.get("discount_of_item"), item) if is_discount else item
        )
        is_one_off = item.pk in one_off_pks or (
            is_discount
            and (item.resource_id, item.plan_component_id) in one_off_components
        )
        billing_type = ""
        if plan_component and plan_component.component:
            billing_type = billing_mode.resolve_component(
                plan_component.component, plan_component.plan
            ).billing_type
        lines.append(
            Line(
                resource_uuid=resource.uuid.hex if resource else "",
                resource_name=resource.name if resource else item.name,
                offering_name=resource.offering.name if resource else "",
                plan_name=plan_component.plan.name if plan_component else "",
                component_type=details.get("offering_component_type", "")
                or (plan_component.component.type if plan_component else ""),
                billing_type=billing_type,
                unit=item.unit,
                quantity=Decimal(item.quantity),
                unit_price=Decimal(item.unit_price),
                price=item.price,
                is_discount=is_discount,
                is_one_off=is_one_off,
                is_added=bool(resource and resource.pk in added),
                months=periods.get(discounted.pk, 1),
                period_unit=discounted.unit,
            )
        )
    return lines


def _not_estimated(resources) -> list[dict]:
    """Components the simulation cannot price: usage is billed as it is
    reported, and a simulated month has none."""
    result = []
    for resource in resources:
        if not resource.plan:
            continue
        for plan_component in resource.plan.components.all():
            component = plan_component.component
            if not component:
                continue
            effective = billing_mode.resolve_component(component, resource.plan)
            if effective.billing_type == BillingTypes.USAGE and plan_component.price:
                result.append(
                    {
                        "resource_uuid": resource.uuid.hex,
                        "resource_name": resource.name,
                        "component_type": component.type,
                        "unit_price": plan_component.price,
                        "reason": "usage-based: billed as usage is reported",
                    }
                )
    return result
