import decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import F, OuterRef, Subquery, Sum
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.permissions import _get_project
from waldur_mastermind.billing.utils import get_current_expression
from waldur_mastermind.common.mixins import PRICE_DECIMAL_PLACES, PRICE_MAX_DIGITS
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.policy import models as policy_models

from ..invoices import utils
from . import models

PriceEstimateDecimalField = serializers.DecimalField(
    max_digits=PRICE_MAX_DIGITS, decimal_places=PRICE_DECIMAL_PLACES
)


class NestedPriceEstimateSerializer(serializers.HyperlinkedModelSerializer):
    total = serializers.SerializerMethodField()
    current = serializers.SerializerMethodField()
    tax = serializers.SerializerMethodField()
    tax_current = serializers.SerializerMethodField()

    def _parse_period(self):
        request = self.context["request"]

        try:
            year = int(request.query_params.get("year", ""))
            month = int(request.query_params.get("month", ""))

            if not utils.check_past_date(year, month):
                raise ValueError()

        except ValueError:
            year = month = None

        return year, month

    def _get_current_period(self):
        return utils.get_current_year(), utils.get_current_month()

    @extend_schema_field(PriceEstimateDecimalField)
    def get_total(self, obj) -> str:
        year, month = self._parse_period()
        value = obj.get_total(year=year, month=month) if (year and month) else obj.total
        return (
            f"{decimal.Decimal(str(value or 0)).quantize(_PRICE_ESTIMATE_QUANTIZER):f}"
        )

    @extend_schema_field(PriceEstimateDecimalField)
    def get_current(self, obj) -> str:
        year, month = self._parse_period()
        if not year and not month:
            year, month = self._get_current_period()
        value = obj.get_total(
            year=year, month=month, current=(year, month) == self._get_current_period()
        )
        return (
            f"{decimal.Decimal(str(value or 0)).quantize(_PRICE_ESTIMATE_QUANTIZER):f}"
        )

    @extend_schema_field(PriceEstimateDecimalField)
    def get_tax(self, obj) -> str:
        year, month = self._parse_period()
        if not year or not month:
            year, month = self._get_current_period()
        value = obj.get_tax(year=year, month=month)
        return (
            f"{decimal.Decimal(str(value or 0)).quantize(_PRICE_ESTIMATE_QUANTIZER):f}"
        )

    @extend_schema_field(PriceEstimateDecimalField)
    def get_tax_current(self, obj) -> str:
        year, month = self._parse_period()
        if not year and not month:
            year, month = self._get_current_period()
        value = obj.get_tax(
            year=year, month=month, current=(year, month) == self._get_current_period()
        )
        return (
            f"{decimal.Decimal(str(value or 0)).quantize(_PRICE_ESTIMATE_QUANTIZER):f}"
        )

    class Meta:
        model = models.PriceEstimate
        fields = ("total", "current", "tax", "tax_current")


_EMPTY_ESTIMATE = {
    "total": 0.0,
    "current": 0.0,
    "tax": 0.0,
    "tax_current": 0.0,
}

_PRICE_ESTIMATE_QUANTIZER = decimal.Decimal(10) ** -PRICE_DECIMAL_PLACES


def _to_price_estimate_strings(result: dict) -> dict:
    """Convert price estimate dict values to strings matching NestedPriceEstimateSerializer output."""
    return {
        k: f"{decimal.Decimal(str(v)).quantize(_PRICE_ESTIMATE_QUANTIZER):f}"
        for k, v in result.items()
    }


def _parse_period_from_request(request):
    """Parse year/month from request query params."""
    try:
        year = int(request.query_params.get("year", ""))
        month = int(request.query_params.get("month", ""))
        if not utils.check_past_date(year, month):
            return None, None
        return year, month
    except ValueError:
        return None, None


def _bulk_compute_project_estimates(project_ids, year, month):
    """Compute billing price estimates for multiple projects in a single query.

    Returns a dict mapping project_id -> {total, current, tax, tax_current}.
    Uses 1 GROUP BY query instead of 4*N individual queries.
    """
    query_year = year or utils.get_current_year()
    query_month = month or utils.get_current_month()

    qs = invoices_models.InvoiceItem.objects.filter(
        utils.month_q(query_year, query_month),
        project_id__in=project_ids,
    ).select_related("invoice")

    current_qty = get_current_expression()

    aggregates = qs.values("project_id").annotate(
        total_val=Sum(F("unit_price") * F("quantity")),
        current_val=Sum(F("unit_price") * current_qty),
        tax_val=Sum(F("unit_price") * F("quantity") * F("invoice__tax_percent") / 100),
        tax_current_val=Sum(
            F("unit_price") * current_qty * F("invoice__tax_percent") / 100
        ),
    )

    cache = {}
    for row in aggregates:
        pid = row["project_id"]
        cache[pid] = _to_price_estimate_strings(
            {
                "total": quantize_price(decimal.Decimal(str(row["total_val"] or 0))),
                "current": quantize_price(
                    decimal.Decimal(str(row["current_val"] or 0))
                ),
                "tax": quantize_price(decimal.Decimal(str(row["tax_val"] or 0))),
                "tax_current": quantize_price(
                    decimal.Decimal(str(row["tax_current_val"] or 0))
                ),
            }
        )

    # Fill in projects with no invoice items
    for pid in project_ids:
        if pid not in cache:
            cache[pid] = _to_price_estimate_strings(dict(_EMPTY_ESTIMATE))

    return cache


def bulk_fetch_project_billing_estimates(request, project_ids):
    """Bulk loader for ``ProjectListSerializer`` billing estimates."""
    if not request:
        return {}
    year, month = _parse_period_from_request(request)
    return _bulk_compute_project_estimates(project_ids, year, month)


def _bulk_scope_estimates(scope_model, group_field, scope_ids, year, month):
    """``NestedPriceEstimateSerializer``'s output for many scopes of one model,
    in two queries: the stored estimates and one ``GROUP BY`` of their invoice
    items. Only scopes that have a ``PriceEstimate`` are returned, as only
    those are rendered from one."""
    content_type = ContentType.objects.get_for_model(scope_model)
    stored_totals = dict(
        models.PriceEstimate.objects.filter(
            content_type=content_type, object_id__in=scope_ids
        ).values_list("object_id", "total")
    )
    if not stored_totals:
        return {}

    current_period = (utils.get_current_year(), utils.get_current_month())
    period = (year, month) if year and month else current_period
    # As NestedPriceEstimateSerializer: "current" and "tax_current" count
    # elapsed time only in the current month.
    current_quantity = (
        get_current_expression() if period == current_period else F("quantity")
    )
    tax_rate = F("invoice__tax_percent") / 100
    sums = {
        row[group_field]: row
        for row in invoices_models.InvoiceItem.objects.filter(
            utils.month_q(*period), **{f"{group_field}__in": list(stored_totals)}
        )
        .values(group_field)
        .annotate(
            total_sum=Sum(F("unit_price") * F("quantity")),
            current_sum=Sum(F("unit_price") * current_quantity),
            tax_sum=Sum(F("unit_price") * F("quantity") * tax_rate),
            tax_current_sum=Sum(F("unit_price") * current_quantity * tax_rate),
        )
    }

    def price(value):
        return quantize_price(decimal.Decimal(str(value or 0)))

    estimates = {}
    for scope_id, stored_total in stored_totals.items():
        row = sums.get(scope_id, {})
        estimates[scope_id] = {
            # Without a period, the stored total, as the serializer shows it.
            "total": price(row.get("total_sum") if year and month else stored_total),
            "current": price(row.get("current_sum")),
            "tax": price(row.get("tax_sum")),
            "tax_current": price(row.get("tax_current_sum")),
        }
    return estimates


def load_customer_price_estimates(customers, ctx):
    """The price estimate of each organization, as the user sees it: the
    organization's own estimate where they see all of its projects, the sum of
    the estimates of the projects they see otherwise."""
    customer_ids = [customer.pk for customer in customers]
    visibility = structure_serializers.customer_project_visibility(ctx, customer_ids)
    year, month = (
        _parse_period_from_request(ctx.request) if ctx.request else (None, None)
    )

    full = [cid for cid in customer_ids if visibility.get(cid, []) is None]
    restricted = {
        cid: visibility.get(cid) or []
        for cid in customer_ids
        if visibility.get(cid, []) is not None
    }

    estimates = {
        cid: _to_price_estimate_strings(estimate)
        for cid, estimate in _bulk_scope_estimates(
            structure_models.Customer, "invoice__customer_id", full, year, month
        ).items()
    }
    project_ids = [pid for pids in restricted.values() for pid in pids]
    by_project = (
        _bulk_scope_estimates(
            structure_models.Project, "project_id", project_ids, year, month
        )
        if project_ids
        else {}
    )
    for cid, pids in restricted.items():
        summed = dict.fromkeys(_EMPTY_ESTIMATE, decimal.Decimal(0))
        for pid in pids:
            for key, value in by_project.get(pid, {}).items():
                summed[key] += value
        estimates[cid] = _to_price_estimate_strings(summed)
    return estimates


# An organization's price estimate, shown on the organization.
CUSTOMER_PRICE_ESTIMATE = contributions.Contribution(
    key="billing.price_estimate",
    load=load_customer_price_estimates,
    fields={
        "billing_price_estimate": contributions.Projection(
            contributions.ValueField(schema=NestedPriceEstimateSerializer()),
            default=_to_price_estimate_strings(dict(_EMPTY_ESTIMATE)),
        )
    },
)


def get_project_estimated_cost_subquery():
    """Return a Subquery annotating each Project with its PriceEstimate.total."""
    ct = ContentType.objects.get_for_model(structure_models.Project)
    estimates = models.PriceEstimate.objects.filter(
        content_type=ct, object_id=OuterRef("pk")
    )
    return Subquery(estimates.values("total")[:1])


@extend_schema_field(NestedPriceEstimateSerializer)
def get_price_estimate(serializer, scope):
    # For cases when we want to get project estimates under project cost policies
    if isinstance(scope, policy_models.ProjectEstimatedCostPolicy):
        scope = _get_project(scope)

    # A project list loads its estimates per page (ProjectListSerializer).
    bulk_estimates = serializer.context.get("bulk_data", {}).get("billing_estimates")
    if bulk_estimates and scope.id in bulk_estimates:
        return bulk_estimates[scope.id]

    # Standard fallback: fetch single PriceEstimate from database
    try:
        estimate = models.PriceEstimate.objects.get(scope=scope)
    except models.PriceEstimate.DoesNotExist:
        return _to_price_estimate_strings(dict(_EMPTY_ESTIMATE))
    else:
        return _to_price_estimate_strings(
            NestedPriceEstimateSerializer(
                instance=estimate, context=serializer.context
            ).data
        )


def add_price_estimate(sender, fields, **kwargs):
    """Add a billing price estimate field to the serializer."""
    fields["billing_price_estimate"] = serializers.SerializerMethodField()
    setattr(sender, "get_billing_price_estimate", get_price_estimate)


@extend_schema_field(NestedPriceEstimateSerializer)
def get_resources_price_estimate(serializer, instance):
    resources = serializer.get_resources(instance)
    return utils.get_billing_price_estimate_for_resources(resources)


def add_resources_price_estimate(sender, fields, **kwargs):
    """Add a resource-scoped billing price estimate field to provider serializers."""
    fields["billing_price_estimate"] = serializers.SerializerMethodField()
    setattr(sender, "get_billing_price_estimate", get_resources_price_estimate)


def get_offering_resources(offering):
    """The offering's live resources, whose current invoice items its price
    estimate sums. The offering serializer is catalog's, which knows no
    resources, so billing finds them itself."""
    return resources_models.Resource.objects.filter(offering=offering).exclude(
        state=ResourceStates.TERMINATED
    )


@extend_schema_field(NestedPriceEstimateSerializer)
def get_offering_price_estimate(serializer, offering):
    return utils.get_billing_price_estimate_for_resources(
        get_offering_resources(offering)
    )


def add_offering_price_estimate(sender, fields, **kwargs):
    """Add the billing price estimate of an offering's live resources."""
    fields["billing_price_estimate"] = serializers.SerializerMethodField()
    setattr(sender, "get_billing_price_estimate", get_offering_price_estimate)


class FinancialReportSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
):
    class Meta:
        model = structure_models.Customer
        fields = (
            "name",
            "uuid",
            "abbreviation",
            "created",
            "accounting_start_date",
            "registration_code",
            "agreement_number",
            "billing_price_estimate",
        )

    # payment_profiles is invoices' contribution; see BillingConfig.ready().
    billing_price_estimate = serializers.SerializerMethodField()

    @extend_schema_field(NestedPriceEstimateSerializer)
    def get_billing_price_estimate(self, customer):
        request = self.context["request"]
        provider_uuid = request.query_params.get("provider_uuid")
        if provider_uuid:
            return utils.get_billing_price_estimate_for_provider(
                customer, provider_uuid
            )
        else:
            return get_price_estimate(self, customer)


class TotalCustomerCostSerializer(serializers.Serializer):
    total = serializers.FloatField(read_only=True)
    price = serializers.FloatField(read_only=True)
