import django_filters
from django import forms
from django.contrib.contenttypes.models import ContentType
from django.db.models import Case, FloatField, OuterRef, Subquery, Value, When
from drf_spectacular.utils import extend_schema_field

from waldur_core.core import filter_contributions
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


def annotate_customer_estimated_cost(queryset, ctx: filter_contributions.FilterContext):
    """Annotate each Customer with its PriceEstimate.total for ordering."""
    ct = ContentType.objects.get_for_model(structure_models.Customer)
    estimates = models.PriceEstimate.objects.filter(
        content_type=ct, object_id=OuterRef("pk")
    )
    return queryset.annotate(estimated_cost=Subquery(estimates.values("total")[:1]))


def annotate_customer_total_cost(queryset, ctx: filter_contributions.FilterContext):
    """Annotate each Customer with its invoice total_cost for the requested period."""
    params = (
        ctx.request.query_params
        if ctx.request is not None
        else (ctx.filterset.data if ctx.filterset is not None else {})
    )
    year, month = invoice_utils.parse_period(params)
    invoices = invoice_models.Invoice.objects.filter(
        year=year, month=month, customer=OuterRef("pk")
    )
    return queryset.annotate(total_cost=Subquery(invoices.values("total_cost")[:1]))


class _IntegerFilter(django_filters.NumberFilter):
    # NumberFilter stubs narrow field_class to type[DecimalField], but
    # django-filter allows overriding field_class with any compatible form Field.
    field_class = forms.IntegerField  # ty: ignore[invalid-assignment]


class FinancialReportFilter(structure_filters.CustomerFilter):
    year = _IntegerFilter(
        method="filter_noop",
        label="Filter by year.",
    )
    month = _IntegerFilter(
        method="filter_noop",
        label="Filter by month.",
    )
    o = filter_contributions.AnnotatedOrderingFilter(
        fields=(
            "abbreviation",
            "accounting_start_date",
            "agreement_number",
            "created",
            "name",
            "native_name",
            "registration_code",
        ),
        orderings={
            "estimated_cost": filter_contributions.OrderContribution(
                annotate=annotate_customer_estimated_cost,
                null_order="smallest",
                label="Estimated cost",
            ),
            "total_cost": filter_contributions.OrderContribution(
                annotate=annotate_customer_total_cost,
                null_order="smallest",
                label="Total cost",
            ),
        },
    )

    @extend_schema_field(int)
    def filter_noop(self, queryset, name, value):
        # Period parameters are read by FinancialReportSerializer and
        # annotate_customer_total_cost from request.query_params.
        return queryset
