import django_filters
from django.db.models import Q

from waldur_core.core import filters as core_filters
from waldur_core.core.utils import normalize_unicode

from . import models


class FeedbackSurveyFilterSet(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")

    o = core_filters.ExtendedOrderingFilter(
        fields=(
            ("name", "name"),
            ("starts_at", "starts_at"),
            ("ends_at", "ends_at"),
        )
    )

    class Meta:
        model = models.FeedbackSurvey
        fields = ()


class FeedbackRequestFilterSet(django_filters.FilterSet):
    survey_uuid = core_filters.RelatedUUIDFilter(
        view_name="feedbacksurvey-detail", field_name="survey__uuid"
    )
    state = django_filters.MultipleChoiceFilter(
        choices=models.FeedbackRequest.States.CHOICES, distinct=False
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_customer"
    )
    answered_after = django_filters.DateFilter(
        field_name="answered_at", lookup_expr="date__gte"
    )
    answered_before = django_filters.DateFilter(
        field_name="answered_at", lookup_expr="date__lte"
    )

    o = core_filters.ExtendedOrderingFilter(
        fields=(
            ("created", "created"),
            ("answered_at", "answered_at"),
            ("prompt_count", "prompt_count"),
            ("state", "state"),
        )
    )

    class Meta:
        model = models.FeedbackRequest
        fields = ()

    def filter_customer(self, queryset, name, value):
        return queryset.filter(organization_uuids__contains=[value.hex])


class FeedbackCollectorFilterSet(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    is_active = django_filters.BooleanFilter()

    o = core_filters.ExtendedOrderingFilter(
        fields=(("name", "name"), ("priority", "priority"), ("created", "created"))
    )

    class Meta:
        model = models.FeedbackCollector
        fields = ()


class FeedbackReportFilterSet(django_filters.FilterSet):
    query = django_filters.CharFilter(method="filter_query")
    state = django_filters.MultipleChoiceFilter(
        choices=models.FeedbackReport.States.CHOICES, distinct=False
    )
    sentiment = django_filters.MultipleChoiceFilter(
        choices=models.FeedbackReport.Sentiments.CHOICES, distinct=False
    )
    collector_uuid = core_filters.RelatedUUIDFilter(
        view_name="feedbackcollector-detail", field_name="collector__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_customer"
    )
    assignee_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="assignee__uuid"
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    tag = django_filters.CharFilter(method="filter_tag")
    route_name = django_filters.CharFilter(field_name="context__route_name")
    micro_app = django_filters.CharFilter(field_name="context__micro_app")
    created_after = django_filters.DateFilter(
        field_name="created", lookup_expr="date__gte"
    )
    created_before = django_filters.DateFilter(
        field_name="created", lookup_expr="date__lte"
    )
    has_screenshot = django_filters.BooleanFilter(method="filter_has_screenshot")
    duplicate_of_uuid = core_filters.RelatedUUIDInFilter(
        view_name="feedbackreport-detail", field_name="duplicate_of__uuid"
    )

    o = core_filters.ExtendedOrderingFilter(
        fields=(("created", "created"), ("state", "state"))
    )

    class Meta:
        model = models.FeedbackReport
        fields = ()

    # Authors don't see these fields, so they may not filter by them either.
    STAFF_ONLY_FILTERS = ("assignee_uuid", "tag", "duplicate_of_uuid")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = getattr(self.request, "user", None)
        if not (user and (user.is_staff or user.is_support)):
            for name in self.STAFF_ONLY_FILTERS:
                self.filters.pop(name, None)

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(comment__icontains=value)
            # full_name is a property; query_field holds it without accents.
            | Q(user__query_field__icontains=normalize_unicode(value))
            | Q(user__email__icontains=value)
        )

    def filter_customer(self, queryset, name, value):
        return queryset.filter(organization_uuids__contains=[value.hex])

    def filter_tag(self, queryset, name, value):
        return queryset.filter(tags__contains=[value])

    def filter_has_screenshot(self, queryset, name, value):
        empty = Q(screenshot="") | Q(screenshot__isnull=True)
        return queryset.exclude(empty) if value else queryset.filter(empty)
