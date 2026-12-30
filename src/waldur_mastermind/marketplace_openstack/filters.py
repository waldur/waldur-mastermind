import django_filters

from waldur_core.core import filters as core_filters
from waldur_mastermind.marketplace_openstack import models


class ServerComponentUsageFilter(django_filters.FilterSet):
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="component_usage__resource__uuid",
        label="Resource UUID",
    )
    plan_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-plan-detail",
        field_name="component_usage__plan_period__plan__uuid",
        label="Plan UUID",
    )
    component_type = django_filters.CharFilter(
        field_name="component_usage__component__type", label="Component type"
    )
    billing_period_year = core_filters.YearFilter(
        field_name="component_usage__billing_period__year", label="Billing period year"
    )
    billing_period_month = django_filters.NumberFilter(
        field_name="component_usage__billing_period__month",
        label="Billing period month",
    )

    class Meta:
        model = models.ServerComponentUsage
        fields = []
