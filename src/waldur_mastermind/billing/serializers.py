import decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import F, OuterRef, Subquery, Sum
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.structure import models as structure_models
from waldur_core.structure.permissions import _get_project
from waldur_mastermind.billing.utils import get_current_expression
from waldur_mastermind.common.mixins import PRICE_DECIMAL_PLACES, PRICE_MAX_DIGITS
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.serializers import (
    PaymentProfileSerializer,
    get_payment_profiles,
)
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


def bulk_fetch_customer_billing_estimates(visibility_map, customer_ids):
    """Bulk loader for ``CustomerListSerializer`` billing estimates."""
    customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
    project_ct = ContentType.objects.get_for_model(structure_models.Project)

    full_visibility_cids = [cid for cid, pids in visibility_map.items() if pids is None]
    restricted_visibility_map = {
        cid: pids for cid, pids in visibility_map.items() if pids is not None
    }

    all_restricted_pids = []
    for pids in restricted_visibility_map.values():
        all_restricted_pids.extend(pids)

    estimates_cache = {}

    # 1. Fetch customer-level estimates for full visibility
    if full_visibility_cids:
        customer_estimates = models.PriceEstimate.objects.filter(
            content_type=customer_ct, object_id__in=full_visibility_cids
        ).select_related("content_type")
        for est in customer_estimates:
            estimates_cache[est.object_id] = est

    # 2. Fetch project-level estimates for restricted visibility
    if all_restricted_pids:
        project_estimates = models.PriceEstimate.objects.filter(
            content_type=project_ct, object_id__in=all_restricted_pids
        ).select_related("content_type")

        # Group project estimates by customer
        project_to_customer = dict(
            structure_models.Project.available_objects.filter(
                id__in=all_restricted_pids
            ).values_list("id", "customer_id")
        )

        for est in project_estimates:
            cid = project_to_customer.get(est.object_id)
            if cid:
                if cid not in estimates_cache:
                    estimates_cache[cid] = []
                if isinstance(estimates_cache[cid], list):
                    estimates_cache[cid].append(est)

    return {"billing_estimates": estimates_cache}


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

    # 1. Check for pre-calculated data in the bulk context
    bulk_estimates = serializer.context.get("bulk_data", {}).get("billing_estimates")
    if bulk_estimates and scope.id in bulk_estimates:
        cached = bulk_estimates[scope.id]

        # Case A: Pre-computed dict (from Project bulk query)
        if isinstance(cached, dict):
            return cached

        # Case B: List of PriceEstimate objects (from Customer restricted visibility bulk aggregation)
        if isinstance(cached, list):
            result = {"total": 0.0, "current": 0.0, "tax": 0.0, "tax_current": 0.0}
            for proj_estimate in cached:
                data = NestedPriceEstimateSerializer(
                    instance=proj_estimate, context=serializer.context
                ).data
                result["total"] += float(data["total"])
                result["current"] += float(data["current"])
                result["tax"] += float(data["tax"])
                result["tax_current"] += float(data["tax_current"])
            return _to_price_estimate_strings(result)

        # Case C: Single PriceEstimate object (from Customer full visibility bulk fetch)
        if cached is not None:
            return _to_price_estimate_strings(
                NestedPriceEstimateSerializer(
                    instance=cached, context=serializer.context
                ).data
            )
        return _to_price_estimate_strings(dict(_EMPTY_ESTIMATE))

    # 2. Detail View / Fallback logic
    request = serializer.context.get("request")

    # Handle restricted visibility for Customers in detail view
    if (
        request
        and hasattr(request, "_user_has_full_visibility")
        and not request._user_has_full_visibility
        and hasattr(scope, "projects")
        # Check if user has no direct customer role
        and not structure_models.UserRole.objects.filter(
            user=request.user,
            is_active=True,
            content_type=ContentType.objects.get_for_model(structure_models.Customer),
            object_id=scope.id,
        ).exists()
    ):
        visible_project_ids = list(
            structure_models.Project.available_objects.filter(
                customer=scope,
                id__in=structure_models.managers.get_visible_projects(request.user),
            ).values_list("id", flat=True)
        )
        if not visible_project_ids:
            return _to_price_estimate_strings(dict(_EMPTY_ESTIMATE))

        project_estimates = models.PriceEstimate.objects.filter(
            content_type=ContentType.objects.get_for_model(structure_models.Project),
            object_id__in=visible_project_ids,
        )
        result = {"total": 0.0, "current": 0.0, "tax": 0.0, "tax_current": 0.0}
        for proj_estimate in project_estimates:
            data = NestedPriceEstimateSerializer(
                instance=proj_estimate, context=serializer.context
            ).data
            result["total"] += float(data["total"])
            result["current"] += float(data["current"])
            result["tax"] += float(data["tax"])
            result["tax_current"] += float(data["tax_current"])
        return _to_price_estimate_strings(result)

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


class FinancialReportSerializer(serializers.ModelSerializer):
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
            "payment_profiles",
            "billing_price_estimate",
        )

    payment_profiles = serializers.SerializerMethodField()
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

    @extend_schema_field(PaymentProfileSerializer(many=True))
    def get_payment_profiles(self, customer):
        return get_payment_profiles(self, customer)


class TotalCustomerCostSerializer(serializers.Serializer):
    total = serializers.FloatField(read_only=True)
    price = serializers.FloatField(read_only=True)
