"""What a project's credit can still pay, and whether it is overdrawn.

``ProjectCredit.value`` is a running balance, not a fixed allocation: the
month-end compensation run lowers it by what it draws and writes the draw as
negative invoice items. So the balance can never be ``value`` less what the
project's invoices add up to. Compensated cost cancels out of that sum, but
everything the credit never paid stays in it: cost from before the credit
existed, cost on offerings the credit does not cover, and cost an exhausted
credit left on the invoice in earlier months. A credit granted to a project
with a billing history read as half spent, or overdrawn, before anything was
drawn from it.

The balance here is the one the project cost policy reads: the live balances
of the allocation and of the organization credit funding it
(``settlement.live_balances``), whichever is lower. Overdrawn means this
month's cost that the credit is eligible to pay is more than it actually draws,
so the rest lands on the invoice.
"""

import dataclasses
import datetime
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from dateutil.relativedelta import relativedelta

from waldur_mastermind.chat.tools.output_schemas import BOOLEAN, STRING, nullable
from waldur_mastermind.invoices.compensations import MonthlyCompensation
from waldur_mastermind.invoices.models import CustomerCredit, creditable_items
from waldur_mastermind.invoices.settlement import live_balances

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.resources.models import Resource


ZERO = Decimal(0)


class Sources:
    PROJECT = "project"
    ORGANIZATION = "organization"


class Reasons:
    #: The month being drawn is not paid: the month-end run zeroes the
    #: allocation first (`expires_before_paying`).
    EXPIRED = "expired"
    ALLOCATION_EXHAUSTED = "allocation_exhausted"
    #: The organization credit cannot pay: it ran out, or its granted part
    #: expires before the month is paid and what stays does not cover it.
    ORGANIZATION_CREDIT_EXHAUSTED = "organization_credit_exhausted"


@dataclasses.dataclass(frozen=True)
class CreditStanding:
    #: What the credit can still pay: the lower of the allocation's and the
    #: organization credit's live balances, never below zero.
    balance: Decimal
    #: The allocation's own live balance, before the organization credit caps it.
    allocation_balance: Decimal
    #: Which of the two balances binds; the organization credit on a tie and
    #: when there is none, as in the project cost policy.
    source: str
    eligible_cost_this_month: Decimal
    drawn_this_month: Decimal
    expired: bool

    @property
    def uncovered_this_month(self) -> Decimal:
        return max(ZERO, self.eligible_cost_this_month - self.drawn_this_month)

    @property
    def is_overdrawn(self) -> bool:
        return self.uncovered_this_month > 0

    @property
    def limited_by_organization_credit(self) -> bool:
        return self.source == Sources.ORGANIZATION

    @property
    def overdrawn_reason(self) -> str | None:
        if not self.is_overdrawn:
            return None
        if self.expired:
            return Reasons.EXPIRED
        # Also when the organization credit's granted part expires before the
        # month is paid: it is the organization credit that cannot pay.
        if self.limited_by_organization_credit:
            return Reasons.ORGANIZATION_CREDIT_EXHAUSTED
        return Reasons.ALLOCATION_EXHAUSTED


def expires_before_paying(credit, month: datetime.date) -> bool:
    """Whether ``credit`` is zeroed before it pays for ``month``.

    The month-end run (`invoices.tasks.finalize_previous_invoices`) calls
    `set_to_zero_overdue_credits` with the first day of the month after the one
    it closes, and only then compensates. `expire_overdue_credits` zeroes
    credits with `end_date < effective_date`, so an end date of 1 February pays
    January, and nothing of February. The same predicate, against the same
    date, is used here.
    """
    effective_date = month + relativedelta(months=1)
    return bool(credit.end_date and credit.end_date < effective_date)


class _Customer:
    """Everything about one customer the standings of its projects share."""

    def __init__(self, customer):
        self._lasting = None
        self.credit = CustomerCredit.objects.filter(customer=customer).first()
        self.simulation = None
        self.eligible: dict[int, Decimal] = defaultdict(lambda: ZERO)
        if self.credit is None:
            # Nothing funds an allocation and nothing defines eligible cost.
            return
        self.simulation = MonthlyCompensation(customer, restore_written=True)
        invoice = self.simulation.invoice
        if invoice is None:
            return
        # One pass over the invoice for every project, measured on the invoice
        # the simulation draws against, so that both describe the same month.
        items, reduction_by_item = creditable_items(invoice, self.credit)
        for item in items:
            cost = item.price + reduction_by_item.get(item.uuid.hex, ZERO)
            # creditable_items leaves out items without a resource.
            resource = cast("Resource", item.resource)
            self.eligible[resource.project_id] += max(cost, ZERO)

    def lasting(self) -> Decimal:
        """What of the organization credit survives its end date: only granted
        credit expires, prepaid and earned money stays."""
        if self._lasting is None:
            # Asked only of a customer with a simulation, hence with a credit.
            credit = cast("CustomerCredit", self.credit)
            self._lasting = Decimal(credit.paid_balance + credit.withdrawable_balance)
        return self._lasting


class CreditStandings:
    """Standings of project credits, with one simulation per customer."""

    def __init__(self):
        self._customers: dict[int, _Customer] = {}

    def _customer(self, customer) -> _Customer:
        if customer.id not in self._customers:
            self._customers[customer.id] = _Customer(customer)
        return self._customers[customer.id]

    def of(self, project_credit) -> CreditStanding:
        project = project_credit.project
        customer = self._customer(project.customer)
        month = (
            customer.simulation.billing_period
            if customer.simulation is not None
            and customer.simulation.billing_period is not None
            else datetime.date.today().replace(day=1)
        )
        expired = expires_before_paying(project_credit, month)
        if customer.simulation is None:
            return CreditStanding(
                balance=ZERO,
                allocation_balance=Decimal(project_credit.value),
                source=Sources.ORGANIZATION,
                eligible_cost_this_month=ZERO,
                drawn_this_month=ZERO,
                expired=expired,
            )
        allocation, organization = live_balances(
            project_credit, customer.credit, customer.simulation
        )
        drawn = Decimal(customer.simulation.get_project_usage_draw(project))
        # The simulation ignores end dates, while the month-end run expires
        # credits before it compensates the month: an expired allocation pays
        # nothing of it, and an organization credit past its end keeps only
        # its prepaid and earned money. Until the simulation models expiry
        # (sibling projects' figures still count the expired credit), the
        # month's figures here are corrected for it.
        if expired:
            allocation = ZERO
            drawn = ZERO
        if expires_before_paying(customer.credit, month):
            # What stays pays this month first; what is left of it after the
            # month's draw is what remains.
            lasting = max(ZERO, customer.lasting())
            paid = min(drawn, lasting)
            organization = max(
                ZERO, lasting - Decimal(customer.simulation.customer_usage_draw)
            )
            # What the organization cannot pay is not taken from the
            # allocation either.
            allocation += drawn - paid
            drawn = paid
        source = Sources.PROJECT if allocation < organization else Sources.ORGANIZATION
        return CreditStanding(
            balance=max(ZERO, min(allocation, organization)),
            allocation_balance=max(ZERO, allocation),
            source=source,
            eligible_cost_this_month=customer.eligible[project.id],
            drawn_this_month=drawn,
            expired=expired,
        )


# What the three credit tools return for a standing, so that they agree.

STANDING_SCHEMA = {
    "balance_remaining": STRING,
    "allocation_balance": STRING,
    "limited_by_organization_credit": BOOLEAN,
    "is_overdrawn": BOOLEAN,
    "uncovered_this_month": STRING,
    "overdrawn_reason": nullable(
        {
            "type": "string",
            "enum": [
                Reasons.EXPIRED,
                Reasons.ALLOCATION_EXHAUSTED,
                Reasons.ORGANIZATION_CREDIT_EXHAUSTED,
            ],
        }
    ),
}

STANDING_INSTRUCTIONS = (
    " balance_remaining is what the project's credit can still pay now: the "
    "lower of its allocation (allocation_balance) and the organization credit "
    "funding it, after this month's usage so far. When "
    "limited_by_organization_credit is true the organization credit is what "
    "binds. It is not value minus spent_to_date, which also counts cost the "
    "credit never paid (from before it existed, or on offerings it does not "
    "cover). is_overdrawn means this month's cost the credit could pay "
    "exceeds what it draws, by uncovered_this_month; overdrawn_reason says "
    "whether the allocation expired (its end date comes before this month is "
    "paid, so it pays none of it), ran out, or the "
    "organization credit ran out."
)


def standing_fields(standing: CreditStanding) -> dict:
    return {
        "balance_remaining": str(standing.balance),
        "allocation_balance": str(standing.allocation_balance),
        "limited_by_organization_credit": standing.limited_by_organization_credit,
        "is_overdrawn": standing.is_overdrawn,
        "uncovered_this_month": str(standing.uncovered_this_month),
        "overdrawn_reason": standing.overdrawn_reason,
    }


def describe(name: str, standing: CreditStanding, end_date) -> str:
    """One sentence on a project's credit, naming what binds or ran out."""
    uncovered = standing.uncovered_this_month
    reason = standing.overdrawn_reason
    if reason == Reasons.EXPIRED:
        return (
            f"{name}'s project credit ends on {end_date}, before this month is "
            f"paid, so {uncovered} of this month's eligible cost is not covered."
        )
    if reason == Reasons.ORGANIZATION_CREDIT_EXHAUSTED:
        return (
            f"{name} is OVERDRAWN: the organization credit funding it has run "
            f"out, leaving {uncovered} of this month's eligible cost uncovered."
        )
    if reason == Reasons.ALLOCATION_EXHAUSTED:
        return (
            f"{name} is OVERDRAWN: its project credit has run out, leaving "
            f"{uncovered} of this month's eligible cost uncovered."
        )
    text = f"{name} has {standing.balance} project credit available"
    if (
        standing.limited_by_organization_credit
        and standing.allocation_balance > standing.balance
    ):
        text += (
            " (limited by the organization credit; the allocation itself has "
            f"{standing.allocation_balance} left)"
        )
    return text
