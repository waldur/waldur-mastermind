import django_filters

from waldur_core.core import filters as core_filters

from .. import enums, models


class DROperationFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )
    state = django_filters.MultipleChoiceFilter(
        choices=enums.DRStates.CHOICES, distinct=False
    )
    operation = django_filters.MultipleChoiceFilter(
        choices=enums.DROperations.CHOICES, distinct=False
    )

    class Meta:
        model = models.DROperation
        fields = []


class DRPackageFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )

    class Meta:
        model = models.DRPackage
        fields = []


class CustomerSettingFilter(django_filters.FilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    name = django_filters.CharFilter(lookup_expr="icontains")


class DRValidationRunFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="environment__customer__uuid"
    )
    verdict = django_filters.MultipleChoiceFilter(
        choices=enums.DRValidationVerdicts.CHOICES, distinct=False
    )
    finished_after = django_filters.IsoDateTimeFilter(
        field_name="finished_at", lookup_expr="gte"
    )
    finished_before = django_filters.IsoDateTimeFilter(
        field_name="finished_at", lookup_expr="lte"
    )

    class Meta:
        model = models.DRValidationRun
        fields = []


class DRStatusLinkFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )

    class Meta:
        model = models.DRStatusLink
        fields = []


class DRGateFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail",
        field_name="policy__environment__uuid",
    )
    kind = django_filters.MultipleChoiceFilter(
        choices=enums.DRGateKinds.CHOICES, distinct=False
    )
    operation = django_filters.MultipleChoiceFilter(
        choices=enums.DRGateOperations.CHOICES, distinct=False
    )

    class Meta:
        model = models.DRGate
        fields = []
