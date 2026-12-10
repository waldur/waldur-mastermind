import django_filters

from waldur_core.core import filters as core_filters
from waldur_core.structure import filters as structure_filters
from waldur_mastermind.marketplace.filter_mixins import OfferingFilterMixin
from waldur_mastermind.marketplace.site_agent import models as site_agent_models


class IntegrationStatusFilter(OfferingFilterMixin, django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=["last_request_timestamp"])
    agent_type = django_filters.CharFilter(field_name="agent_type", label="Agent type")
    status = core_filters.MappedMultipleChoiceFilter(
        site_agent_models.IntegrationStatus.States.CHOICES,
        label="Integration status",
        distinct=False,
    )
    customer_uuid = django_filters.CharFilter(
        field_name="offering__customer__uuid", label="Customer UUID"
    )

    class Meta:
        model = site_agent_models.IntegrationStatus
        fields = []


class BackendResourceFilter(
    core_filters.CreatedModifiedFilter,
    structure_filters.NameFilterSet,
    django_filters.FilterSet,
):
    o = django_filters.OrderingFilter(fields=("created",))
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    backend_id = django_filters.CharFilter(
        field_name="backend_id", lookup_expr="exact", label="Backend ID"
    )

    class Meta:
        model = site_agent_models.BackendResource
        fields = []


class BackendResourceRequestFilter(
    core_filters.CreatedModifiedFilter,
    django_filters.FilterSet,
):
    o = django_filters.OrderingFilter(fields=("created",))
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    started = django_filters.DateTimeFilter(lookup_expr="gte", label="Created after")
    finished = django_filters.DateTimeFilter(lookup_expr="gte", label="Modified after")
    state = core_filters.MappedMultipleChoiceFilter(
        site_agent_models.BackendResourceRequest.States.CHOICES,
        label="Backend resource request state",
        distinct=False,
    )

    class Meta:
        models = site_agent_models.BackendResourceRequest
        fields = []
