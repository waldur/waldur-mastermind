from django.contrib.contenttypes.models import ContentType
from django.db.models import Case, FloatField, OuterRef, Subquery, Value, When
from drf_spectacular.plumbing import build_parameter_type
from drf_spectacular.utils import OpenApiParameter
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import filter_contributions
from waldur_core.core.utils import get_ordering, order_with_nulls
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import get_read_only_only_project_ids
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices import utils as invoice_utils

from . import models


def annotate_project_estimated_cost(queryset, ctx: filter_contributions.FilterContext):
    """Annotate each Project with its PriceEstimate.total for ordering.

    Projects read through a read-only grant hide their cost, so they sort as if
    they had none rather than revealing how they rank.
    """
    ct = ContentType.objects.get_for_model(structure_models.Project)
    estimates = models.PriceEstimate.objects.filter(
        content_type=ct, object_id=OuterRef("pk")
    )
    estimated_cost = Subquery(estimates.values("total")[:1])
    hidden = (
        get_read_only_only_project_ids(ctx.user)
        if ctx.user is not None
        and structure_filters.is_read_only_project_action(ctx.view)
        else set()
    )
    if hidden:
        estimated_cost = Case(
            When(pk__in=hidden, then=Value(None)),
            default=estimated_cost,
            output_field=FloatField(),
        )
    return queryset.annotate(estimated_cost=estimated_cost)


PROJECT_ESTIMATED_COST_ORDERING = filter_contributions.FilterContribution(
    key="billing.estimated_cost",
    orderings={
        "estimated_cost": filter_contributions.OrderContribution(
            annotate=annotate_project_estimated_cost,
            null_order="smallest",
            label="Estimated cost",
        ),
    },
)


class CustomerEstimatedCostFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        order_by = get_ordering(request)
        if order_by not in ("estimated_cost", "-estimated_cost"):
            return queryset

        ct = ContentType.objects.get_for_model(structure_models.Customer)
        estimates = models.PriceEstimate.objects.filter(
            content_type=ct, object_id=OuterRef("pk")
        )
        queryset = queryset.annotate(
            estimated_cost=Subquery(estimates.values("total")[:1])
        )
        return order_with_nulls(queryset, order_by)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="o",
                schema={
                    "type": "string",
                    "enum": ["estimated_cost", "-estimated_cost"],
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Ordering. Sort by estimated cost.",
            )
        ]


class CustomerTotalCostFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        order_by = get_ordering(request)
        if order_by not in ("total_cost", "-total_cost"):
            return queryset

        year, month = invoice_utils.parse_period(request.query_params)
        invoices = invoice_models.Invoice.objects.filter(
            year=year, month=month, customer=OuterRef("pk")
        )
        queryset = queryset.annotate(
            total_cost=Subquery(invoices.values("total_cost")[:1])
        )
        return order_with_nulls(queryset, order_by)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="o",
                schema={
                    "type": "string",
                    "enum": ["total_cost", "-total_cost"],
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Ordering. Sort by total cost.",
            ),
            build_parameter_type(
                name="year",
                schema={"type": "integer"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by year.",
            ),
            build_parameter_type(
                name="month",
                schema={"type": "integer"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by month.",
            ),
        ]
