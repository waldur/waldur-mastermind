import django_filters

from waldur_core.core import filters as core_filters

from . import models


class ResourceProjectFilter(django_filters.FilterSet):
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
    name = django_filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = models.ResourceProject
        fields = []
