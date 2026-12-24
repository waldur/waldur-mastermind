import datetime
import decimal
import logging
from calendar import monthrange
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from dateutil.parser import parse as parse_datetime
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import DatabaseError, models
from django.db.models import Index
from django.db.models.aggregates import Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField
from drf_spectacular.utils import extend_schema_field
from model_utils import FieldTracker
from model_utils.tracker import FieldInstanceTracker
from rest_framework import exceptions as rf_exceptions
from reversion import revisions as reversion

from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import project_billing_q, project_credit_q
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices.enums import PolicyPeriods
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, LimitPeriods
from waldur_mastermind.marketplace.pricing import periods as pricing_periods
from waldur_mastermind.marketplace.resources import models as resources_models

from . import enums, utils

if TYPE_CHECKING:
    from uuid import UUID

    from django.db.models.fields.related_descriptors import RelatedManager
    from django_stubs_ext import StrOrPromise

logger = logging.getLogger(__name__)


def get_created_date():
    now = timezone.now()
    return datetime.date(now.year, now.month, 1)


class Invoice(
    structure_models.StructureLoggableMixin,
    core_models.UuidMixin,
    core_models.BackendMixin,
    models.Model,
):
    """Invoice describes billing information about purchased resources for customers on a monthly basis"""

    items: models.Manager["InvoiceItem"]

    class Permissions:
        customer_path = "customer"
        list_permission = PermissionEnum.LIST_INVOICES

    class Meta:
        unique_together = ("customer", "month", "year")
        indexes = [
            Index(
                fields=["year", "month", "customer"], name="inv_invoice_year_month_idx"
            ),
        ]

    class States:
        PENDING = "pending"
        PENDING_FINALIZATION = "pending_finalization"
        CREATED = "created"
        PAID = "paid"
        CANCELED = "canceled"

        CHOICES = (
            (PENDING, _("Pending")),
            (PENDING_FINALIZATION, _("Pending finalization")),
            (CREATED, _("Created")),
            (PAID, _("Paid")),
            (CANCELED, _("Canceled")),
        )

        # Invoice states that still accept modifications (usage, items, etc.)
        MUTABLE_STATES = (PENDING, PENDING_FINALIZATION)

    month = models.PositiveSmallIntegerField(
        default=utils.get_current_month,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
    )
    year = models.PositiveSmallIntegerField(default=utils.get_current_year)
    created = models.DateField(null=True, blank=True, default=get_created_date)
    state = models.CharField(
        max_length=30, choices=States.CHOICES, default=States.PENDING
    )
    customer = models.ForeignKey(
        structure_models.Customer,
        verbose_name=_("organization"),
        related_name="+",
        on_delete=models.CASCADE,
    )
    total_cost = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=2,
        help_text=_("Cached value for total cost."),
        editable=False,
    )
    total_price = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=2,
        help_text=_("Cached value for total price."),
        editable=False,
    )
    tax_percent = models.DecimalField(
        default=0,
        max_digits=4,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    vat_reverse_charge = models.BooleanField(
        default=False,
        help_text=_(
            "The customer accounts for the VAT (reverse charge, VAT Directive "
            "Art. 44): a company with a verified EU VAT number or outside the EU."
        ),
    )
    invoice_date = models.DateField(
        null=True,
        blank=True,
        help_text=_("Date then invoice moved from state pending to created."),
    )
    payment_url = models.URLField(
        help_text=_("URL for initiating payment via payment gateway."),
        blank=True,
    )
    reference_number = models.CharField(
        help_text=_("Reference number associated with the invoice."),
        max_length=300,
        blank=True,
    )
    notification_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_("When the invoice was last emailed to its recipients."),
    )

    def get_log_fields(self):
        return ("uuid", "name", "year", "month", "customer")

    tracker = cast(FieldInstanceTracker, FieldTracker())

    def update_cache(self):
        """Update cached total_cost and total_price fields if they have changed."""
        updates = {}

        # Read once: each access of ``price`` or ``total`` loads every item.
        current_price = self.price
        current_total = self._add_tax(current_price)
        # Convert to Decimal if not already and compare numeric values
        stored_total = (
            decimal.Decimal(self.total_cost)
            if not isinstance(self.total_cost, decimal.Decimal)
            else self.total_cost
        )
        if stored_total != current_total:
            updates["total_cost"] = current_total

        # Convert to Decimal if not already and compare numeric values
        stored_price = (
            decimal.Decimal(self.total_price)
            if not isinstance(self.total_price, decimal.Decimal)
            else self.total_price
        )
        if stored_price != current_price:
            updates["total_price"] = current_price

        if updates:
            for field, value in updates.items():
                setattr(self, field, value)
            try:
                self.save(update_fields=list(updates.keys()))
            except DatabaseError as e:
                # Check if this is a race condition where invoice was deleted
                if "did not affect any rows" in str(e):
                    logger.debug(
                        "Invoice %s was deleted during cache update, skipping", self.pk
                    )
                else:
                    logger.error(
                        "Failed to update cached fields for Invoice %s: %s", self.pk, e
                    )

    @property
    def tax(self) -> decimal.Decimal:
        return self.price * self.tax_percent / 100

    def _add_tax(self, price: decimal.Decimal) -> decimal.Decimal:
        return price + price * self.tax_percent / 100

    @property
    def total(self) -> decimal.Decimal:
        return self._add_tax(self.price)

    @property
    def price(self) -> decimal.Decimal:
        return quantize_price(
            decimal.Decimal(sum(item.price for item in self.items.all()))
        )

    @property
    def tax_current(self) -> decimal.Decimal:
        return self.price_current * self.tax_percent / 100

    @property
    def total_current(self) -> decimal.Decimal:
        return self.price_current + self.tax_current

    @property
    def price_current(self) -> decimal.Decimal | int:
        return sum(item.price_current for item in self.items.all())

    @property
    def due_date(self) -> datetime.date | None:
        """None until the invoice is issued and has an invoice date."""
        if self.invoice_date:
            return self.invoice_date + datetime.timedelta(
                days=settings.WALDUR_INVOICES["PAYMENT_INTERVAL"]
            )

    @property
    def number(self) -> int:
        return 100000 + self.id

    def set_pending_finalization(self):
        """
        Change state from pending to pending_finalization.
        Used during grace period: invoice still accepts usage updates
        but is no longer the active month's invoice.
        """
        if self.state != self.States.PENDING:
            raise IncorrectStateException(_("Invoice must be in pending state."))
        self.state = self.States.PENDING_FINALIZATION
        self.save(update_fields=["state"])

    def set_created(self):
        """
        Change state from pending or pending_finalization to created or paid.
        """
        if self.state not in self.States.MUTABLE_STATES:
            raise IncorrectStateException(
                _("Invoice must be in pending or pending finalization state.")
            )

        # The structure app may not import invoices, so Customer cannot declare
        # the relation.
        if self.customer.paymentprofile_set.filter(  # ty: ignore[missing-attribute]
            is_active=True, payment_type=PaymentType.FIXED_PRICE
        ).count():
            self.state = self.States.PAID
        else:
            self.state = self.States.CREATED

        self.invoice_date = timezone.now().date()
        self.save(update_fields=["state", "invoice_date"])

    def __str__(self):
        return f"{self.customer} | {self.year}-{self.month}"


class InvoiceItem(
    structure_models.StructureLoggableMixin,
    core_models.UuidMixin,
    common_mixins.ProductCodeMixin,
    common_mixins.UnitPriceMixin,
):
    """
    It is expected that get_scope_type method is defined as class method in scope class
    as it is used in generic invoice item serializer.

    1) For fixed components quantity field stores number of days or hours resource
    was used from the time it was purchased or from the start of current month
    till the time it was terminated or billing plan has been switched or end of current month.

    2) For usage-based components quantity field stores amount of quota reported for the resource
    during the current billing period (ie month).

    3) For limit-based components quantity field stores amount of quota requested
    for the resource during provisioning. If limit type is monthly, this value is copied from
    previous billing period until resource is terminated.
    """

    class Permissions:
        customer_path = "invoice__customer"
        list_permission = PermissionEnum.LIST_INVOICES
        # Project roles see their project's items as far as the customer's
        # project_billing_visibility allows.
        build_query = project_billing_q

    invoice = models.ForeignKey(
        on_delete=models.CASCADE, to=Invoice, related_name="items"
    )
    quantity = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
    )
    measured_unit = models.CharField(
        max_length=30, help_text=_("Unit of measurement, for example, GB."), blank=True
    )
    resource = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=resources_models.Resource,
        related_name="invoice_items",
        null=True,
    )
    resource_id: int | None
    plan_component = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=catalog_models.PlanComponent,
        related_name="invoice_items",
        null=True,
        blank=True,
    )
    name = models.TextField(default="")
    # InvoiceDetailsDict names what a marketplace item holds; plugins and discount
    # lines have keys of their own.
    details: dict[str, Any] = models.JSONField(
        default=dict, blank=True, help_text=_("Stores data about scope")
    )  # type: ignore

    start = models.DateTimeField(
        default=utils.get_current_month_start,
        help_text=_("Date and time when item usage has started."),
    )
    end = models.DateTimeField(
        default=utils.get_current_month_end,
        help_text=_("Date and time when item usage has ended."),
    )

    # Project name and UUID should be stored separately because project is not available after removal
    project = models.ForeignKey(
        structure_models.Project, on_delete=models.SET_NULL, null=True
    )
    project_name = models.CharField(
        max_length=structure_models.PROJECT_NAME_LENGTH, blank=True
    )
    project_uuid = models.CharField(max_length=32, blank=True)
    backend_uuid = models.UUIDField(null=True, blank=True)
    credit = models.ForeignKey["CustomerCredit | None"](
        "CustomerCredit", on_delete=models.SET_NULL, null=True, editable=False
    )
    #: The month whose cost a compensation pays when that is not the month of
    #: the invoice it is written on: a project credit paying an earlier invoice
    #: (see `settlement`). Cost-by-month figures count such an item in this
    #: month (`utils.month_q`), so it does not lower the cost of the month it
    #: happens to be invoiced in.
    compensated_period = models.DateField(
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "First day of the earlier month whose cost this compensation pays."
        ),
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    @property
    def tax(self) -> decimal.Decimal:
        return self.price * self.invoice.tax_percent / 100

    @property
    def tax_current(self) -> decimal.Decimal:
        return self.price_current * self.invoice.tax_percent / 100

    @property
    def total(self) -> decimal.Decimal:
        return self.price + self.tax

    def _price(self, current=False) -> decimal.Decimal:
        """
        For components billed daily and hourly this method returns estimated price if `current` is True.
        Otherwise, it returns total price calculated using `quantity` field.
        It is assumed that value of `quantity` field is updated automatically when invoice item is terminated.
        """
        quantity = self.quantity
        if current:
            if self.unit == self.Units.PER_HOUR:
                quantity = pricing_periods.get_full_hours(
                    self.start, min(self.end, timezone.now())
                )
            if self.unit == self.Units.PER_DAY:
                quantity = pricing_periods.get_full_days(
                    self.start, min(self.end, timezone.now())
                )

        return quantize_price(self.unit_price * decimal.Decimal(quantity))

    def get_measured_unit(self) -> "StrOrPromise":
        if self.measured_unit:
            return self.measured_unit

        if self.credit:
            return ""

        plural = self.quantity > 1

        if self.unit == self.Units.QUANTITY:
            if not self.resource or not self.resource.scope:
                return ""

            if getattr(self.resource.scope, "content_type", None):
                meta = self.resource.scope.content_type.model_class()._meta
            else:
                meta = self.resource.scope._meta
            return (
                str(meta.verbose_name_plural).lower()
                if plural
                else str(meta.verbose_name).lower()
            )
        elif self.unit == self.Units.PER_HOUR:
            return _("hours") if plural else _("hour")
        elif self.unit == self.Units.PER_DAY:
            return _("days") if plural else _("day")
        elif self.unit == self.Units.PER_HALF_MONTH:
            return _("percents from half a month")
        else:
            return _("percents from a month")

    def get_project_uuid(self) -> "str | UUID | None":
        if self.project_uuid:
            return self.project_uuid
        if self.project:
            return self.project.uuid
        return None

    def get_project_name(self) -> str:
        if self.project_name:
            return self.project_name
        if self.project:
            return self.project.name
        return "N/A"

    @property
    def price(self) -> decimal.Decimal:
        return self._price()

    @property
    def price_current(self) -> decimal.Decimal:
        return self._price(current=True)

    def get_plan_component(self) -> catalog_models.PlanComponent | None:
        # Use direct relationship first
        if self.plan_component:
            return self.plan_component

        # Fallback to details field for backward compatibility
        plan_component_id = self.details.get("plan_component_id")
        if not plan_component_id:
            return None
        try:
            return catalog_models.PlanComponent.objects.get(id=plan_component_id)
        except catalog_models.PlanComponent.DoesNotExist:
            return None

    def update_quantity(self):
        """
        For fixed-price component quantity is updated when item is terminated.
        For usage-based component quantity is updated when usage is reported.
        For limit-based component quantity is updated when limit is updated for total limit component
        or item is terminated for month or annual limit component.
        """
        plan_component = self.get_plan_component()
        if not plan_component:
            return
        if not plan_component.component:
            return
        effective = billing_mode.resolve_component(
            plan_component.component, plan_component.plan
        )
        if effective.billing_type == BillingTypes.FIXED or (
            effective.billing_type == BillingTypes.LIMIT
            and effective.limit_period != LimitPeriods.TOTAL
        ):
            self._update_quantity()

    def _update_quantity(self):
        new_quantity = pricing_periods.get_quantity(self.unit, self.start, self.end)
        if new_quantity != self.quantity:
            self.quantity = new_quantity
        self.save(update_fields=["quantity"])

    def terminate(self, end=None):
        self.end = end or timezone.now()
        self.save(update_fields=["end"])
        self.update_quantity()

        resource_limit_periods = self.details.get("resource_limit_periods")
        if resource_limit_periods:
            # TOTAL limit period is a one-time charge — no day-based proration
            if self.details.get("limit_period") == LimitPeriods.TOTAL:
                return

            last_period = resource_limit_periods[-1]
            last_period["end"] = self.end.isoformat()
            last_period["billing_periods"] = pricing_periods.get_full_days(
                parse_datetime(last_period["start"]), self.end
            )
            # int() would truncate a fractional limit to zero and bill the
            # final sub-period as nothing; on a value like "1.4" further down
            # it raises outright. Compute in Decimal, which is exact and
            # renders without a binary expansion.
            last_period["total"] = str(
                decimal.Decimal(str(last_period["quantity"]))
                * last_period["billing_periods"]
            )
            self.quantity = self.quantity_from_limit_periods()
            self.save(update_fields=["details", "quantity"])

    def quantity_from_limit_periods(self) -> decimal.Decimal:
        """Quantity of a limit-based item from its ``resource_limit_periods``.

        Items billed per day count ``limit × days`` over every period. Items
        billed per month (or any other unit) charge the plan's fee for the
        month whatever the number of days, so their quantity is the day-weighted
        average limit over the item's span — the same rule
        ``LimitPeriodProcessor._update_invoice_item`` applies to limit changes.
        """
        periods = self.details.get("resource_limit_periods") or []
        if self.unit == self.Units.PER_DAY:
            # total is a decimal string once a limit is fractional, and
            # int("1.4") raises ValueError.
            return decimal.Decimal(
                sum(decimal.Decimal(period["total"]) for period in periods)
            )
        # Weigh by each period's own day count (a partial day counts as one),
        # and divide by the same total so equal limits always yield the limit.
        days = [
            pricing_periods.get_full_days(
                parse_datetime(period["start"]), parse_datetime(period["end"])
            )
            for period in periods
        ]
        total_days = sum(days)
        if total_days <= 0:
            return decimal.Decimal(0)
        weighted = sum(
            decimal.Decimal(str(period["quantity"])) * period_days
            for period, period_days in zip(periods, days, strict=True)
        )
        return quantize_price(decimal.Decimal(weighted) / total_days)

    class Meta:
        indexes = [
            Index(fields=["resource", "invoice"], name="inv_item_resource_invoice_idx"),
        ]

    def __str__(self):
        return self.name or "<InvoiceItem %s>" % self.pk

    def get_log_fields(self):
        return ("uuid", "invoice")


class PaymentType(models.CharField):
    FIXED_PRICE = "fixed_price"
    MONTHLY_INVOICES = "invoices"
    PAYMENT_GW_MONTHLY = "payment_gw_monthly"

    CHOICES = (
        (FIXED_PRICE, "Fixed-price contract"),
        (MONTHLY_INVOICES, "Monthly invoices"),
        (PAYMENT_GW_MONTHLY, "Payment gateways (monthly)"),
    )

    def __init__(self, *args, **kwargs):
        kwargs["max_length"] = 30
        kwargs["choices"] = self.CHOICES
        super().__init__(*args, **kwargs)


class PaymentProfile(core_models.UuidMixin, core_models.NameMixin, models.Model):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        payment_set: RelatedManager["Payment"]

    organization = models.ForeignKey(
        structure_models.Customer, on_delete=models.PROTECT
    )
    payment_type = PaymentType()
    attributes = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(null=True, default=True)

    def __str__(self):
        return f"{self.organization.name} ({self.payment_type})"

    class Permissions:
        customer_path = "organization"

    @classmethod
    def get_url_name(cls):
        return "payment-profile"

    def save(self, *args, **kwargs):
        if self.is_active is False:
            self.is_active = None

        if self.is_active:
            self.__class__.objects.filter(organization=self.organization).exclude(
                pk=self.pk
            ).update(is_active=None)

        return super().save(*args, **kwargs)

    class Meta:
        unique_together = ("organization", "is_active")


class Payment(core_models.UuidMixin, core_models.TimeStampedModel):
    profile = models.ForeignKey(
        PaymentProfile, on_delete=models.PROTECT, null=False, blank=False
    )
    sum = models.DecimalField(
        default=0, max_digits=10, decimal_places=2, null=False, blank=False
    )
    date_of_payment = models.DateField(
        null=False,
        blank=False,
    )
    proof = models.FileField(upload_to="proof_of_payment", null=True, blank=True)
    invoice = models.ForeignKey(
        Invoice, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Permissions:
        customer_path = "profile__organization"

    @classmethod
    def get_url_name(cls):
        return "payment"


def with_item_serialization_hints(queryset):
    """Preload what InvoiceItemSerializer reads of every invoice item.

    Prefetched rather than joined: the items of an invoice share a few
    resources, projects and plan components, each of which is loaded once.
    """
    return queryset.prefetch_related(
        "resource",
        "project",
        "credit",
        "plan_component__plan",
        "plan_component__component__offering",
    )


def creditable_items(
    invoice, credit, project=None
) -> tuple[list["InvoiceItem"], dict[str, decimal.Decimal]]:
    """Items on an invoice that a credit may be drawn against.

    Returns the chargeable items and, keyed by item uuid, what already lowers
    each one: the volume discounts paired with it and what a deleted credit
    paid for it.

    Eligibility lives here because two callers must agree on it: the monthly
    compensation run, which draws the credit, and the credit's own report of
    what the open month will draw, which has to answer before any compensation
    item exists.

    An item with no resource cannot be attributed to an offering, so no credit
    covers it. An empty offering list on the credit means unrestricted, not
    "nothing" — the restriction only applies when one is stated.
    """
    items_queryset = invoice.items.exclude(resource__isnull=True).select_related(
        "resource", "resource__offering", "resource__project", "project"
    )

    credit_offering_ids = set(credit.offerings.values_list("id", flat=True))
    if credit_offering_ids:
        items_queryset = items_queryset.filter(
            resource__offering_id__in=credit_offering_ids
        )

    if project is not None:
        items_queryset = items_queryset.filter(resource__project=project)

    # Volume-discount line items are already negative reductions paired with
    # a chargeable item (via details["discount_of_item"]). They are not
    # compensated themselves, but their reduction must lower the credit
    # drawn for the item they discount — otherwise credit is consumed on the
    # gross price and the invoice can go negative. Sum each item's paired
    # discounts so compensation operates on the net cost. Filtered in Python
    # to avoid JSON-key exclude semantics dropping items whose details lack
    # the key entirely.
    reduction_by_item: dict[str, decimal.Decimal] = {}
    chargeable_items: list[InvoiceItem] = []
    for it in items_queryset:
        details = it.details or {}
        if details.get("is_compensation"):
            # A compensation is a draw already made, not a cost to draw against.
            # The compensation run clears them before recalculating, so it never
            # sees one; the open-month report is not so lucky. A deleted credit's
            # is different: with no balance to give it back to, nothing clears
            # it, so what it paid stands and the credit in place pays the rest.
            target = None if it.credit_id else details.get("compensation_of_item")
        elif details.get("is_discount"):
            target = details.get("discount_of_item")
        else:
            chargeable_items.append(it)
            continue
        if target:
            reduction_by_item[target] = (
                reduction_by_item.get(target, decimal.Decimal(0)) + it.price
            )

    return chargeable_items, reduction_by_item


def creditable_cost(invoice, credit, project=None) -> decimal.Decimal:
    """Cost on an invoice that a credit is eligible to be drawn against.

    Net of what already lowers each item and floored per item, matching what
    the compensation run will actually draw. Uncapped by the credit balance:
    this reports the demand on the credit, not what it can afford to meet.
    """
    chargeable_items, reduction_by_item = creditable_items(invoice, credit, project)
    return sum(
        (
            max(
                item.price + reduction_by_item.get(item.uuid.hex, decimal.Decimal(0)),
                decimal.Decimal(0),
            )
            for item in chargeable_items
        ),
        decimal.Decimal(0),
    )


class BaseCredit(core_models.UuidMixin, core_models.TimeStampedModel):
    class MinimalConsumptionLogic:
        FIXED = "fixed"
        LINEAR = "linear"

        CHOICES = (
            (FIXED, "Fixed"),
            (LINEAR, "Linear"),
        )

    expected_consumption = models.DecimalField(
        default=0,
        validators=[MinValueValidator(decimal.Decimal("0"))],
        max_digits=16,
        decimal_places=5,
    )
    minimal_consumption_logic = models.CharField(
        max_length=10,
        choices=MinimalConsumptionLogic.CHOICES,
        default=MinimalConsumptionLogic.FIXED,
    )
    grace_coefficient = models.DecimalField(
        max_digits=3,
        decimal_places=0,
        default=decimal.Decimal("0"),
    )
    apply_as_minimal_consumption = models.BooleanField(default=True)
    end_date = models.DateField(null=True)
    value = models.DecimalField(
        default=0,
        validators=[MinValueValidator(decimal.Decimal("0"))],
        max_digits=16,
        decimal_places=5,
    )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        end_date_being_written = update_fields is None or "end_date" in update_fields
        if end_date_being_written and self.end_date and self.end_date.day != 1:
            raise rf_exceptions.ValidationError(
                {"end_date": "End date must be the first day of the month."}
            )
        super().save(*args, **kwargs)

    @property
    def time_left_factor(self) -> decimal.Decimal:
        today = datetime.date.today()
        days_until_credit_end = decimal.Decimal(
            # Read only for a credit that ends (see MonthlyCompensation).
            (cast(datetime.date, self.end_date).replace(day=1) - today).days
        )

        if days_until_credit_end <= 0:
            return decimal.Decimal("1")

        days_in_current_month = decimal.Decimal(monthrange(today.year, today.month)[1])
        return min(decimal.Decimal("1"), days_in_current_month / days_until_credit_end)

    @property
    def linear_consumption_base(self) -> decimal.Decimal:
        """What the linear minimal consumption spreads until the end date."""
        return self.value

    def calculate_linear_expected_consumption(
        self, total_compensation
    ) -> decimal.Decimal:
        return (
            max(decimal.Decimal("0"), self.expected_consumption - total_compensation)
            * (decimal.Decimal("1") - self.time_left_factor)
            + self.linear_consumption_base * self.time_left_factor
        )

    @property
    @extend_schema_field(decimal.Decimal)
    def minimal_consumption(self) -> decimal.Decimal | int:
        if not self.apply_as_minimal_consumption:
            return 0

        # The commitment ends with the credit. What survives the end date is
        # money that does not expire (prepayments, earnings), and a floor
        # would drain it month after month.
        today = datetime.date.today()
        if self.end_date and (self.end_date.year, self.end_date.month) < (
            today.year,
            today.month,
        ):
            return 0

        if (
            self.end_date
            and self.end_date.year == datetime.date.today().year
            and self.end_date.month == datetime.date.today().month
        ):
            return self.expected_consumption

        return (100 - self.grace_coefficient) / 100 * self.expected_consumption

    class Meta:
        abstract = True


class CustomerCredit(BaseCredit):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        lots: RelatedManager["CreditLot"]
        transactions: RelatedManager["CreditTransaction"]

    customer = models.OneToOneField(structure_models.Customer, on_delete=models.CASCADE)
    #: Empty means unrestricted. `creditable_items` applies the restriction only
    #: when a list is stated, so clearing this widens the credit to every
    #: offering rather than narrowing it to none.
    offerings = models.ManyToManyField(
        catalog_models.Offering,
        blank=True,
        help_text=(
            "Offerings the credit may be drawn against. Leave empty to allow all offerings: an empty list means unrestricted, not none. Cost on any other offering is invoiced normally and is never compensated from this credit."
        ),
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = "customer"

    @property
    @extend_schema_field(float)
    def allocated_to_projects(self) -> decimal.Decimal | int:
        return (
            ProjectCredit.objects.filter(project__customer=self.customer).aggregate(
                sum=Sum("value")
            )["sum"]
            or 0
        )

    # The API schema leaves out that this is null without an invoice.
    @property
    @extend_schema_field(float)
    def consumption_last_month(self) -> decimal.Decimal | int | None:
        last_month = core_utils.get_last_month()
        invoice = Invoice.objects.filter(
            year=last_month.year,
            month=last_month.month,
            customer=self.customer,
        ).first()

        if not invoice:
            return None

        # A payment of an earlier invoice is a one-off, not the month's
        # consumption; counting it would read as a burn rate.
        items = InvoiceItem.objects.filter(
            invoice=invoice,
            credit=self,
            compensated_period__isnull=True,
        ).select_related("invoice")
        consumption = sum([i.total for i in items]) or 0

        return consumption * -1

    def lot_balance(self, kind: str) -> decimal.Decimal:
        """What is left of this credit's lots of one kind."""
        # Prefer the queryset annotation (list endpoint) when present, else
        # aggregate on demand (detail view, direct model access).
        balance = getattr(self, f"{kind}_balance_agg", None)
        if balance is None:
            balance = self.lots.filter(kind=kind).aggregate(sum=Sum("remaining"))["sum"]
        return balance or decimal.Decimal("0")

    @property
    def withdrawable_balance(self) -> decimal.Decimal:
        """Part of the credit that may leave the platform via payouts or
        transfers: what is left of the earned lots. Granted and paid
        credit is never withdrawable, and spending earnings on usage lowers
        it for good, however much credit is granted afterwards.
        """
        return self.lot_balance(CreditLot.Kinds.EARNED)

    @property
    def paid_balance(self) -> decimal.Decimal:
        """What is left of the customer's prepayments recorded by staff."""
        return self.lot_balance(CreditLot.Kinds.PAID)

    @property
    def granted_balance(self) -> decimal.Decimal:
        """What is left of staff-granted credit."""
        return self.lot_balance(CreditLot.Kinds.GRANTED)

    @property
    def linear_consumption_base(self) -> decimal.Decimal:
        # The minimal consumption takes granted credit only (see
        # MonthlyCompensation), so only that is spread.
        return self.granted_balance

    def __str__(self):
        return f"Customer credit for {self.customer.name}, value {self.value}"


class ProjectCredit(BaseCredit):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        transactions: RelatedManager["CreditTransaction"]

    project = models.OneToOneField(structure_models.Project, on_delete=models.CASCADE)
    mark_unused_credit_as_spent_on_project_termination = models.BooleanField(
        default=False
    )
    # Staff only (enforced by the serializer): what is left of the allocation
    # also pays the cost of the project's earlier, closed invoices that no
    # credit covered (see `settlement`). The bounds are optional and inclusive.
    pay_earlier_invoices = models.BooleanField(
        default=False,
        help_text=_(
            "Also pay the cost of earlier, closed invoices of the project that no credit covered. Staff only."
        ),
    )
    earlier_invoices_from = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "First month of earlier invoices to pay, as its first day. Empty: from the first invoice."
        ),
    )
    earlier_invoices_until = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "Last month of earlier invoices to pay, as its first day. Empty: up to the last closed invoice."
        ),
    )

    CompensateIn = enums.CompensateIn

    earlier_invoices_compensate_in = models.CharField(
        max_length=20,
        choices=CompensateIn.CHOICES,
        default=CompensateIn.CURRENT_MONTH,
        help_text=_(
            "Which invoice a payment of an earlier invoice is written on: the current month's, or the paid month's own, which changes an invoice already issued."
        ),
    )

    EARLIER_INVOICES_FIELDS = (
        "pay_earlier_invoices",
        "earlier_invoices_from",
        "earlier_invoices_until",
        "earlier_invoices_compensate_in",
    )

    @property
    @extend_schema_field(float | None)  # ty: ignore[invalid-argument-type]
    def consumption_last_month(self) -> decimal.Decimal | int | None:
        """Credit drawn by this project in the previous month.

        None when that month has no invoice at all — no billing period is not
        the same statement as "drew nothing", and callers should be able to
        tell them apart.
        """
        last_month = core_utils.get_last_month()
        invoice = Invoice.objects.filter(
            year=last_month.year,
            month=last_month.month,
            customer=self.project.customer,
        ).first()

        if not invoice:
            return None

        # Nothing links a ProjectCredit to its CustomerCredit — no FK, no
        # delete guard — so the organization credit can be removed while
        # project credits survive. Without it no compensation item can exist,
        # so nothing was drawn; raising here would 500 every read of the
        # project credit, which project roles now make.
        credit = CustomerCredit.objects.filter(customer=self.project.customer).first()
        if not credit:
            return 0

        # As on CustomerCredit: a payment of an earlier invoice is not the
        # month's consumption.
        items = InvoiceItem.objects.filter(
            invoice=invoice,
            credit=credit,
            project=self.project,
            compensated_period__isnull=True,
        ).select_related("invoice")
        consumption = sum([i.total for i in items]) or 0
        return consumption * -1

    @property
    def creditable_cost_this_month(self) -> decimal.Decimal | int | None:
        """Cost booked so far this month that this credit will be drawn against.

        Not a draw: compensation is written when the month is closed, so until
        then the ledger says nothing about the open month and the only honest
        forecast is the eligible cost standing on the invoice.

        Eligible is the operative word. A credit covers the offerings named on
        the organization balance and no others, so a project buying storage
        outside that list carries cost its credit will never touch. Reporting
        the whole project invoice here instead compares that cost against a
        credit-scoped target and overstates the draw by whatever the credit
        does not cover.

        None when the customer has no open invoice for this month — no billing
        period is not the same statement as "nothing to draw".
        """
        today = datetime.date.today()
        invoice = Invoice.objects.filter(
            year=today.year,
            month=today.month,
            customer=self.project.customer,
        ).first()

        if not invoice:
            return None

        # As in consumption_last_month: the organization credit can be deleted
        # while project allocations survive, and without it nothing defines
        # which offerings are covered, so nothing is drawable.
        credit = CustomerCredit.objects.filter(customer=self.project.customer).first()
        if not credit:
            return 0

        return creditable_cost(invoice, credit, project=self.project)

    @property
    def spendable_value(self) -> decimal.Decimal:
        """Credit this project can actually draw this month.

        `value` is only an allocation: compensation stops as soon as the
        organization credit is exhausted (see MonthlyCompensation), so a
        project can show a healthy balance that cannot be spent. Exposing the
        minimum lets the dashboard say so without revealing organization
        totals to project members.
        """
        customer_credit = CustomerCredit.objects.filter(
            customer=self.project.customer
        ).first()
        if not customer_credit:
            return decimal.Decimal("0")
        return min(self.value, customer_credit.value)

    @property
    def is_limited_by_organization_credit(self) -> bool:
        """True when the organization balance, not this allocation, is binding."""
        return self.spendable_value < self.value

    # Also read by the ledger post_save handler, which needs the previous value
    # to compute the delta it records.
    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = "project__customer"
        # Read access for project roles too. The project dashboard renders
        # credit-adjusted costs and policy saturation to every project member,
        # but the credit object itself was customer-scoped, so members saw an
        # empty list — indistinguishable from "this project has no credit" —
        # and the credit panel silently disappeared. Mirrors ProjectPolicy,
        # which is customer- and project-visible for the same reason. Writes
        # stay owner/staff-only: they are guarded by the ViewSet's
        # update/partial_update/destroy permissions, not by this filter.
        # Project roles see it as far as the organization's
        # project_billing_visibility allows, as they do invoice items.
        build_query = project_credit_q

    def __str__(self):
        return f"Project credit for {self.project.name}, value {self.value}."

    def save(self, *args, **kwargs):
        customer_credit = CustomerCredit.objects.filter(
            customer=self.project.customer
        ).first()

        if not customer_credit:
            raise rf_exceptions.ValidationError(_("Customer credit does not exist."))

        self._validate_earlier_invoices_period(kwargs.get("update_fields"))

        # Only a new or growing allocation is checked. Usage draws the
        # organization credit down while the allocations stay as they are, so
        # allocations above it are a normal state (`spendable_value` caps what
        # each can draw), and the compensation, expiry and roll-back saves that
        # lower an allocation must keep working in it.
        previous_value = self.tracker.previous("value") if self.pk else None
        if previous_value is None or self.value > previous_value:
            other_allocations = (
                ProjectCredit.objects.filter(project__customer=self.project.customer)
                .exclude(pk=self.pk)
                .aggregate(sum=Sum("value"))["sum"]
                or 0
            )
            if other_allocations + self.value > customer_credit.value:
                raise rf_exceptions.ValidationError(
                    _(
                        "The sum of project credits cannot exceed the credit for organization."
                    )
                )

        return super().save(*args, **kwargs)

    def _validate_earlier_invoices_period(self, update_fields):
        """Both bounds name a month by its first day, as `end_date` does, and
        the period may not end before it starts."""
        if update_fields is not None and not set(update_fields) & {
            "earlier_invoices_from",
            "earlier_invoices_until",
        }:
            return
        errors = {
            field: _("Must be the first day of the month.")
            for field in ("earlier_invoices_from", "earlier_invoices_until")
            if getattr(self, field) and getattr(self, field).day != 1
        }
        if errors:
            raise rf_exceptions.ValidationError(errors)
        if (
            self.earlier_invoices_from
            and self.earlier_invoices_until
            and self.earlier_invoices_from > self.earlier_invoices_until
        ):
            raise rf_exceptions.ValidationError(
                {
                    "earlier_invoices_until": _(
                        "Must not be before the first month of earlier invoices to pay."
                    )
                }
            )


class CreditTransaction(core_models.UuidMixin, models.Model):
    """Append-only ledger of credit value changes, organization and project.

    Rows are written by the ``record_credit_transaction`` post_save handler
    for every value mutation; the semantic type comes from the innermost
    ``ledger.credit_transaction_type`` block (staff grant when untyped).
    Organization credit rows also move the credit's lots (see ``lots``), so
    the ledger must never be edited or deleted — corrections are new rows.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        lot_draws: RelatedManager["CreditLotDraw"]
        # Kept by CreditTransactionSerializer between its fields.
        _kind_changes: dict[str, decimal.Decimal]
        opened_lots: RelatedManager["CreditLot"]

    class Types:
        STAFF_GRANT = "staff_grant"
        TOP_UP = "top_up"
        RECLASSIFICATION = "reclassification"
        COMPENSATION = "compensation"
        MINIMAL_DRAW = "minimal_draw"
        AFFILIATE_FEE = "affiliate_fee"
        TRANSFER_IN = "transfer_in"
        TRANSFER_OUT = "transfer_out"
        PAYOUT = "payout"
        EXPIRY = "expiry"
        ROLLBACK = "rollback"
        ADJUSTMENT = "adjustment"
        WITHDRAWABLE_ADJUSTMENT = "withdrawable_adjustment"
        # A project credit paying an earlier, closed invoice (see
        # `settlement`). Not one of the month's own draws: a compensation run
        # never rolls it back, so a simulation of the month must not add it
        # back either.
        HISTORICAL_COMPENSATION = "historical_compensation"

        CHOICES = (
            (STAFF_GRANT, "Staff grant"),
            (TOP_UP, "Top-up"),
            (RECLASSIFICATION, "Reclassification"),
            (COMPENSATION, "Compensation"),
            (HISTORICAL_COMPENSATION, "Compensation of earlier invoices"),
            (MINIMAL_DRAW, "Minimal consumption draw"),
            (AFFILIATE_FEE, "Affiliate fee"),
            (TRANSFER_IN, "Transfer in"),
            (TRANSFER_OUT, "Transfer out"),
            (PAYOUT, "Payout"),
            (EXPIRY, "Expiry"),
            (ROLLBACK, "Rollback"),
            (ADJUSTMENT, "Adjustment"),
            (WITHDRAWABLE_ADJUSTMENT, "Withdrawable adjustment"),
        )

    Channels = enums.CreditTransactionChannel

    credit = models.ForeignKey(
        CustomerCredit,
        on_delete=models.CASCADE,
        related_name="transactions",
        null=True,
        blank=True,
    )
    # Project allocations are drawn on their own — for usage and, separately, to
    # reach the minimal-consumption floor — and neither movement touches the
    # organization balance, so they are ledgered in their own rows.
    project_credit = models.ForeignKey(
        "ProjectCredit",
        on_delete=models.SET_NULL,
        related_name="transactions",
        null=True,
        blank=True,
    )
    # Denormalised so the trace survives its project: ProjectCredit is deleted
    # with the project, and a ledger that loses its attribution on a delete is
    # not a ledger.
    project_uuid = models.CharField(max_length=32, blank=True, db_index=True)
    project_name = models.CharField(
        max_length=structure_models.PROJECT_NAME_LENGTH, blank=True
    )
    # First day of the month the movement belongs to. A real column because the
    # dashboards group by month, and `reference` is a GenericForeignKey that SQL
    # cannot group on.
    billing_period = models.DateField(null=True, blank=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    # Signed delta applied to CustomerCredit.value.
    amount = models.DecimalField(max_digits=16, decimal_places=5)
    transaction_type = models.CharField(max_length=30, choices=Types.CHOICES)
    # Free-text note; required for manual staff adjustments.
    comment = models.TextField(blank=True, default="")
    content_type = models.ForeignKey(
        "contenttypes.ContentType", on_delete=models.SET_NULL, null=True, blank=True
    )
    object_id = models.PositiveIntegerField(null=True, blank=True)
    reference = GenericForeignKey("content_type", "object_id")
    # Only top-ups set it; other movements keep the default.
    channel = models.CharField(
        max_length=10, choices=Channels.CHOICES, default=Channels.MANUAL
    )
    # The sender's own identifier for a top-up; a repeat on the same credit is a
    # retry, not a second payment (see `topups`).
    external_reference = models.CharField(max_length=255, blank=True, default="")

    @property
    def customer(self):
        """The organization the movement belongs to, whichever balance moved.

        None once a project allocation has been deleted: the row keeps the
        project it names, but the path back to the organization went with the
        allocation. Staff still see such rows; nobody else can, which is the
        same answer the permission paths below give.
        """
        if self.credit:
            return self.credit.customer
        if self.project_credit_id:
            return self.project_credit.project.customer
        return None

    class Permissions:
        # Both balances, because a row moves exactly one of them. An
        # organization owner reads the whole ledger of their organization;
        # project roles read their own project's drawdown as far as they read
        # ProjectCredit itself (project_billing_visibility).
        customer_path = ("credit__customer", "project_credit__project__customer")
        build_query = partial(project_credit_q, path="project_credit__project")

    class Meta:
        ordering = ["-created", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["credit", "external_reference"],
                condition=~models.Q(external_reference=""),
                name="invoices_credit_transaction_unique_external_reference",
            ),
        ]

    @classmethod
    def get_url_name(cls):
        return "credit-transaction"

    def __str__(self):
        # Project rows carry no organization credit, and a row outlives the
        # allocation it describes, so the scope is whichever of the three is
        # still there to name.
        if self.credit:
            scope = self.credit.customer.name
        elif self.project_name:
            scope = self.project_name
        else:
            scope = "a removed project"
        return f"{self.get_transaction_type_display()} of {self.amount} for {scope}"


class CreditLot(core_models.UuidMixin, core_models.TimeStampedModel):
    """One part of an organization credit, by where the money came from.

    Every inflow opens a lot and every outflow draws lots down (see ``lots``),
    so the credit's value is always the sum of what its lots have left.
    """

    class Kinds:
        GRANTED = "granted"
        PAID = "paid"
        EARNED = "earned"

        CHOICES = (
            (GRANTED, "Granted"),
            (PAID, "Paid"),
            (EARNED, "Earned"),
        )

        # Usage spends granted credit first, so that a prepayment lasts
        # and earnings stay withdrawable for as long as possible.
        DRAW_ORDER = (GRANTED, PAID, EARNED)

    credit = models.ForeignKey(
        CustomerCredit, on_delete=models.CASCADE, related_name="lots"
    )
    kind = models.CharField(max_length=20, choices=Kinds.CHOICES)
    amount = models.DecimalField(max_digits=16, decimal_places=5)
    remaining = models.DecimalField(max_digits=16, decimal_places=5)
    # The ledger row that opened the lot; empty for lots split out of the
    # balances that existed before lots were introduced.
    source = models.ForeignKey(
        CreditTransaction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="opened_lots",
    )

    class Meta:
        ordering = ["created", "id"]

    def __str__(self):
        return f"{self.get_kind_display()} lot of {self.amount} for {self.credit}"


class CreditLotDraw(models.Model):
    """How much one ledger row took from, or gave back to, one lot."""

    lot = models.ForeignKey(CreditLot, on_delete=models.CASCADE, related_name="draws")
    transaction = models.ForeignKey(
        CreditTransaction, on_delete=models.CASCADE, related_name="lot_draws"
    )
    # Positive takes from the lot, negative gives back to it.
    amount = models.DecimalField(max_digits=16, decimal_places=5)


class CustomerAffiliate(core_models.UuidMixin, core_models.TimeStampedModel):
    """Staff-configured link granting the affiliate organization a fixed
    percentage fee from every finalized invoice of the linked customer. All
    fields are writable by staff only; the affiliate organization sees its
    own links read-only.

    A customer has at most one active affiliate. Inactive links are kept for
    their fee history, so a customer changes affiliate by deactivating the
    old link rather than deleting it.
    """

    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="affiliate_links",
    )
    affiliate = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="affiliate_terms",
    )
    # Percentage of the invoice net price (pre-tax, post-compensation) plus
    # what paid credit compensated, never of the tax-inclusive total.
    # Granted credit does not count towards the fee.
    fee_percent = models.DecimalField(
        default=0,
        validators=[
            MinValueValidator(decimal.Decimal("0")),
            MaxValueValidator(decimal.Decimal("100")),
        ],
        max_digits=8,
        decimal_places=5,
    )
    is_active = models.BooleanField(default=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = "affiliate"

    class Meta:
        unique_together = ("customer", "affiliate")
        ordering = ["created", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["customer"],
                condition=models.Q(is_active=True),
                name="invoices_one_active_affiliate_per_customer",
            ),
        ]

    @classmethod
    def get_url_name(cls):
        return "customer-affiliate"

    def is_active_on(self, date: datetime.date) -> bool:
        if not self.is_active:
            return False
        if self.start_date and date < self.start_date:
            return False
        if self.end_date and date >= self.end_date:
            return False
        return True

    def calculate_fee(self, amount: decimal.Decimal) -> decimal.Decimal:
        """Return the fee earned from an invoice net price."""
        fee = amount * self.fee_percent / 100
        return max(decimal.Decimal("0"), quantize_price(decimal.Decimal(fee)))

    def __str__(self):
        return f"Affiliate link {self.customer.name} -> {self.affiliate.name}"


class AffiliateFeeAccrual(core_models.UuidMixin, core_models.TimeStampedModel):
    """One fee earned by an affiliate from one finalized invoice.

    This is the only object crossing the boundary between the referred
    customer and the affiliate organization: affiliate-facing serializers
    expose the amount and the invoice period but never the invoice itself.
    The unique constraint makes fee accrual idempotent across re-runs of
    invoice finalization.
    """

    affiliate_link = models.ForeignKey(
        CustomerAffiliate, on_delete=models.CASCADE, related_name="accruals"
    )
    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="affiliate_fee_accruals"
    )
    amount = models.DecimalField(max_digits=16, decimal_places=5)

    class Permissions:
        customer_path = "affiliate_link__affiliate"

    class Meta:
        unique_together = ("affiliate_link", "invoice")
        ordering = ["-created", "id"]

    @classmethod
    def get_url_name(cls):
        return "affiliate-fee-accrual"

    def __str__(self):
        return (
            f"Affiliate fee {self.amount} for {self.affiliate_link.affiliate.name} "
            f"from invoice {self.invoice.year}-{self.invoice.month}"
        )


class PeriodMixin(models.Model):
    Periods = PolicyPeriods

    period = FSMIntegerField(default=Periods.MONTH_1, choices=Periods.choices)

    def get_start_date(self):
        if self.period in (
            self.Periods.MONTH_1,
            self.Periods.MONTH_3,
            self.Periods.MONTH_12,
        ):
            start = core_utils.month_start(datetime.date.today())

            if self.period == self.Periods.MONTH_3:
                start = core_utils.month_start(
                    datetime.date.today() - relativedelta(months=2)
                )
            elif self.period == self.Periods.MONTH_12:
                start = core_utils.month_start(
                    datetime.date.today() - relativedelta(months=11)
                )

            return start

    class Meta:
        abstract = True


reversion.register(InvoiceItem)
reversion.register(Invoice, follow=("items",))
reversion.register(CustomerCredit)
reversion.register(ProjectCredit)


class VATRate(models.Model):
    """Standard EU VAT rate of a member state in a billing month, from the EC TEDB service.

    Rates are kept per month because an invoice is taxed at the rate in force
    at the end of its own month, and rates usually change on the 1st, the day
    the previous month is finalized.
    """

    country = models.CharField(
        max_length=2, help_text=_("ISO 3166-1 alpha-2 country code.")
    )
    year = models.PositiveSmallIntegerField(default=utils.get_current_year)
    month = models.PositiveSmallIntegerField(
        default=utils.get_current_month,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
    )
    rate = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-year", "-month", "country", "id")
        verbose_name = _("VAT rate")
        constraints = [
            models.UniqueConstraint(
                fields=["country", "year", "month"],
                name="invoices_vatrate_country_period_uniq",
            )
        ]

    def __str__(self):
        return f"{self.country} {self.year}-{self.month:02d}: {self.rate}%"
