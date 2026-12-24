import datetime
import decimal
import logging
from typing import TYPE_CHECKING

import reversion
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core import exceptions
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum, Value
from django.db.models.functions import Abs, Ceil, Sign
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.invoices import (
    compensations as invoices_compensation,
)
from waldur_mastermind.invoices import (
    models as invoices_models,
)
from waldur_mastermind.invoices import utils as invoices_utils
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, LimitPeriods
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.usage import models as usage_models

from . import enums, structures
from . import eta as policy_eta

logger = logging.getLogger(__name__)

# Mapping from OfferingComponent.limit_period to PeriodMixin.Periods
LIMIT_PERIOD_TO_POLICY_PERIOD = {
    LimitPeriods.MONTH: invoices_models.PeriodMixin.Periods.MONTH_1,
    LimitPeriods.QUARTERLY: invoices_models.PeriodMixin.Periods.MONTH_3,
    LimitPeriods.ANNUAL: invoices_models.PeriodMixin.Periods.MONTH_12,
    LimitPeriods.TOTAL: invoices_models.PeriodMixin.Periods.TOTAL,
}

# Reverse mapping: PeriodMixin.Periods → LimitPeriods
POLICY_PERIOD_TO_LIMIT_PERIOD = {v: k for k, v in LIMIT_PERIOD_TO_POLICY_PERIOD.items()}


class Policy(
    TimeStampedModel,
    core_models.UuidMixin,
):
    trigger_class = NotImplemented
    observable_classes = [resources_models.Resource]

    if TYPE_CHECKING:
        # Every concrete policy sets these.
        available_actions: set[str]
        actions: models.CharField

        @property
        def scope(
            self,
        ) -> (
            structure_models.Project
            | structure_models.Customer
            | catalog_models.Offering
        ): ...

    else:
        available_actions = NotImplemented
        actions = NotImplemented
        scope = NotImplemented

    has_fired = models.BooleanField(default=False)
    fired_datetime = models.DateTimeField(null=True, blank=True, editable=False)
    created_by = models.ForeignKey["core_models.User | None"](
        on_delete=models.CASCADE,
        to=settings.AUTH_USER_MODEL,
        related_name="+",
        blank=True,
        null=True,
    )
    options = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Fields for saving actions extra data. Keys are name of actions."),
    )

    @staticmethod
    def get_scope_from_observable_object(observable_object):
        return

    def get_scope_homeport_url(self):
        return

    def is_triggered(self):
        """Checking if the policy needs to be applied."""
        raise NotImplementedError()

    def get_all_actions(self) -> list[structures.PolicyAction]:
        from . import policy_actions

        actions: list[structures.PolicyAction] = []

        for action_name in self.actions.split(","):
            if action_name in self.available_actions:
                actions.append(policy_actions.POLICY_ACTIONS[action_name])

        return actions

    def report_unsupported_actions(self):
        """Record an event if the policy, having just acted, restricted nothing.

        A failure is only logged: the policy has already acted, and the
        policies evaluated after it must still get their turn.
        """
        from . import policy_actions

        try:
            # A failed query must not break a transaction the caller has open.
            with transaction.atomic():
                policy_actions.report_unsupported_actions(self)
        except Exception:
            logger.exception(
                "Failed to report unsupported actions of policy %s", self.uuid.hex
            )

    def get_threshold_actions(self) -> list[structures.PolicyAction]:
        actions = self.get_all_actions()
        return [
            action
            for action in actions
            if action.action_type == enums.PolicyActionTypes.THRESHOLD
        ]

    def get_immediate_actions(self) -> list[structures.PolicyAction]:
        actions = self.get_all_actions()
        return [
            action
            for action in actions
            if action.action_type == enums.PolicyActionTypes.IMMEDIATE
        ]

    def __str__(self):
        return f"{self.__class__.__name__} for {self.scope.__class__.__name__} {getattr(self.scope, 'name')}. UUID: {self.scope.uuid.hex}."

    class Meta:
        abstract = True


class EstimatedCostPolicyMixin(invoices_models.PeriodMixin):
    trigger_class = invoices_models.InvoiceItem

    if TYPE_CHECKING:
        # Each policy with the mixin reads its own scope's items.
        def _cost_inputs(
            self, compensation=None
        ) -> tuple[models.QuerySet[invoices_models.InvoiceItem], decimal.Decimal]: ...

    limit_cost = models.IntegerField()

    #: Whether the evaluated cost is reduced by a customer's credit. False here
    #: because an offering policy spans many customers, so no single credit
    #: applies; the scoped policies below override it.
    uses_credit_compensation = False

    #: The gate a triggered policy reports when it takes no credit into
    #: account. An offering policy spans many customers, so it has no credit at
    #: all; a project policy with `use_credit=False` ignores the credit it has.
    uncredited_gate = structures.PolicyGates.NO_CREDIT

    #: Whether `evaluate` / `would_trigger` can price in a resource about to be
    #: created. False for offering policies: their cost spans many customers
    #: and applies only to some of them, which the added-cost path does not
    #: model, so `_check_offering_policies` keeps its own check.
    supports_added_cost = True

    def is_triggered(self):
        return self.evaluate().triggered

    def would_trigger(self, added_cost=0, offering=None, compensation=None) -> bool:
        """Whether the policy fires with `added_cost` more invoiced on
        `offering`; see `evaluate`."""
        return self.evaluate(added_cost, offering, compensation).triggered

    def evaluate(
        self, added_cost=0, offering=None, compensation=None
    ) -> structures.PolicyDecision:
        """Evaluate the policy and record why it fires or not.

        With nothing added this is the policy's own evaluation. The
        resource-creation check passes the new resource's cost and offering, so
        it asks the same question through the same code. `compensation` lets a
        caller checking several policies of one customer share a single
        MonthlyCompensation simulation.

        The policy's own evaluation (nothing added) is also kept on the
        instance as `decision`, so the actions it runs can put the figures that
        decided it into their events. A hypothetical with `added_cost` is not
        kept: it describes a resource that may never exist.

        The kept decision is a snapshot of this evaluation, not live state: it
        stays on the instance until the next own evaluation replaces it, so an
        action run later on the same instance without re-evaluating would
        report these figures. Evaluate first when that matters.
        """
        added_cost = decimal.Decimal(added_cost or 0)
        if added_cost and not self.supports_added_cost:
            raise NotImplementedError(
                f"{type(self).__name__} cannot evaluate an added cost; "
                "its resource-creation check is in policy/handlers.py."
            )
        if self.uses_credit_compensation:
            decision = self._credit_gates(
                compensation or self._new_compensation(), added_cost, offering
            )
        else:
            invoice_items, deduction = self._cost_inputs()
            cost = self._evaluated_cost(invoice_items, deduction) + added_cost
            triggered = cost > self.limit_cost
            decision = self._decision(
                triggered,
                self.uncredited_gate
                if triggered
                else structures.PolicyGates.COST_BELOW_LIMIT,
                cost,
                deduction,
            )
        if not added_cost:
            self.decision = decision
        return decision

    def _decision(self, triggered, gate, cost, deduction) -> structures.PolicyDecision:
        return structures.PolicyDecision(
            triggered=triggered,
            gate=gate,
            evaluated_cost=decimal.Decimal(cost),
            credit_deduction=decimal.Decimal(deduction),
            limit_cost=self.limit_cost,
            period=self.period,
            use_credit=self.uses_credit_compensation,
        )

    def _evaluated_cost(self, invoice_items, compensation=0) -> decimal.Decimal:
        """The cost this policy compares against ``limit_cost``.

        Exposed as ``current_cost`` on the API so clients render the figure the
        policy actually evaluates instead of re-deriving it. The derivation has
        moved twice already, and each time a client copy silently fell out of
        step.
        """
        return self._scoped_cost(self._window_items(invoice_items)) - compensation

    def get_cost_breakdown(self, compensation=None) -> structures.CostBreakdown:
        """``current_cost`` split into the parts it is made of.

        The window's items are split into cost and credit compensation by
        ``credit_compensation_q``, and ``_pending_compensation`` adds only what
        is not written yet, so the parts add up to ``current_cost`` exactly.
        """
        invoice_items, pending = self._cost_inputs(compensation)
        window = self._window_items(invoice_items)
        is_compensation = invoices_utils.credit_compensation_q()
        month_start = core_utils.month_start(datetime.date.today())
        return structures.CostBreakdown(
            cost_before_credit=self._scoped_cost(window.exclude(is_compensation)),
            credit_drawn=-self._scoped_cost(window.filter(is_compensation)),
            credit_pending=decimal.Decimal(pending),
            # The pending draw is all this month's, so the earlier months' part
            # is what their own items left, payments of them included.
            earlier_months=self._scoped_cost(
                window.exclude(
                    invoices_utils.month_q(month_start.year, month_start.month)
                )
            ),
        )

    def _window_items(self, invoice_items):
        """The items within the policy's period that count towards it."""
        invoice_items = self._eligible_items(invoice_items)
        month_start = core_utils.month_start(datetime.date.today())
        period = 0

        if self.period == self.Periods.MONTH_1:
            period = 1
        elif self.period == self.Periods.MONTH_3:
            period = 3
        elif self.period == self.Periods.MONTH_12:
            period = 12

        query = Q()

        # By the month an item counts in, not its invoice's: a payment of an
        # earlier invoice sits on the current one but pays an earlier month.
        for n in range(period):
            previous_month_date = month_start - relativedelta(months=n)
            query |= invoices_utils.month_q(
                previous_month_date.year, previous_month_date.month
            )

        return invoice_items.filter(query)

    @classmethod
    def _pending_compensation(cls, invoice_items, projected) -> decimal.Decimal:
        """The part of `projected` that the cost sum does not already contain.

        Credit compensations are ordinary invoice items with a negative
        unit_price, and `_scoped_cost` sums every item in the queryset, so once
        the monthly compensation has been written the cost total is already net
        of it. MonthlyCompensation, however, always re-simulates the month as if
        the credit in place had drawn nothing — it has no notion of "already
        applied" — so deducting its result wholesale subtracts the same credit a
        second time, and the policy under-enforces by a month's credit draw.

        Only credit that will still be drawn may come off the total: the
        projection minus what the credit in place has already written for the
        current month. What a deleted credit wrote is out of the projection
        already (`creditable_items`), so taking it off again would double it.

        The projection is in credit units, before tax, but a compensation item
        sits on the invoice like any other, so it carries the invoice's tax, as
        the cost it offsets does. The projection is taxed the same way before
        the two are compared; deducting it untaxed left a fully covered project
        on a taxed invoice with its tax as cost all month, and since #784 a
        policy fires on that alone.
        """
        projected = decimal.Decimal(projected or 0)
        if projected <= 0:
            return decimal.Decimal(0)
        month_start = core_utils.month_start(datetime.date.today())
        this_month = invoice_items.filter(
            invoice__year=month_start.year,
            invoice__month=month_start.month,
        )
        # One invoice per customer and month, so one tax rate; a policy whose
        # items span customers deducts nothing.
        tax_percent = (
            this_month.values_list("invoice__tax_percent", flat=True).first() or 0
        )
        projected *= 1 + decimal.Decimal(tax_percent) / 100
        # A payment of an earlier invoice written this month is not this
        # month's credit; counted here, it would hide the month's own draw.
        applied = -cls._scoped_cost(
            this_month.filter(credit__isnull=False, compensated_period__isnull=True)
        )
        return max(decimal.Decimal(0), projected - applied)

    @staticmethod
    def _live_balance(stored, usage_draw, restored) -> decimal.Decimal:
        """A credit balance with this month's usage taken off.

        The stored value only falls when the month's compensations are written,
        at month end. Compared against `limit_cost` as is, it reads a full
        balance all month however far usage has already outrun it, so a credit
        exhausted on the 10th held the policy back until the 1st.

        The month is simulated from the balance it started with: `restored` is
        what a `restore_written` MonthlyCompensation added back for compensation
        already written this month (staff can apply it mid-month), so
        `stored + restored` is that opening balance whether or not anything was
        written. Re-simulating from the lowered stored value instead capped the
        draw there, and the balance could never fall below the written amount.

        `usage_draw` is what that simulation records usage taking off the
        balance. Usage only, deliberately: the minimal-consumption tail is
        forfeited at month end whatever the usage — counting it made an
        allocation with an expected consumption read as spent on day 1. It is
        in balance units, so the last partial draw of an exhausted credit counts
        in full, not net of tax as its compensation item does.
        """
        return (
            decimal.Decimal(stored)
            + decimal.Decimal(restored)
            - decimal.Decimal(usage_draw)
        )

    def _new_compensation(self):
        """The MonthlyCompensation simulation for this policy's customer, or
        None where no single credit applies (an offering policy)."""
        return None

    def _live_credit_balance(self, compensation=None) -> decimal.Decimal | None:
        """The live credit balance, or None when no credit applies. It pays a
        new resource's cost in the creation check and dates the projection."""
        return self._live_credit_balance_with_source(compensation)[0]

    def _live_credit_balance_with_source(
        self, compensation=None
    ) -> tuple[decimal.Decimal | None, str | None]:
        """The live balance and which credit it is (`CreditSources`), or
        (None, None) when no credit applies. Overridden per scope."""
        return None, None

    @staticmethod
    def _added_cost_draw(
        added_cost, balance, offering, compensation
    ) -> decimal.Decimal:
        """What the credit would take off `added_cost` once it is invoiced: as
        much as the live balance allows, and nothing on an offering the credit
        does not cover (`creditable_items` decides coverage the same way).

        The credit is the one `compensation` already simulates, so it is not
        fetched again."""
        if added_cost <= 0 or balance is None or balance <= 0:
            return decimal.Decimal(0)
        credit = getattr(compensation, "credit", None)
        if offering is not None and credit is not None:
            offerings = credit.offerings.all()
            if offerings.exists() and not offerings.filter(id=offering.id).exists():
                return decimal.Decimal(0)
        return min(added_cost, balance)

    def _credit_gates(
        self, compensation, added_cost=decimal.Decimal(0), offering=None
    ) -> structures.PolicyDecision:
        """The credit-aware evaluation, with `added_cost` more invoiced on
        `offering`.

        The policy fires when its cost after credit is over `limit_cost`; how
        much credit is left is not compared with the limit. It used to be: a
        second gate held the policy back while the credit balance stayed above
        `limit_cost`, which turned the limit into "minimum credit left" once a
        period-Total policy had overspent, so a larger limit fired before a
        smaller one (#784).

        With nothing added this is the policy's own evaluation. The
        resource-creation check asks the same question with the new resource's
        cost added, so the two cannot drift apart.
        """
        gates = structures.PolicyGates
        invoice_items, deduction = self._cost_inputs(compensation)

        # Cost over the window, net of credit. Any draw on the added cost only
        # lowers it, so a cost under the limit before the draw is under it after.
        cost = self._evaluated_cost(invoice_items, deduction) + added_cost
        if cost <= self.limit_cost:
            return self._decision(False, gates.COST_BELOW_LIMIT, cost, deduction)

        balance = self._live_credit_balance(compensation)
        if balance is None:
            return self._decision(True, gates.NO_CREDIT, cost, deduction)
        # A new resource's cost is paid by whatever live credit is left, so
        # only the rest of it counts towards the limit.
        draw = self._added_cost_draw(added_cost, balance, offering, compensation)
        cost -= draw
        deduction += draw
        if cost <= self.limit_cost:
            # Only an added cost gets here: the credit absorbs it.
            return self._decision(False, gates.COST_BELOW_LIMIT, cost, deduction)
        return self._decision(True, gates.COST_OVER_LIMIT, cost, deduction)

    @staticmethod
    def _eligible_items(invoice_items):
        """Items that count towards this policy, whatever is being measured.

        Blocked and archived customers are out of scope, and a canceled invoice
        is not a bill. Every figure the projection compares — the level, the
        rate, and the uncompensated part of it — must be measured over the same
        set, or a rate gets projected against a total that cannot move: a
        blocked customer's `current_cost` collapses to zero while its gross
        cost does not.
        """
        customers = structure_models.Customer.objects.filter(
            blocked=False,
            archived=False,
        )
        return invoice_items.filter(
            invoice__customer__in=customers,
        ).exclude(invoice__state=invoices_models.Invoice.States.CANCELED)

    def _this_month(self, invoice_items):
        month_start = core_utils.month_start(datetime.date.today())
        return self._eligible_items(invoice_items).filter(
            invoices_utils.month_q(month_start.year, month_start.month)
        )

    def _projection_credit(self):
        """The credit that compensates this policy's scope, or None.

        Overridden per scope: an offering policy spans many customers, so no
        single credit applies to it.
        """
        return None

    def _gross_cost_this_month(self, invoice_items) -> decimal.Decimal:
        """This month's cost before any credit is applied.

        Compensations are ordinary invoice items with a negative unit_price, so
        they are excluded rather than added back (`credit_compensation_q`).
        """
        return self._scoped_cost(
            self._this_month(invoice_items).exclude(
                invoices_utils.credit_compensation_q()
            )
        )

    def _uncompensated_cost_this_month(
        self, invoice_items, deduction
    ) -> decimal.Decimal:
        """This month's cost the credit does not take off the policy.

        Measured the way the policy measures everything else — `_scoped_cost`
        over its own items, less the same pending draw `current_cost` is net of
        — so it shares a basis with the level it is compared against.

        Deriving it from the credit's own `creditable_cost_this_month` looked
        simpler and was wrong three ways: that figure is pre-tax while
        `_scoped_cost` carries tax, so on a VAT deployment a fully covered
        project appeared to be accruing the tax and got a near-term date; it is
        project-wide, so a resource-scoped policy compared a resource-sized cost
        against it; and it exists only on ProjectCredit, so every
        customer-scoped policy silently fell back to "the credit covers
        everything".
        """
        net = self._scoped_cost(self._this_month(invoice_items)) - deduction
        return max(decimal.Decimal(0), net)

    def get_eta_days(self, compensation=None) -> int | None:
        """Days until this policy crosses `limit_cost`; None when unprojectable.

        The reasoning, and why a client cannot do this itself, is in eta.py.
        """
        credit = self._projection_credit()
        if credit is not None and compensation is None:
            # One simulation for both the cost and the balance below.
            compensation = self._new_compensation()
        invoice_items, deduction = self._cost_inputs(compensation)
        today = datetime.date.today()
        # Computed once: the credit's runway is measured against the same rate
        # the projection uses after it runs out.
        gross = self._gross_cost_this_month(invoice_items)
        gross_per_day = gross / decimal.Decimal(today.day)
        # Projected from the live balance; the stored one only falls at month
        # end, so it would date the end of the credit too late.
        balance = (
            self._live_credit_balance(compensation) if credit is not None else None
        )
        return policy_eta.project_eta_days(
            limit_cost=self.limit_cost,
            current_cost=self._evaluated_cost(invoice_items, deduction),
            gross_this_month=gross,
            uncompensated_this_month=self._uncompensated_cost_this_month(
                invoice_items, deduction
            ),
            credit_days=policy_eta.credit_days_remaining(
                credit, gross_per_day, balance=balance
            ),
            period=self.period,
            today=today,
        )

    @staticmethod
    def _scoped_cost(invoice_items) -> decimal.Decimal:
        """Sum ``InvoiceItem.total`` over the queryset in the database instead
        of loading every row and summing in Python.

        This must reproduce the Python semantics exactly:
        ``InvoiceItem.price = quantize_price(unit_price * quantity)`` rounds each
        item UP to 2 decimals (``ROUND_UP``, away from zero), and
        ``total = price + price * invoice.tax_percent / 100``.

        The per-item rounding is done in SQL as
        ``sign(v) * ceil(abs(v) * 100) / 100`` — exact on Postgres ``numeric``
        and equal to ``quantize_price``. Tax is per-invoice, so items are grouped
        by tax rate and the (constant-per-group) tax factor is applied in Python
        with ``Decimal`` — ``Σ price·(1+t) == Σ(price + price·t)`` — keeping the
        query at O(distinct tax rates) rows and avoiding the per-item invoice
        fetch (the previous N+1).
        """
        hundred = Value(decimal.Decimal(100))
        raw = F("unit_price") * F("quantity")
        quantized_price = ExpressionWrapper(
            Sign(raw) * Ceil(Abs(raw) * hundred) / hundred,
            output_field=DecimalField(max_digits=30, decimal_places=2),
        )
        rows = invoice_items.values("invoice__tax_percent").annotate(
            subtotal=Sum(quantized_price)
        )
        total = decimal.Decimal(0)
        for row in rows:
            subtotal = row["subtotal"] or decimal.Decimal(0)
            tax_percent = row["invoice__tax_percent"] or decimal.Decimal(0)
            total += subtotal * (1 + tax_percent / decimal.Decimal(100))
        return total

    class Meta:
        abstract = True


class ProjectPolicy(Policy):
    class Permissions:
        customer_path = "scope__customer"
        project_path = "scope"

    available_actions: set[str] = {
        "notify_project_team",
        "notify_organization_owners",
        "notify_external_user",
        "block_creation_of_new_resources",
        "block_modification_of_existing_resources",
        "terminate_resources",
        "request_downscaling",
        "restrict_members",
        "request_pausing",
    }

    scope = models.ForeignKey(structure_models.Project, on_delete=models.CASCADE)
    actions = models.CharField(max_length=255)

    @staticmethod
    def get_scope_from_observable_object(observable_object):
        return structure_permissions._get_project(observable_object)

    def get_scope_homeport_url(self):
        return core_utils.format_homeport_link(
            "projects/{uuid}/", uuid=self.scope.uuid.hex
        )

    class Meta:
        abstract = True


class ProjectEstimatedCostPolicy(EstimatedCostPolicyMixin, ProjectPolicy):
    # Optional narrowing of the policy to a single marketplace resource. When
    # set, cost is measured only from that resource's invoice items and actions
    # target only that resource. CASCADE (not SET_NULL) is deliberate: a
    # resource-scoped policy is meaningless without its subject, and reverting
    # to project-wide scope on resource deletion would silently widen the
    # policy to every resource — a dangerous change. The pre_delete reset
    # handler cleans up any applied actions before the policy is removed.
    resource = models.ForeignKey(
        resources_models.Resource,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    # When False, credit is ignored entirely: neither monthly compensation is
    # subtracted nor the credit-balance override applied — raw invoice cost is
    # compared against limit_cost. Defaults to True to preserve behavior of
    # existing policies.
    use_credit = models.BooleanField(default=True)

    uncredited_gate = structures.PolicyGates.CREDIT_IGNORED

    @property
    def uses_credit_compensation(self) -> bool:
        return self.use_credit

    def _cost_inputs(self, compensation=None):
        """The item queryset and credit deduction this policy is judged on.

        `compensation` lets a caller serializing several policies for one
        customer reuse a single MonthlyCompensation simulation.
        """
        project = self.scope
        invoice_items = invoices_models.InvoiceItem.objects.filter(project=project)
        if self.resource_id:
            invoice_items = invoice_items.filter(resource_id=self.resource_id)

        if self.use_credit:
            compensation = compensation or self._new_compensation()
            if self.resource_id:
                projected = compensation.get_resource_compensation(self.resource)
            else:
                projected = compensation.get_project_compensation(project)
            deduction = self._pending_compensation(invoice_items, projected)
        else:
            # Written compensation is credit too: counted, it lowered the cost
            # at every month-end run by whatever credit paid (#906).
            invoice_items = invoice_items.exclude(
                invoices_utils.credit_compensation_q()
            )
            deduction = 0
        return invoice_items, deduction

    def _projection_credit(self):
        """Mirrors the fallback `is_triggered` makes: the project allocation
        when there is one, otherwise the organization balance funding it.

        Reading only ProjectCredit reported "no credit" for every project funded
        straight from the customer balance, and the projection then assumed
        nothing was compensating a cost that is in fact fully compensated."""
        if not self.use_credit:
            return None
        return (
            invoices_models.ProjectCredit.objects.filter(project=self.scope).first()
            or invoices_models.CustomerCredit.objects.filter(
                customer=self.scope.customer
            ).first()
        )

    def get_current_cost(self, compensation=None) -> decimal.Decimal:
        return self._evaluated_cost(*self._cost_inputs(compensation))

    def _new_compensation(self):
        return invoices_compensation.MonthlyCompensation(
            self.scope.customer, restore_written=True
        )

    def _live_credit_balance_with_source(
        self, compensation=None
    ) -> tuple[decimal.Decimal | None, str | None]:
        """If a ProjectCredit exists, it defines the budget for this project,
        drawable only while the organization credit funding it lasts
        (ProjectCredit.spendable_value). Otherwise the CustomerCredit.

        The source is whichever of the two is the lower, binding balance; the
        organization credit binds on a tie, and when it does not exist at all."""
        sources = structures.CreditSources
        project = self.scope
        compensation = compensation or self._new_compensation()
        customer_credit = invoices_models.CustomerCredit.objects.filter(
            customer=project.customer
        ).first()
        customer_balance = (
            self._live_balance(
                customer_credit.value,
                compensation.customer_usage_draw,
                compensation.customer_restored_draw,
            )
            if customer_credit
            else None
        )

        project_credit = invoices_models.ProjectCredit.objects.filter(
            project=project
        ).first()
        if not project_credit:
            if customer_balance is None:
                return None, None
            return customer_balance, sources.CUSTOMER
        project_balance = self._live_balance(
            project_credit.value,
            compensation.get_project_usage_draw(project),
            compensation.get_project_restored_draw(project),
        )
        if customer_balance is None:
            return decimal.Decimal(0), sources.CUSTOMER
        if project_balance < customer_balance:
            return project_balance, sources.PROJECT
        return customer_balance, sources.CUSTOMER

    class Meta:
        verbose_name_plural = "Project estimated cost policies"


class CustomerPolicy(Policy):
    class Permissions:
        customer_path = "scope"

    available_actions: set[str] = {
        "notify_organization_owners",
        "notify_external_user",
        "block_creation_of_new_resources",
        "block_modification_of_existing_resources",
        "terminate_resources",
        "request_downscaling",
        "restrict_members",
        "request_pausing",
    }

    scope = models.ForeignKey(structure_models.Customer, on_delete=models.CASCADE)
    actions = models.CharField(max_length=255)

    @staticmethod
    def get_scope_from_observable_object(observable_object):
        return structure_permissions._get_customer(observable_object)

    def get_scope_homeport_url(self):
        return core_utils.format_homeport_link(
            "/organizations/{uuid}/dashboard/", uuid=self.scope.uuid.hex
        )

    class Meta:
        abstract = True


class CustomerEstimatedCostPolicy(EstimatedCostPolicyMixin, CustomerPolicy):
    uses_credit_compensation = True

    def _cost_inputs(self, compensation=None):
        customer = self.scope
        invoice_items = invoices_models.InvoiceItem.objects.filter(
            invoice__customer=customer
        )
        compensation = compensation or self._new_compensation()
        # Usage compensation only, as the project policy deducts. The
        # minimal-consumption tail in `total_compensation` comes off the
        # balance at month end but offsets no invoice item, so deducting it
        # took a quiet month's cost below zero.
        usage_compensation = compensation.total_compensation - compensation.tail
        deduction = self._pending_compensation(invoice_items, usage_compensation)
        return invoice_items, deduction

    def _projection_credit(self):
        return invoices_models.CustomerCredit.objects.filter(
            customer=self.scope
        ).first()

    def get_current_cost(self, compensation=None) -> decimal.Decimal:
        return self._evaluated_cost(*self._cost_inputs(compensation))

    def _new_compensation(self):
        return invoices_compensation.MonthlyCompensation(
            self.scope, restore_written=True
        )

    def _live_credit_balance_with_source(
        self, compensation=None
    ) -> tuple[decimal.Decimal | None, str | None]:
        customer = self.scope
        customer_credit = invoices_models.CustomerCredit.objects.filter(
            customer=customer
        ).first()
        if not customer_credit:
            return None, None
        compensation = compensation or self._new_compensation()
        balance = self._live_balance(
            customer_credit.value,
            compensation.customer_usage_draw,
            compensation.customer_restored_draw,
        )
        return balance, structures.CreditSources.CUSTOMER

    class Meta:
        verbose_name_plural = "Customer estimated cost policies"


class OfferingPolicy(Policy):
    class Permissions:
        customer_path = "scope__customer"

    available_actions: set[str] = {
        "notify_organization_owners",
        "notify_external_user",
        "block_creation_of_new_resources",
    }
    observable_classes = []

    scope = models.ForeignKey(catalog_models.Offering, on_delete=models.CASCADE)
    organization_groups = models.ManyToManyField(
        structure_models.OrganizationGroup, blank=True
    )
    apply_to_all = models.BooleanField(
        default=False,
        help_text="If True, policy applies to all customers. "
        "Mutually exclusive with organization_groups.",
    )
    actions = models.CharField(max_length=255)

    @staticmethod
    def get_scope_from_observable_object(resource):
        return resource.offering

    def get_scope_homeport_url(self):
        customer = self.scope.customer
        if customer is None:
            # A project-scoped private offering has no provider pages.
            return core_utils.format_homeport_link(
                "/marketplace-public-offering/{uuid}/", uuid=self.scope.uuid.hex
            )
        return core_utils.format_homeport_link(
            "/providers/{customer_uuid}/marketplace-provider-offering-details/{uuid}/",
            customer_uuid=customer.uuid.hex,
            uuid=self.scope.uuid.hex,
        )

    def clean(self):
        super().clean()
        # Validate mutual exclusivity for saved instances
        if self.pk:
            if self.apply_to_all and self.organization_groups.exists():
                raise ValidationError(
                    "Cannot set apply_to_all=True when organization_groups are specified. "
                    "Choose one approach: either apply_to_all or specific organization_groups."
                )
            if not self.apply_to_all and not self.organization_groups.exists():
                raise ValidationError(
                    "Must either set apply_to_all=True or specify organization_groups."
                )

    class Meta:
        abstract = True


class OfferingEstimatedCostPolicy(EstimatedCostPolicyMixin, OfferingPolicy):
    supports_added_cost = False

    def _cost_inputs(self, compensation=None):
        """An offering policy spans many customers, so no single customer's
        credit applies: the deduction is always zero, the compensation items
        each customer's credit writes against the offering's resources are left
        out (#906), and `compensation` is accepted only to match the other
        estimated-cost policies."""
        # Use optimized query based on apply_to_all setting
        if self.apply_to_all:
            # Direct filter on invoice items without customer IN clause
            items = invoices_models.InvoiceItem.objects.filter(
                resource__offering=self.scope,
                invoice__customer__blocked=False,
                invoice__customer__archived=False,
            )
        else:
            customers = structure_models.Customer.objects.filter(
                organization_groups__in=self.organization_groups.all(),
                blocked=False,
                archived=False,
            )
            items = invoices_models.InvoiceItem.objects.filter(
                resource__offering=self.scope,
                invoice__customer__in=customers,
            )
        return items.exclude(invoices_utils.credit_compensation_q()), 0

    def get_current_cost(self, compensation=None) -> decimal.Decimal:
        return self._evaluated_cost(*self._cost_inputs(compensation))

    class Meta:
        verbose_name_plural = "Offering estimated cost policies"


class OfferingUsagePolicy(invoices_models.PeriodMixin, OfferingPolicy):
    component_limits_set: models.Manager["OfferingComponentLimit"]

    trigger_class = usage_models.ComponentUsage

    component_limit = models.ManyToManyField(
        catalog_models.OfferingComponent, through="OfferingComponentLimit"
    )

    def is_triggered(self):
        # Use optimized query based on apply_to_all setting
        if self.apply_to_all:
            # Direct filter without customer IN clause
            usages = usage_models.ComponentUsage.objects.filter(
                resource__offering=self.scope,
                resource__project__customer__blocked=False,
                resource__project__customer__archived=False,
            )
        else:
            customers = structure_models.Customer.objects.filter(
                organization_groups__in=self.organization_groups.all(),
                blocked=False,
                archived=False,
            )
            usages = usage_models.ComponentUsage.objects.filter(
                resource__offering=self.scope, resource__project__customer__in=customers
            )

        usages = usages.filter(
            billing_period__lte=core_utils.month_end(datetime.date.today())
        )

        start = self.get_start_date()

        if start:
            usages = usages.filter(billing_period__gte=start)

        for component_limit in self.component_limits_set.all():
            total = (
                usages.filter(component=component_limit.component).aggregate(
                    usage=Sum("usage")
                )["usage"]
                or 0
            )
            if total > component_limit.limit:
                return True
            else:
                return False


class OfferingComponentLimit(TimeStampedModel):
    policy = models.ForeignKey(
        OfferingUsagePolicy,
        on_delete=models.CASCADE,
        null=False,
        related_name="component_limits_set",
    )
    component = models.ForeignKey(
        catalog_models.OfferingComponent, on_delete=models.CASCADE, null=False
    )
    limit = models.IntegerField()

    class Meta:
        unique_together = (("policy", "component"),)

    def save(self, *args, **kwargs):
        if self.component not in self.policy.scope.components.all():
            raise exceptions.ValidationError(
                _("The selected component does not match the offering.")
            )

        return super().save(*args, **kwargs)


class CustomerComponentUsagePolicy(CustomerPolicy):
    component_limits_set: models.Manager["CustomerUsagePolicyComponent"]

    trigger_class = usage_models.ComponentUsage
    component_limit = models.ManyToManyField(
        catalog_models.OfferingComponent,
        through="CustomerUsagePolicyComponent",
    )

    def is_triggered(self):
        customer = self.scope
        usages = usage_models.ComponentUsage.objects.filter(
            resource__project__customer=customer
        )

        for component_limit in self.component_limits_set.all():
            component_usages = usages.filter(
                component=component_limit.component,
                billing_period__lte=core_utils.month_end(datetime.date.today()),
            )
            start = component_limit.get_start_date()

            if start:
                component_usages = component_usages.filter(billing_period__gte=start)

            total = component_usages.aggregate(usage=Sum("usage"))["usage"] or 0

            if total > component_limit.limit:
                return True

        return False

    class Meta:
        verbose_name_plural = "Customer component usage policies"


class CustomerUsagePolicyComponent(invoices_models.PeriodMixin, TimeStampedModel):
    policy = models.ForeignKey(
        CustomerComponentUsagePolicy,
        on_delete=models.CASCADE,
        null=False,
        related_name="component_limits_set",
    )
    component = models.ForeignKey(
        catalog_models.OfferingComponent, on_delete=models.CASCADE, null=False
    )
    limit = models.IntegerField()

    class Meta:
        unique_together = (("policy", "component", "period"),)


class SlurmPeriodicUsagePolicy(OfferingUsagePolicy):
    """SLURM-specific periodic usage policy with decay and carryover logic."""

    # SLURM-specific actions for individual resource management
    available_actions = (
        OfferingPolicy.available_actions
        | {
            "request_slurm_resource_downscaling",  # SLURM-specific individual resource downscaling
            "request_slurm_resource_pausing",  # SLURM-specific individual resource pausing
        }
    )

    # The periodic sync tracks usage, carryover, fairshare and QoS actions but
    # writes no TRES limit. A limit the site agent writes when a resource is
    # created or its limits change stays on the account, without grace or
    # carryover.
    LIMIT_TYPE_NONE = "none"

    # Core SLURM configuration options
    limit_type = models.CharField(
        max_length=20,
        choices=[
            ("GrpTRESMins", "Group TRES Minutes"),
            ("MaxTRESMins", "Max TRES Minutes"),
            ("GrpTRES", "Group TRES (concurrent)"),
            (LIMIT_TYPE_NONE, "None (policy sets no limit)"),
        ],
        default="GrpTRESMins",
        help_text=_(
            "SLURM limit type the periodic sync writes. With 'none' it writes no "
            "TRES limit; fairshare, raw usage reset and QoS actions still apply, "
            "and SLURM still enforces the limit the site agent sets when a "
            "resource is created or its limits change, without grace or carryover."
        ),
    )

    tres_billing_enabled = models.BooleanField(
        default=True, help_text=_("Use TRES billing units instead of raw TRES values")
    )

    tres_billing_weights = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            'TRES billing weights (e.g., {"CPU": 0.015625, "Mem": 0.001953125, "GRES/gpu": 0.25})'
        ),
    )

    carryover_factor = models.PositiveIntegerField(
        default=50,
        help_text=_(
            "Maximum percentage of base allocation that can carry over from unused previous period (0-100)"
        ),
    )

    # Policy-specific settings
    grace_ratio = models.FloatField(
        default=0.2,
        help_text=_("Grace period ratio (0.2 = 20% overconsumption allowed)"),
    )

    carryover_enabled = models.BooleanField(
        default=True, help_text=_("Enable unused allocation carryover to next period")
    )

    raw_usage_reset = models.BooleanField(
        default=True,
        help_text=_(
            "Reset raw usage at period transitions (PriorityUsageResetPeriod=None)"
        ),
    )

    # QoS strategy configuration
    qos_strategy = models.CharField(
        max_length=20,
        choices=[
            ("threshold", "Threshold-based (single threshold)"),
            ("progressive", "Progressive (multiple thresholds)"),
        ],
        default="threshold",
        help_text=_("QoS management strategy"),
    )

    class Meta:
        verbose_name = _("SLURM Periodic Usage Policy")
        verbose_name_plural = _("SLURM Periodic Usage Policies")

    def clean(self):
        """Validate that only one SlurmPeriodicUsagePolicy exists per offering."""
        super().clean()
        if self.scope:
            existing = SlurmPeriodicUsagePolicy.objects.filter(scope=self.scope)
            if self.pk:
                existing = existing.exclude(pk=self.pk)
            if existing.exists():
                from django.core.exceptions import ValidationError

                raise ValidationError(
                    _("A SLURM Periodic Usage Policy already exists for this offering.")
                )

    def applies_to_nobody(self) -> bool:
        """A policy neither applied to all organisations nor naming a group.

        The API refuses to save one, but deleting the last of its organisation
        groups still leaves a policy like that behind.
        """
        return not self.apply_to_all and not self.organization_groups.exists()

    def covered_resources(self):
        """The offering's resources this policy applies to.

        Usage-triggered evaluation and the periodic settings sync both select
        resources through this, so the sync sends limits only to resources
        evaluation evaluates. With ``apply_to_all`` every resource of the
        offering is covered; otherwise those of organisations in one of the
        policy's groups, which is none when the policy names no group.
        """
        resources = resources_models.Resource.objects.filter(offering=self.scope)
        if self.apply_to_all:
            return resources
        # A subquery rather than a join, so an organisation in several of the
        # policy's groups does not list its resources more than once.
        return resources.filter(
            project__customer__in=structure_models.Customer.objects.filter(
                organization_groups__in=self.organization_groups.all()
            )
        )

    def covers(self, resource) -> bool:
        """Whether this policy applies to ``resource``; see ``covered_resources``."""
        return self.covered_resources().filter(pk=resource.pk).exists()

    def acted_on_usage_percentage(
        self, resource, current_period=None, covered_ids=None
    ) -> float:
        """The usage percentage this policy pauses, downscales or notifies on.

        The resource's usage when the policy covers it, and 0 when it does
        not: the policy then never restricts the resource. Paths that lift
        flags under the threshold lift one on an uncovered resource only where
        ``may_lift_uncovered`` allows it -- a flag the policy set before the
        resource's organisation left its groups, say. ``covered_ids``, a set
        of covered resource ids, spares a caller checking many resources a
        query each.
        """
        if covered_ids is None:
            covered = self.covers(resource)
        else:
            covered = resource.pk in covered_ids
        if not covered:
            return 0.0
        return self.get_resource_usage_percentage(resource, current_period)

    def covered_resource_ids(self) -> set:
        return set(self.covered_resources().values_list("pk", flat=True))

    # The resource flag each SLURM action sets -> the action that sets it.
    FLAG_ACTIONS = {
        "paused": "request_slurm_resource_pausing",
        "downscaled": "request_slurm_resource_downscaling",
    }
    # The resource flag -> the action recorded when a SLURM policy lifts it.
    # Not an action of the policy: the ``request_*`` action lifts its own flag.
    # Recorded under the name cost policies use, because readers of
    # ``_policy_attribution`` take a ``request_*`` entry for a flag still held.
    LIFT_ACTIONS = {
        "paused": "reset_pausing",
        "downscaled": "reset_downscaling",
    }

    def may_lift_uncovered(self, resource, field_name) -> bool:
        """Whether this policy may lift ``field_name`` on a resource it does not cover.

        Only a flag it could have set: the policy has the action that sets it,
        and the flag's recorded attribution, where there is one, names this
        policy. A pause or downscale that staff or another policy set on a
        resource outside this policy's coverage is not this policy's to lift.
        Every SLURM path now records attribution, but flags set before it did
        carry none: a flag without one is still taken to be the policy's when
        it has the action, so those stay liftable until they clear.
        """
        # Imported here: the services import models.
        from waldur_mastermind.marketplace.resources import (
            services as resources_services,
        )

        if self.FLAG_ACTIONS[field_name] not in (self.actions or ""):
            return False
        attribution = resources_services.get_flag_attribution(resource, field_name)
        return not attribution or attribution.get("policy_uuid") == self.uuid.hex

    def liftable_uncovered_flags(self, resource) -> list:
        """The flags set on ``resource`` this policy may lift, were it uncovered."""
        return [
            field_name
            for field_name in self.FLAG_ACTIONS
            if getattr(resource, field_name)
            and self.may_lift_uncovered(resource, field_name)
        ]

    def save(self, *args, **kwargs):
        """Save with validation."""
        self.clean()
        super().save(*args, **kwargs)

    def _get_offering(self):
        """Return the linked offering, or None if missing/deleted."""
        try:
            return self.scope if self.scope else None
        except self.__class__.scope.RelatedObjectDoesNotExist:
            return None

    def _get_component_limit_period(self):
        """Return the single limit_period string from this offering's limit-based components.

        Returns None if:
        - offering is missing
        - no limit-based components have a limit_period set
        - multiple limit-based components have different limit_periods (ambiguous)
        """
        # Every resource of a sync run asks this several times, and the answer
        # depends only on the offering: look the components up once per
        # instance. Policies are loaded fresh by each task run and request.
        if hasattr(self, "_component_limit_period"):
            return self._component_limit_period
        self._component_limit_period = self._query_component_limit_period()
        return self._component_limit_period

    def _query_component_limit_period(self):
        offering = self._get_offering()
        if not offering:
            return None
        periods = set(
            offering.components.filter(billing_type=BillingTypes.LIMIT)
            .exclude(limit_period__isnull=True)
            .exclude(limit_period="")
            .values_list("limit_period", flat=True)
            .distinct()
        )
        if len(periods) == 1:
            return periods.pop()
        return None

    def calculate_slurm_settings(self, resource, config_override=None):
        """Calculate SLURM settings with configurable behavior and decay logic.

        Produces per-component TRES limits (e.g. {"cpu": X, "mem": Y, "billing": B}).
        """
        final_config = self._resolve_configuration(config_override)

        current_period = self._get_current_period()
        base_allocation = self._get_base_allocation(resource)

        logger.info(
            f"Calculating SLURM settings for resource {resource.uuid} in period {current_period}"
        )
        logger.debug(f"Base allocation: {base_allocation}, Config: {final_config}")

        # Calculate total allocation with carryover if enabled
        if final_config.get("carryover_enabled", True) and base_allocation:
            total_allocation, carryover_details = (
                self._calculate_allocation_with_carryover(
                    resource, base_allocation, current_period, final_config
                )
            )
        else:
            total_allocation = dict(base_allocation)
            carryover_details = {"carryover_applied": False}

        # Convert per-component allocation to TRES minutes
        tres_minutes = self._calculate_tres_minutes(total_allocation, final_config)

        # When grace is configured, the SLURM hard limit (GrpTRESMins) is set
        # at the grace level rather than the base level so SLURM itself
        # enforces the 100%–130% overrun band that the policy engine governs
        # via resource.paused / resource.downscaled transitions.
        grace_ratio = final_config.get("grace_ratio", 0)
        if grace_ratio > 0:
            grace_multiplier = 1 + grace_ratio
            tres_minutes = {
                k: int(v * grace_multiplier) for k, v in tres_minutes.items()
            }

        # Determine limit key from limit_type config. With "none" the
        # settings carry no limit key, so the site agent writes no TRES limit.
        limit_type = final_config.get("limit_type", "GrpTRESMins")
        if limit_type == self.LIMIT_TYPE_NONE:
            limits = {}
        else:
            if "GrpTRESMins" in limit_type:
                limit_key = "grp_tres_mins"
            elif "MaxTRESMins" in limit_type:
                limit_key = "max_tres_mins"
            else:
                limit_key = "grp_tres"
            limits = {limit_key: tres_minutes}

        # reset_raw_usage wipes SLURM's RawUsage counter on the account.
        # That belongs at the period boundary only — emitting it on every
        # 10-min sync turns GrpTRESMins into a non-budget (usage never
        # accumulates between resets). The sync task records the synced
        # period on each successful send via _record_synced_period; we
        # gate on that here.
        #
        # Single-shot offerings (TOTAL limit_period → period "total") have no
        # period boundary: the budget spans the whole active life of the
        # resource. Resetting RawUsage there is never correct — it would
        # discard the accumulated usage the limit is meant to cap. The
        # period-boundary gate below would still emit one reset on the very
        # first sync (last_synced_period is None) and again on any cache
        # eviction, so we short-circuit single-shot resources to never reset.
        raw_usage_reset_configured = final_config.get("raw_usage_reset", True)
        last_synced_period = self._get_last_synced_period(resource)
        is_single_shot = current_period == "total"
        reset_raw_usage = bool(
            raw_usage_reset_configured
            and not is_single_shot
            and last_synced_period != current_period
        )

        # Fairshare is deliberately not managed: it only compares sibling
        # accounts, and the allocation account set here has hardly any.
        settings = {
            "limit_type": limit_type,
            "reset_raw_usage": reset_raw_usage,
            "carryover_details": carryover_details,
            **limits,
        }

        logger.info(f"Calculated SLURM settings: allocation={total_allocation}")

        return settings

    def _last_synced_period_cache_key(self, resource):
        return f"slurm_periodic_settings_period:{self.uuid}:{resource.uuid}"

    def _get_last_synced_period(self, resource):
        return cache.get(self._last_synced_period_cache_key(resource))

    def _record_synced_period(self, resource, period):
        # 90-day TTL keeps the marker alive across longer-than-monthly
        # periods. A stale cache (cleared, evicted) just means an extra
        # reset on the next sync — same as a fresh install.
        cache.set(
            self._last_synced_period_cache_key(resource),
            period,
            timeout=86400 * 90,
        )

    def _resolve_configuration(self, config_override=None):
        """Resolve configuration from multiple sources with proper precedence."""
        # Start with policy defaults
        config = {
            "limit_type": self.limit_type,
            "tres_billing_enabled": self.tres_billing_enabled,
            "tres_billing_weights": self.tres_billing_weights
            or self._get_default_tres_weights(),
            "carryover_factor": self.carryover_factor,
            "grace_ratio": self.grace_ratio,
            "carryover_enabled": self.carryover_enabled,
            "raw_usage_reset": self.raw_usage_reset,
            "qos_strategy": self.qos_strategy,
        }

        # Apply runtime overrides if provided
        if config_override:
            config.update(config_override)

        return config

    def _get_default_tres_weights(self):
        """Get default TRES billing weights."""
        return {
            "CPU": 0.015625,  # 64 CPUs = 1 billing unit
            "Mem": 0.001953125,  # 512 GB = 1 billing unit (per GB)
            "GRES/gpu": 0.25,  # 4 GPUs = 1 billing unit
        }

    def _get_current_period(self):
        """Get current period, preferring the offering component's limit_period.

        Falls back to the DB period field if no limit-based component exists
        or if the component's limit_period is empty/null.

        Returns:
            str: Period string in format appropriate for the period type:
                - MONTH_1: "YYYY-MM" (e.g. "2026-03")
                - MONTH_3: "YYYY-Q#" (e.g. "2026-Q1")
                - MONTH_12: "YYYY" (e.g. "2026")
                - TOTAL: "total"
        """
        limit_period = self._get_component_limit_period()
        effective_period = (
            LIMIT_PERIOD_TO_POLICY_PERIOD.get(limit_period) if limit_period else None
        ) or self.period
        now = core_utils.datetime.date.today()
        Periods = invoices_models.PeriodMixin.Periods

        if effective_period == Periods.MONTH_1:
            return f"{now.year}-{now.month:02d}"
        elif effective_period == Periods.MONTH_12:
            return f"{now.year}"
        elif effective_period == Periods.TOTAL:
            return "total"
        else:
            # MONTH_3 (quarterly) - existing behavior
            quarter = (now.month - 1) // 3 + 1
            return f"{now.year}-Q{quarter}"

    def _get_base_allocation(self, resource):
        """Get base allocation for resource from resource.limits.

        Returns:
            dict[str, float]: Per-component allocation, e.g. {"cpu": 64000, "mem": 512000}
        """
        if hasattr(resource, "limits") and resource.limits:
            return {k: float(v) for k, v in resource.limits.items() if v}

        logger.warning(
            f"No limits found for resource {resource.uuid}, returning empty allocation"
        )
        return {}

    def _calculate_allocation_with_carryover(
        self, resource, base_allocation, current_period, config
    ):
        """Calculate per-component allocation with carryover logic.

        Args:
            resource: Resource object
            base_allocation: dict[str, float] - per-component base allocation
            current_period: Period string e.g. '2024-Q2'
            config: Policy configuration dict

        Returns:
            tuple[dict[str, float], dict]: (total_allocation, carryover_details)
        """
        if not config.get("carryover_enabled", True):
            return dict(base_allocation), {
                "carryover_applied": False,
                "reason": "carryover_disabled",
            }

        previous_period = self._get_previous_period(current_period)
        if not previous_period:
            return dict(base_allocation), {
                "carryover_applied": False,
                "reason": "no_previous_period",
            }

        previous_usage = self._get_previous_period_usage(resource, previous_period)

        carryover_pct = config.get("carryover_factor", 50)
        carryover_ratio = carryover_pct / 100.0

        total_allocation = {}
        per_component = {}

        for comp, base in base_allocation.items():
            prev_use = previous_usage.get(comp, 0.0)
            unused = max(0, base - prev_use)
            cap = carryover_ratio * base
            carry = min(unused, cap)
            total_allocation[comp] = base + carry
            per_component[comp] = {
                "base": base,
                "previous_usage": prev_use,
                "unused": unused,
                "carryover_cap": cap,
                "carryover": carry,
                "total": base + carry,
            }

        carryover_details = {
            "carryover_applied": True,
            "previous_period": previous_period,
            "carryover_factor": carryover_pct,
            "per_component": per_component,
        }

        logger.debug(
            f"Per-component carryover for resource {resource.uuid}: {per_component}"
        )

        return total_allocation, carryover_details

    def _get_previous_period(self, current_period):
        """Get the previous period for a given period string.

        Detects period format from the string:
        - "YYYY-MM" (monthly): go back one month
        - "YYYY-Q#" (quarterly): go back one quarter
        - "YYYY" (annual): go back one year
        - "total": no previous period
        """
        try:
            if current_period == "total":
                return None

            if "-Q" in current_period:
                # Quarterly: "2024-Q2" format
                year_str, q_str = current_period.split("-Q")
                year = int(year_str)
                quarter = int(q_str)

                if quarter == 1:
                    return f"{year - 1}-Q4"
                else:
                    return f"{year}-Q{quarter - 1}"

            elif "-" in current_period:
                # Monthly: "2026-03" format
                year_str, month_str = current_period.split("-")
                year = int(year_str)
                month = int(month_str)

                if month == 1:
                    return f"{year - 1}-12"
                else:
                    return f"{year}-{month - 1:02d}"

            else:
                # Annual: "2026" format
                year = int(current_period)
                return f"{year - 1}"

        except (ValueError, AttributeError):
            logger.error(f"Failed to parse period: {current_period}")
            return None

    def _get_period_date_range(self, period):
        """Parse a period string into (start_date, end_date).

        Supports formats:
        - "YYYY-MM" (monthly): e.g. "2026-03" → (2026-03-01, 2026-03-31)
        - "YYYY-Q#" (quarterly): e.g. "2026-Q1" → (2026-01-01, 2026-03-31)
        - "YYYY" (annual): e.g. "2026" → (2026-01-01, 2026-12-31)
        - "total": returns None (no date range)

        Returns:
            tuple[datetime.date, datetime.date] or None on parse error
        """
        try:
            if period == "total":
                return None

            if "-Q" in period:
                # Quarterly: "2024-Q2" format
                year_str, q_str = period.split("-Q")
                year = int(year_str)
                quarter = int(q_str)

                start_month = (quarter - 1) * 3 + 1
                start_date = datetime.date(year, start_month, 1)

                if quarter == 4:
                    end_date = datetime.date(year, 12, 31)
                else:
                    next_quarter_start = datetime.date(year, start_month + 3, 1)
                    end_date = next_quarter_start - datetime.timedelta(days=1)

                return start_date, end_date

            elif "-" in period:
                # Monthly: "2026-03" format
                year_str, month_str = period.split("-")
                year = int(year_str)
                month = int(month_str)

                start_date = datetime.date(year, month, 1)
                # Last day of the month
                if month == 12:
                    end_date = datetime.date(year, 12, 31)
                else:
                    end_date = datetime.date(year, month + 1, 1) - datetime.timedelta(
                        days=1
                    )

                return start_date, end_date

            else:
                # Annual: "2026" format
                year = int(period)
                start_date = datetime.date(year, 1, 1)
                end_date = datetime.date(year, 12, 31)
                return start_date, end_date

        except (ValueError, AttributeError):
            logger.error(f"Failed to parse period: {period}")
            return None

    def _get_period_usage(self, resource, period):
        """Get per-component usage for resource in the given period.

        Returns:
            dict[str, float]: Usage per component type, e.g. {"cpu": 3200.0, "mem": 128000.0}
        """
        date_range = self._get_period_date_range(period)

        qs = usage_models.ComponentUsage.objects.filter(
            resource=resource,
        ).select_related("component")

        if date_range:
            start_date, end_date = date_range
            qs = qs.filter(
                billing_period__gte=start_date,
                billing_period__lte=end_date,
            )
        elif period != "total":
            # Unknown period format with no date range — return empty
            return {}

        result = {}
        for usage in qs:
            comp_type = usage.component.type
            result[comp_type] = result.get(comp_type, 0.0) + float(usage.usage)

        return result

    def _get_previous_period_usage(self, resource, previous_period):
        """Get per-component usage for resource in previous period.

        Returns:
            dict[str, float]: Usage per component type
        """
        return self._get_period_usage(resource, previous_period)

    def _calculate_tres_minutes(self, allocation, config):
        """Convert per-component allocation (hours) to TRES minutes.

        Args:
            allocation: dict[str, float] - per-component allocation in hours
            config: Policy configuration dict

        Returns:
            dict[str, int]: Per-component minutes, plus optional 'billing' key
                            if tres_billing_enabled.
        """
        # Convert each component: hours → minutes
        tres_minutes = {comp: int(hours * 60) for comp, hours in allocation.items()}

        if config.get("tres_billing_enabled", True):
            weights = config.get("tres_billing_weights", {})
            if weights:
                # Compute weighted billing sum
                billing_total = 0.0
                for comp, hours in allocation.items():
                    # Try to match component type to weight keys (case-insensitive)
                    weight = weights.get(comp, 0)
                    if not weight:
                        # Try uppercase match (weights use "CPU", limits use "cpu")
                        for wk, wv in weights.items():
                            if wk.lower() == comp.lower():
                                weight = wv
                                break
                    billing_total += hours * weight
                tres_minutes["billing"] = int(billing_total * 60)

        return tres_minutes

    def is_triggered(self):
        """Check if policy should be triggered based on usage thresholds.

        Returns True if any resource exceeds the configured thresholds.
        This triggers the actions defined in the policy (e.g., request_downscaling, request_pausing).
        """
        # Get current period for usage calculation
        current_period = self._get_current_period()

        # The resources the policy covers, as evaluation and the settings sync
        # select them. Blocked and archived organisations count, as they do
        # there.
        resources = self.covered_resources().exclude(
            state__in=(
                marketplace_enums.ResourceStates.TERMINATED,
                marketplace_enums.ResourceStates.TERMINATING,
            )
        )

        # Check each resource against thresholds
        for resource in resources:
            usage_percentage = self.get_resource_usage_percentage(
                resource, current_period
            )

            # Check if we've crossed any threshold
            if (
                "request_slurm_resource_pausing" in self.actions
                or "request_pausing" in self.actions
            ):
                # Check grace limit (typically 120%)
                grace_limit_percentage = (1 + self.grace_ratio) * 100
                if usage_percentage >= grace_limit_percentage:
                    logger.info(
                        f"Resource {resource.uuid} exceeds grace limit: {usage_percentage:.1f}% >= {grace_limit_percentage:.1f}%"
                    )
                    return True

            if (
                "request_slurm_resource_downscaling" in self.actions
                or "request_downscaling" in self.actions
            ):
                # Check normal threshold (100%)
                if usage_percentage >= 100:
                    logger.info(
                        f"Resource {resource.uuid} exceeds threshold: {usage_percentage:.1f}% >= 100%"
                    )
                    return True

            if (
                "notify_organization_owners" in self.actions
                or "notify_external_user" in self.actions
            ):
                # Notification threshold can be lower (e.g., 80%)
                notification_threshold = 80  # Could be made configurable
                if usage_percentage >= notification_threshold:
                    logger.info(
                        f"Resource {resource.uuid} exceeds notification threshold: {usage_percentage:.1f}% >= {notification_threshold}%"
                    )
                    return True

        return False

    def get_resource_usage_percentage(self, resource, current_period=None):
        """Calculate billing-weighted usage percentage for a resource.

        Uses TRES billing weights to produce a single percentage from
        per-component allocation and usage dicts.

        Returns:
            float: Usage percentage (0-inf), where 100 = full allocation used
        """
        if not current_period:
            current_period = self._get_current_period()

        base_allocation = self._get_base_allocation(resource)

        if self.carryover_enabled and base_allocation:
            total_allocation, _ = self._calculate_allocation_with_carryover(
                resource,
                base_allocation,
                current_period,
                {
                    "carryover_enabled": True,
                    "carryover_factor": self.carryover_factor,
                },
            )
        else:
            total_allocation = dict(base_allocation)

        current_usage = self._get_current_period_usage(resource, current_period)

        if not total_allocation:
            return 0

        # Compute billing-weighted scalar values for allocation and usage
        weights = self.tres_billing_weights or self._get_default_tres_weights()

        def _weighted_sum(data):
            total = 0.0
            for comp, value in data.items():
                weight = weights.get(comp, 0)
                if not weight:
                    for wk, wv in weights.items():
                        if wk.lower() == comp.lower():
                            weight = wv
                            break
                if weight:
                    total += value * weight
                else:
                    # No weight mapping — include raw value as fallback
                    total += value
            return total

        alloc_scalar = _weighted_sum(total_allocation)
        usage_scalar = _weighted_sum(current_usage)

        if alloc_scalar > 0:
            return (usage_scalar / alloc_scalar) * 100
        return 0

    def _get_current_period_usage(self, resource, current_period):
        """Get per-component usage for resource in current period.

        Delegates to the shared get_current_period_usage() so the UI
        panel and policy enforcement use the same ComponentUsage aggregation.

        Returns:
            dict[str, float]: Usage per component type
        """
        # Local import to avoid circular dependency:
        # policy.models → marketplace.utils → marketplace.models
        from waldur_mastermind.marketplace.usage.utils import get_current_period_usage

        limit_period = self._get_component_limit_period()
        if not limit_period:
            limit_period = POLICY_PERIOD_TO_LIMIT_PERIOD.get(self.period)
        return get_current_period_usage(resource, limit_period=limit_period)

    def apply_policy_actions(self, resource):
        """Apply policy actions - calculate and send settings to site agent."""
        try:
            # Calculate SLURM settings
            settings = self.calculate_slurm_settings(resource)

            # Send settings to site agent via API
            # This would integrate with the site agent's API endpoints
            success = self._send_settings_to_site_agent(resource, settings)

            if success:
                logger.info(
                    f"Successfully applied periodic settings for resource {resource.uuid}"
                )
                return True
            else:
                logger.warning(
                    f"Failed to apply periodic settings for resource {resource.uuid}"
                )
                return False

        except Exception as e:
            logger.error(f"Error applying policy for resource {resource.uuid}: {e}")
            return False

    def _send_settings_to_site_agent(self, resource, settings):
        """Send calculated settings to site agent via STOMP message."""
        import datetime

        from waldur_core.logging import tasks as logging_tasks
        from waldur_core.logging.enums import ObservableObjectType
        from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

        from . import slurm_commands, utils

        # Only a site agent applies these settings. Other consumers also receive
        # resource_periodic_limits (global ones, anything bound to the offering
        # or its customer), so without this check a send with no agent listening
        # would still mark the period synced and record production commands.
        # The marker then makes the agent's first real sync skip the period's
        # RawUsage reset (reset_raw_usage=False).
        if not utils.offering_has_site_agent_queue(
            resource.offering, ObservableObjectType.RESOURCE_PERIODIC_LIMITS
        ):
            logger.info(
                "Not sending periodic settings for resource %s: no site agent has "
                "registered a resource_periodic_limits queue on offering %s.",
                resource.backend_id,
                resource.offering.uuid,
            )
            return False

        try:
            # Prepare STOMP message payload for periodic limits update
            message_payload = {
                "resource_uuid": str(resource.uuid),
                "backend_id": resource.backend_id,
                "offering_uuid": str(
                    resource.offering.uuid
                ),  # Required by prepare_messages
                "policy_uuid": str(self.uuid),
                "action": "apply_periodic_settings",
                "settings": settings,
                "timestamp": datetime.datetime.now().isoformat(),
            }

            # Prepare messages using marketplace utils
            messages = site_agent_utils.prepare_messages(
                offering=resource.offering,
                message_payload=message_payload,
                affected_object=ObservableObjectType.RESOURCE_PERIODIC_LIMITS,
            )

            # Building the messages re-checks each recipient, so the agent can
            # be dropped (a revoked role, payload filters, a stale legacy row)
            # while a non-agent consumer still gets one. Record nothing then.
            if messages and not utils.messages_reach_site_agent(
                resource.offering,
                ObservableObjectType.RESOURCE_PERIODIC_LIMITS,
                messages,
            ):
                logger.warning(
                    "Not sending periodic settings for resource %s: no site agent "
                    "of offering %s would receive them.",
                    resource.backend_id,
                    resource.offering.uuid,
                )
                return False

            # Publish STOMP messages to site agent
            if messages:
                logging_tasks.publish_messages.delay(messages)
                logger.info(
                    f"Published periodic limits STOMP message for resource {resource.backend_id}"
                )
                # Mark the period as synced so the next sync within this
                # same period emits reset_raw_usage=False.
                self._record_synced_period(resource, self._get_current_period())

                # Write SlurmCommandHistory records for the commands sent
                try:
                    account = resource.backend_id or resource.name
                    current_period = self._get_current_period()
                    preview_commands = slurm_commands.generate_preview_commands(
                        account=account,
                        settings=settings,
                        current_usage=0,
                        current_qos="normal",
                    )
                    for cmd in preview_commands:
                        SlurmCommandHistory.objects.create(
                            policy=self,
                            resource=resource,
                            billing_period=current_period,
                            command_type=cmd.get("type", "unknown"),
                            description=cmd.get("description", ""),
                            shell_command=cmd.get("command", ""),
                            parameters=cmd.get("parameters", {}),
                            execution_mode="production",
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to create command history for resource %s: %s",
                        resource.uuid,
                        e,
                    )

                return True
            else:
                logger.warning(
                    "No STOMP messages prepared for resource %s (offering %s): no "
                    "queue registered for object_type=resource_periodic_limits. "
                    "Such queues are registered only by a site agent running in "
                    "event_process mode, with stomp_enabled=true and "
                    "backend_settings.periodic_limits.enabled=true for this offering.",
                    resource.backend_id,
                    resource.offering.uuid,
                )
                return False

        except Exception as e:
            logger.error(
                f"Failed to publish STOMP message for resource {resource.uuid}: {e}"
            )
            return False


class SlurmCommandHistory(core_models.UuidMixin, TimeStampedModel):
    """Stores history of SLURM commands executed via periodic policies.

    This model tracks:
    - Commands that were executed (or would be executed in emulator mode)
    - Command type, description, and actual shell command
    - Execution metadata: timestamp, mode, success/failure
    """

    policy = models.ForeignKey(
        "SlurmPeriodicUsagePolicy",
        on_delete=models.CASCADE,
        related_name="command_history",
    )
    resource = models.ForeignKey(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="slurm_command_history",
    )
    billing_period = models.CharField(
        max_length=20,
        help_text=_("Billing period identifier, e.g. '2026-Q1'"),
    )

    # Command details
    command_type = models.CharField(
        max_length=50,
        help_text=_("Type of command: fairshare, limits, qos, reset_usage"),
    )
    description = models.TextField(
        help_text=_("Human-readable description of what the command does")
    )
    shell_command = models.TextField(
        help_text=_("Actual shell command that was/would be executed")
    )
    parameters = models.JSONField(
        default=dict,
        help_text=_("Command parameters as key-value pairs"),
    )

    # Execution metadata
    executed_at = models.DateTimeField(auto_now_add=True)
    execution_mode = models.CharField(
        max_length=20,
        choices=[("production", "Production"), ("emulator", "Emulator")],
        default="production",
        help_text=_("Whether command was executed in production or emulator mode"),
    )
    success = models.BooleanField(
        default=True,
        help_text=_("Whether the command execution was successful"),
    )
    error_message = models.TextField(
        blank=True,
        help_text=_("Error message if command execution failed"),
    )

    class Meta:
        ordering = ["-executed_at", "id"]
        verbose_name = _("SLURM Command History")
        verbose_name_plural = _("SLURM Command History")
        indexes = [
            models.Index(fields=["resource", "billing_period"]),
            models.Index(fields=["policy", "billing_period"]),
            # The newest rows of a resource under a policy: what the site
            # agent's command result updates, and what the cleanup keeps.
            models.Index(
                fields=["policy", "resource", "-executed_at"],
                name="slurm_cmd_hist_newest_idx",
            ),
        ]

    def __str__(self):
        return f"{self.command_type} for {self.resource} at {self.executed_at}"


class SlurmPolicyEvaluationLog(core_models.UuidMixin, TimeStampedModel):
    """Persistent log of SLURM periodic usage policy evaluations.

    Each record captures a single evaluation of a resource against a policy,
    including usage data, actions taken, state transitions, and site agent feedback.
    """

    policy = models.ForeignKey(
        "SlurmPeriodicUsagePolicy",
        on_delete=models.CASCADE,
        related_name="evaluation_logs",
    )
    resource = models.ForeignKey(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="slurm_evaluation_logs",
    )
    billing_period = models.CharField(
        max_length=20,
        help_text=_("Billing period identifier, e.g. '2026-Q1'"),
    )

    # Usage data at evaluation time
    usage_percentage = models.FloatField(
        help_text=_("Resource usage percentage at the time of evaluation"),
    )
    grace_limit_percentage = models.FloatField(
        help_text=_("Grace limit percentage threshold (e.g. 120 for 20% grace)"),
    )

    # Actions and state transitions
    actions_taken = models.JSONField(
        default=list,
        help_text=_(
            "List of actions taken during this evaluation (e.g. ['pause', 'notify'])"
        ),
    )
    previous_state = models.JSONField(
        default=dict,
        help_text=_(
            "Resource state before evaluation: {paused: bool, downscaled: bool}"
        ),
    )
    new_state = models.JSONField(
        default=dict,
        help_text=_(
            "Resource state after evaluation: {paused: bool, downscaled: bool}"
        ),
    )

    # STOMP / site agent tracking
    stomp_message_sent = models.BooleanField(
        default=False,
        help_text=_("Whether a STOMP message was sent to the site agent"),
    )
    site_agent_confirmed = models.BooleanField(
        null=True,
        default=None,
        help_text=_(
            "Whether the site agent confirmed command execution (null = no response yet)"
        ),
    )
    site_agent_response = models.JSONField(
        null=True,
        default=None,
        help_text=_("Response payload from the site agent"),
    )

    # Timestamp
    evaluated_at = models.DateTimeField(
        auto_now_add=True,
        help_text=_("When this evaluation was performed"),
    )

    class Meta:
        ordering = ["-evaluated_at", "id"]
        verbose_name = _("SLURM Policy Evaluation Log")
        verbose_name_plural = _("SLURM Policy Evaluation Logs")
        indexes = [
            models.Index(fields=["resource", "billing_period"]),
            models.Index(fields=["policy", "billing_period"]),
            models.Index(fields=["policy", "evaluated_at"]),
        ]

    def __str__(self):
        return (
            f"Evaluation of {self.resource} against policy {self.policy} "
            f"at {self.evaluated_at}: {self.usage_percentage:.1f}% usage"
        )


# The estimated-cost policies keep a version history, so who changed a limit,
# period, credit handling or actions, and when, can be traced (#602). Versions
# are written by the REST API's create and update (CreateReversionMixin /
# UpdateReversionMixin on their viewsets); evaluation saves of `has_fired` run
# outside any revision block and add none.
reversion.register(ProjectEstimatedCostPolicy)
reversion.register(CustomerEstimatedCostPolicy)
reversion.register(OfferingEstimatedCostPolicy)
