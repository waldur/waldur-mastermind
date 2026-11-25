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


class DRValidationRunFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="infosystem__customer__uuid"
    )
    verdict = django_filters.MultipleChoiceFilter(
        choices=enums.DRValidationVerdicts.CHOICES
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
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )

    class Meta:
        model = models.DRStatusLink
        fields = []


class DRGateFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="policy__infosystem__uuid"
    )
    kind = django_filters.MultipleChoiceFilter(choices=enums.DRGateKinds.CHOICES)
    operation = django_filters.MultipleChoiceFilter(
        choices=enums.DRGateOperations.CHOICES
    )

    class Meta:
        model = models.DRGate
        fields = []
