import django_filters

from waldur_core.core import filters as core_filters

from .. import enums, models


class DROperationFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )
    state = django_filters.MultipleChoiceFilter(choices=enums.DRStates.CHOICES)
    operation = django_filters.MultipleChoiceFilter(choices=enums.DROperations.CHOICES)
    executor = django_filters.ChoiceFilter(choices=enums.DRExecutors.CHOICES)

    class Meta:
        model = models.DROperation
        fields = []


class DRPackageFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )

    class Meta:
        model = models.DRPackage
        fields = []


class CustomerSettingFilter(django_filters.FilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    name = django_filters.CharFilter(lookup_expr="icontains")
