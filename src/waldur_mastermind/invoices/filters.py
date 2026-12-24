import django_filters
from django.db import models as django_models
from django_filters.widgets import BooleanWidget
from rest_framework import filters
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.pat_filtering import combine_or, ids_q
from waldur_mastermind.invoices.enums import PaymentTypes
from waldur_mastermind.marketplace.managers import (
    get_connected_provider_customers_by_permission,
)

from . import models


class InvoiceFilter(django_filters.FilterSet):
    customer = core_filters.URLFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    state = django_filters.MultipleChoiceFilter(
        choices=models.Invoice.States.choices, distinct=False
    )
    start_date = django_filters.DateFilter(field_name="created", lookup_expr="gt")
    end_date = django_filters.DateFilter(field_name="created", lookup_expr="lt")
    o = django_filters.OrderingFilter(fields=("created", "year", "month"))

    class Meta:
        model = models.Invoice
        fields = ["created", "year", "month"]


class InvoiceItemFilter(django_filters.FilterSet):
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail", field_name="resource__uuid"
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="resource__offering__uuid",
    )
    year = django_filters.NumberFilter(field_name="invoice__year")
    month = django_filters.NumberFilter(field_name="invoice__month")
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="project__customer__uuid"
    )
    credit_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-credit-detail", field_name="credit__uuid"
    )
    start_year = django_filters.NumberFilter(
        field_name="start__year", lookup_expr="exact", label="Start year"
    )
    start_month = django_filters.NumberFilter(
        field_name="start__month", lookup_expr="exact", label="Start month"
    )

    class Meta:
        model = models.InvoiceItem
        fields = [
            "resource_uuid",
            "offering_uuid",
            "year",
            "month",
            "project_uuid",
            "customer_uuid",
            "credit_uuid",
            "start_year",
            "start_month",
        ]


class PaymentProfileFilter(django_filters.FilterSet):
    organization = core_filters.URLFilter(
        view_name="customer-detail", field_name="organization__uuid"
    )
    organization_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="organization__uuid"
    )
    payment_type = django_filters.MultipleChoiceFilter(
        choices=PaymentTypes.choices, distinct=False
    )
    o = django_filters.OrderingFilter(fields=("name", "payment_type", "is_active"))
    is_active = django_filters.BooleanFilter(widget=BooleanWidget)

    class Meta:
        model = models.PaymentProfile
        fields = []


class PaymentProfileFilterBackend(filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        if request.user.is_staff or request.user.is_support:
            return queryset

        return queryset.filter(is_active=True)


class PaymentFilter(django_filters.FilterSet):
    profile = core_filters.URLFilter(
        view_name="payment-profile-detail", field_name="profile__uuid"
    )
    profile_uuid = core_filters.RelatedUUIDFilter(
        view_name="payment-profile-detail", field_name="profile__uuid"
    )

    class Meta:
        model = models.Payment
        fields = ["date_of_payment"]


def pat_filter_customer_credits(ids):
    """The credits a personal access token's bindings reach: those of the
    organizations it is bound to. The credit is the organization's money, so
    a binding to one of its projects or offerings does not reach it.
    """
    customer_ids = ids.get("customer")
    if not customer_ids:
        return None
    return django_models.Q(customer_id__in=customer_ids)


def pat_filter_project_credits(ids):
    """The allocations a personal access token's bindings reach: those of the
    organizations it is bound to, and those of the projects it is bound to,
    whose roles read their own allocation.
    """
    return combine_or(
        ids_q("project__customer_id", ids.get("customer")),
        ids_q("project_id", ids.get("project")),
    )


def pat_filter_credit_transactions(ids):
    """The ledger rows a personal access token's bindings reach. A row of the
    organization credit is reached from the organization only, as the credit
    itself is. A row of an allocation is reached from its organization or its
    project. A row of a deleted allocation has neither and is reached from no
    binding: only staff list it.
    """
    customer_ids = ids.get("customer")
    return combine_or(
        ids_q("credit__customer_id", customer_ids),
        ids_q("project_credit__project__customer_id", customer_ids),
        ids_q("project_credit__project_id", ids.get("project")),
    )


class CustomerCreditFilter(django_filters.FilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    customer_name = django_filters.CharFilter(
        field_name="customer__name", lookup_expr="icontains"
    )
    customer_slug = django_filters.CharFilter(
        field_name="customer__slug", lookup_expr="exact"
    )
    query = django_filters.CharFilter(method="filter_query")

    def filter_query(self, queryset, name, value):
        if not value:
            return queryset

        return queryset.filter(
            django_models.Q(customer__name__icontains=value)
            | django_models.Q(customer__slug__icontains=value)
            | django_models.Q(customer__uuid__icontains=value)
        )

    o = django_filters.OrderingFilter(
        fields=(
            ("customer__name", "customer_name"),
            ("value", "value"),
            ("end_date", "end_date"),
            ("expected_consumption", "expected_consumption"),
        ),
    )

    class Meta:
        model = models.CustomerCredit
        fields = []


class CustomerAffiliateFilter(django_filters.FilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    customer_name = django_filters.CharFilter(
        field_name="customer__name", lookup_expr="icontains"
    )
    affiliate_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="affiliate__uuid"
    )
    affiliate_name = django_filters.CharFilter(
        field_name="affiliate__name", lookup_expr="icontains"
    )
    is_active = django_filters.BooleanFilter(widget=BooleanWidget)

    o = django_filters.OrderingFilter(
        fields=(
            ("customer__name", "customer_name"),
            ("affiliate__name", "affiliate_name"),
            ("created", "created"),
        ),
    )

    class Meta:
        model = models.CustomerAffiliate
        fields = []


class CreditTransactionFilter(django_filters.FilterSet):
    credit_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-credit-detail", field_name="credit__uuid"
    )
    # A row moves either the organization balance or a project allocation, so
    # scoping to an organization has to reach it either way.
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_customer_uuid"
    )
    project_credit_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-credit-detail", field_name="project_credit__uuid"
    )
    # Against the denormalised column, not the allocation, so a project's
    # drawdown stays queryable after the allocation is deleted.
    project_uuid = django_filters.CharFilter(field_name="project_uuid")
    transaction_type = django_filters.CharFilter()
    channel = django_filters.MultipleChoiceFilter(
        choices=models.CreditTransaction.Channels.choices, distinct=False
    )
    external_reference = django_filters.CharFilter()
    billing_period = django_filters.DateFilter()
    billing_period_after = django_filters.DateFilter(
        field_name="billing_period", lookup_expr="gte"
    )
    billing_period_before = django_filters.DateFilter(
        field_name="billing_period", lookup_expr="lte"
    )

    o = django_filters.OrderingFilter(
        fields=(("created", "created"), ("billing_period", "billing_period"))
    )

    def filter_customer_uuid(self, queryset, name, value):
        return queryset.filter(
            django_models.Q(credit__customer__uuid=value)
            | django_models.Q(project_credit__project__customer__uuid=value)
        )

    class Meta:
        model = models.CreditTransaction
        fields = []


class ProjectCreditFilter(django_filters.FilterSet):
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid"
    )
    project_name = django_filters.CharFilter(
        field_name="project__name", lookup_expr="icontains"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="project__customer__uuid"
    )
    customer_name = django_filters.CharFilter(
        field_name="project__customer__name", lookup_expr="icontains"
    )
    customer_slug = django_filters.CharFilter(
        field_name="project__customer__slug", lookup_expr="exact"
    )
    query = django_filters.CharFilter(method="filter_query")

    def filter_query(self, queryset, name, value):
        if not value:
            return queryset

        return queryset.filter(
            django_models.Q(project__name__icontains=value)
            | django_models.Q(project__uuid__icontains=value)
            | django_models.Q(project__customer__name__icontains=value)
            | django_models.Q(project__customer__slug__icontains=value)
            | django_models.Q(project__customer__uuid__icontains=value)
        )

    o = django_filters.OrderingFilter(
        fields=(
            ("project__name", "project_name"),
            ("value", "value"),
            ("end_date", "end_date"),
            ("expected_consumption", "expected_consumption"),
        ),
    )

    class Meta:
        model = models.ProjectCredit
        fields = []


class MarketplaceInvoiceItemsFilterBackend(BaseFilterBackend):
    """Invoice items of resources of offerings of organizations where the caller
    holds SERVICE_PROVIDER.GET_REVENUE, on the organization, on its service
    provider or site-wide. Staff see all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user

        if user.is_staff:
            return queryset

        # Invoice items of the provider's offerings are its revenue.
        customer_ids = get_connected_provider_customers_by_permission(
            user, PermissionEnum.GET_SERVICE_PROVIDER_REVENUE
        )

        return queryset.filter(resource__offering__customer_id__in=customer_ids)


class MarketplaceInvoiceItemsFilter(django_filters.FilterSet):
    o = django_filters.OrderingFilter(
        fields=(
            ("unit_price", "unit_price"),
            ("resource__offering__name", "resource_offering_name"),
            ("invoice__customer__name", "invoice_customer_name"),
            ("project__name", "project_name"),
        )
    )

    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="invoice__customer__uuid",
        label="Customer UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="resource__offering__uuid",
        label="Offering UUID",
    )
    invoice_month = django_filters.NumberFilter(
        field_name="invoice__month", label="Invoice month"
    )
    invoice_year = django_filters.NumberFilter(
        field_name="invoice__year", label="Invoice year"
    )

    class Meta:
        model = models.InvoiceItem
        fields = [
            "customer_uuid",
            "project_uuid",
            "offering_uuid",
            "invoice_month",
            "invoice_year",
        ]
