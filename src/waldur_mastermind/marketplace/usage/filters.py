import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Q,
)
from django.urls import resolve
from rest_framework import exceptions as rf_exceptions
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.core import utils as core_utils
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    filter_queryset_for_user,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    MissingUsagePolicies,
)
from waldur_mastermind.marketplace.filter_mixins import OfferingTypeCharFilter
from waldur_mastermind.marketplace.managers import OfferingQuerySet
from waldur_mastermind.marketplace.usage import models as usage_models


class ProviderOfferingPlanFilterBackend(BaseFilterBackend):
    # Read by waldur_core.core.access: the docstring says what lists show, as
    # filter_for_user's own description of the offerings whose plans these are.
    __doc__ = (
        "Plans of the offerings that provider offerings show the caller: "
        + OfferingQuerySet.USER_VISIBILITY
    )
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        offerings = catalog_models.Offering.objects.all().filter_for_user(request.user)
        return queryset.filter(offering__in=offerings)


class ComponentUsageMonthlyFilter(django_filters.FilterSet):
    billing_period = django_filters.DateFilter(
        field_name="billing_period", input_formats=["%Y-%m"]
    )
    start = django_filters.DateFilter(
        field_name="billing_period", lookup_expr="gte", input_formats=["%Y-%m"]
    )
    end = django_filters.DateFilter(
        field_name="billing_period", lookup_expr="lte", input_formats=["%Y-%m"]
    )
    component_type = django_filters.CharFilter(field_name="component__type")
    billing_type = django_filters.CharFilter(field_name="component__billing_type")
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="component__offering__uuid",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="component__offering__customer__uuid",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="component__offering__project__uuid",
    )
    offering_type = OfferingTypeCharFilter(field_name="component__offering__type")

    class Meta:
        model = usage_models.ComponentUsageMonthly
        fields = []


class CategoryComponentUsageScopeFilterBackend(core_filters.GenericKeyFilterBackend):
    def get_related_models(self):
        return [structure_models.Project, structure_models.Customer]

    def get_field_name(self):
        return "scope"

    def filter_queryset(self, request, queryset, view):
        # The scope is looked up among what the caller may see. One they
        # cannot see and one that does not exist leave nothing to show, alike,
        # so that the answer does not tell them apart; a URL that is not a
        # scope at all is still an error.
        try:
            return super().filter_queryset(request, queryset, view)
        except rf_exceptions.ValidationError:
            if self._names_a_scope_model(request):
                return queryset.none()
            raise

    def _names_a_scope_model(self, request):
        try:
            match = resolve(core_utils.clear_url(self.get_field_value(request)))
            model = core_utils.get_model_from_resolve_match(match)
        except Exception:
            return False
        return model in self.get_related_models()


class CategoryComponentUsageVisibilityFilterBackend(BaseFilterBackend):
    """Usage of organizations and projects the caller's roles reach, as the
    organization and project lists show them. Staff and support see all.
    """

    # Read by waldur_core.core.access: the first paragraph of the docstring
    # says what lists and retrieves show.
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if user.is_staff or user.is_support:
            return queryset

        customers = filter_queryset_for_user(
            structure_models.Customer.objects.all(), user
        )
        projects = filter_queryset_for_user(
            structure_models.Project.objects.all(), user
        )
        return queryset.filter(
            Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Customer
                ),
                object_id__in=customers.values("id"),
            )
            | Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Project
                ),
                object_id__in=projects.values("id"),
            )
        )


class CategoryComponentUsageFilter(django_filters.FilterSet):
    class Meta:
        model = usage_models.CategoryComponentUsage
        fields = []

    date_before = django_filters.DateFilter(
        field_name="date", lookup_expr="lte", label="Date before or equal to"
    )
    date_after = django_filters.DateFilter(
        field_name="date", lookup_expr="gte", label="Date after or equal to"
    )


class ComponentUsageFilter(django_filters.FilterSet):
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource URL",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="resource__offering__uuid",
        label="Offering UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="resource__project__uuid",
        label="Project UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="resource__project__customer__uuid",
        label="Customer UUID",
    )
    date_before = django_filters.DateFilter(
        field_name="date__date", lookup_expr="lte", label="Date before or equal to"
    )
    date_after = django_filters.DateFilter(
        field_name="date__date", lookup_expr="gte", label="Date after or equal to"
    )
    billing_period_year = django_filters.NumberFilter(
        field_name="billing_period__year", label="Billing period year"
    )
    billing_period_month = django_filters.NumberFilter(
        field_name="billing_period__month", label="Billing period month"
    )
    type = django_filters.CharFilter(
        field_name="component__type", label="Component type"
    )
    missing_usage_policy = django_filters.MultipleChoiceFilter(
        choices=MissingUsagePolicies.CHOICES,
        label="Missing usage policy",
        distinct=False,
    )

    o = django_filters.OrderingFilter(
        fields=(
            "billing_period",
            "usage",
            "missing_usage_policy",
        )
    )

    class Meta:
        model = usage_models.ComponentUsage
        fields = ["billing_period"]


class ComponentUserUsageFilter(django_filters.FilterSet):
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="component_usage__resource__uuid",
        label="Resource URL",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="component_usage__resource__uuid",
        label="Resource UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="component_usage__resource__offering__uuid",
        label="Offering UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="component_usage__resource__project__uuid",
        label="Project UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="component_usage__resource__project__customer__uuid",
        label="Customer UUID",
    )
    date_before = django_filters.DateFilter(
        field_name="component_usage__date__date",
        lookup_expr="lte",
        label="Date before or equal .google/docsto",
    )
    date_after = django_filters.DateFilter(
        field_name="component_usage__date__date",
        lookup_expr="gte",
        label="Date after or equal to",
    )
    username = django_filters.CharFilter(
        field_name="username", lookup_expr="icontains", label="Username contains"
    )
    billing_period_year = django_filters.NumberFilter(
        field_name="component_usage__billing_period__year", label="Billing period year"
    )
    billing_period_month = django_filters.NumberFilter(
        field_name="component_usage__billing_period__month",
        label="Billing period month",
    )
    type = django_filters.CharFilter(
        field_name="component_usage__component__type", label="Component type"
    )

    o = django_filters.OrderingFilter(
        fields=("component_usage__billing_period", "usage", "username")
    )

    class Meta:
        model = usage_models.ComponentUserUsage
        fields = ["component_usage__billing_period"]


class ComponentUserUsageLimitFilter(django_filters.FilterSet):
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource URL",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="resource__offering__uuid",
        label="Offering UUID",
    )
    component_type = django_filters.CharFilter(
        field_name="component__type", label="Component type"
    )
    username = django_filters.CharFilter(field_name="user__username", label="Username")

    class Meta:
        model = usage_models.ComponentUserUsageLimit
        fields = []
