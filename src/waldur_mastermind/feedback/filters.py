import django_filters
from django.contrib.postgres.fields import ArrayField
from django.db.models import BigIntegerField, F, Func, Q, TextField, Value
from django.db.models.functions import Cast
from django_filters.constants import EMPTY_VALUES
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field

from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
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
        choices=models.FeedbackRequest.States.choices, distinct=False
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


# "8.1.10" -> [8, 1, 10]; anything not starting with a number gives NULL.
BACKEND_VERSION_KEY = Cast(
    Func(
        Func(
            F("backend_version"),
            Value(r"^\d{1,9}(?:\.\d{1,9})*"),
            function="substring",
            output_field=TextField(),
        ),
        Value("."),
        function="string_to_array",
        output_field=ArrayField(TextField()),
    ),
    ArrayField(BigIntegerField()),
)


class FeedbackReportOrderingFilter(core_filters.ExtendedOrderingFilter):
    """Orders versions by number, with the ones that don't parse last.

    Many rows share a sentiment, page or version, so ties are broken as the
    default ordering does, which keeps pages stable.
    """

    VERSION_KEYS = {"backend_version": BACKEND_VERSION_KEY}
    TIE_BREAKER = ("-created", "id")

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs
        ordering = []
        for param in value:
            descending = param.startswith("-")
            key = self.VERSION_KEYS.get(param.lstrip("-"))
            if key is None:
                ordering += self.get_ordering_value(param)
                continue
            alias = param.lstrip("-") + "_key"
            qs = qs.alias(**{alias: key})
            ordering.append(
                F(alias).desc(nulls_last=True)
                if descending
                else F(alias).asc(nulls_last=True)
            )
        return qs.order_by(*ordering, *self.TIE_BREAKER)


@extend_schema_field(OpenApiTypes.STR)
class ContextValuesFilter(core_filters.LooseMultipleChoiceFilter):
    """Any of the given values of a key in the report's context."""


class FeedbackReportFilterSet(django_filters.FilterSet):
    query = django_filters.CharFilter(method="filter_query")
    state = django_filters.MultipleChoiceFilter(
        choices=models.FeedbackReport.States.choices, distinct=False
    )
    sentiment = django_filters.MultipleChoiceFilter(
        choices=models.FeedbackReport.Sentiments.choices, distinct=False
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
    route_name = ContextValuesFilter(field_name="context__route_name", distinct=False)
    backend_version = core_filters.LooseMultipleChoiceFilter(distinct=False)
    frontend_version = ContextValuesFilter(
        field_name="context__frontend_version", distinct=False
    )
    micro_app = django_filters.CharFilter(field_name="context__micro_app")
    created_after = django_filters.DateFilter(
        field_name="created", lookup_expr="date__gte"
    )
    created_before = django_filters.DateFilter(
        field_name="created", lookup_expr="date__lte"
    )
    has_screenshot = django_filters.BooleanFilter(method="filter_has_screenshot")
    screenshot_shareable = django_filters.BooleanFilter()
    duplicate_of_uuid = core_filters.RelatedUUIDInFilter(
        view_name="feedbackreport-detail", field_name="duplicate_of__uuid"
    )
    backend_id = django_filters.CharFilter()
    has_backend_id = django_filters.BooleanFilter(method="filter_has_backend_id")

    o = FeedbackReportOrderingFilter(
        fields=(
            ("created", "created"),
            ("state", "state"),
            ("sentiment", "sentiment"),
            ("collector__name", "collector_name"),
            (("user__first_name", "user__last_name"), "user_full_name"),
            (("assignee__first_name", "assignee__last_name"), "assignee_full_name"),
            ("context__route_name", "route_name"),
            ("backend_version", "backend_version"),
            ("closed_at", "closed_at"),
            ("backend_id", "backend_id"),
        )
    )

    class Meta:
        model = models.FeedbackReport
        fields = ()

    # Authors don't see these fields, so they may not filter by them either.
    STAFF_ONLY_FILTERS = (
        "assignee_uuid",
        "tag",
        "duplicate_of_uuid",
        "backend_version",
        "screenshot_shareable",
        "backend_id",
        "has_backend_id",
    )
    # Nor sort by them: the order would reveal them.
    STAFF_ONLY_ORDERING = ("assignee_full_name", "backend_version", "backend_id")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = getattr(self.request, "user", None)
        if not (user and (user.is_staff or user.is_support)):
            for name in self.STAFF_ONLY_FILTERS:
                self.filters.pop(name, None)
            self.hide_ordering(self.STAFF_ONLY_ORDERING)

    def hide_ordering(self, keys):
        ordering = self.filters["o"]
        hidden = set(keys) | {"-" + key for key in keys}
        ordering.extra["choices"] = [
            choice for choice in ordering.extra["choices"] if choice[0] not in hidden
        ]
        # The form field is built from the choices once; rebuild it.
        ordering.__dict__.pop("_field", None)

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

    def filter_has_backend_id(self, queryset, name, value):
        return (
            queryset.exclude(backend_id="") if value else queryset.filter(backend_id="")
        )


# Fill the inbox dropdowns whose values staff cannot guess.
FEEDBACK_REPORT_FACETS = (
    Facet("route_name", field="context__route_name", params=("route_name",)),
    Facet("micro_app", field="context__micro_app", params=("micro_app",)),
    Facet("backend_version", field="backend_version", params=("backend_version",)),
    Facet(
        "frontend_version",
        field="context__frontend_version",
        params=("frontend_version",),
    ),
)
