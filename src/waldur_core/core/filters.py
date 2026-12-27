import datetime
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import django_filters
from django import forms
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Model, Q, QuerySet
from django.forms.fields import MultipleChoiceField
from django.urls import resolve
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters.constants import EMPTY_VALUES
from django_filters.filters import MultipleChoiceFilter
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access, filter_contributions
from waldur_core.core import fields as core_fields
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReviewStates
from waldur_core.core.permissions import has_staff_or_support_read_access
from waldur_core.permissions.enums import BINDABLE_TYPE_MAP


class GenericKeyFilterBackend(BaseFilterBackend):
    """
    Backend for filtering by backend field.

    Methods 'get_related_models' and 'get_field_name' has to be implemented.
    Example:

        class ScopeFilterBackend(core_filters.GenericKeyFilterBackend):

            def get_related_models(self):
                return utils.get_loggable_models()

            def get_field_name(self):
                return 'scope'
    """

    content_type_field = "content_type"
    object_id_field = "object_id"

    def is_anonymous_allowed(self):
        return False

    def get_related_models(self):
        """Return all models that are acceptable as filter argument"""
        raise NotImplementedError

    def get_field_name(self):
        """Get name of filter field name in request"""
        raise NotImplementedError

    def get_field_value(self, request):
        field_name = self.get_field_name()
        return request.query_params.get(field_name)

    def filter_queryset(self, request, queryset, view):
        value = self.get_field_value(request)
        if value:
            field = core_serializers.GenericRelatedField(
                related_models=self.get_related_models()
            )
            # Trick to set field context without serializer
            field._context = {"request": request}
            if self.is_anonymous_allowed() and request.user.is_anonymous:
                request.user = None
            obj = field.to_internal_value(value)
            ct = ContentType.objects.get_for_model(obj)
            return queryset.filter(
                **{self.object_id_field: obj.id, self.content_type_field: ct}
            )
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            {
                "name": self.get_field_name(),
                "required": False,
                "in": "query",
                "schema": {
                    "type": "string",
                    "format": "uri",
                },
                "description": f"Filter by {self.get_field_name()} URL.",
            }
        ]


class MappedMultipleChoiceFilter(django_filters.MultipleChoiceFilter):
    """
    A multiple choice field that maps enum values from representation to model ones and back.

    Filter analog for MappedChoiceField that allow to filter by several choices.
    """

    def __init__(self, choices, **kwargs):
        super().__init__(
            **kwargs,
            choices=[
                (representation, representation) for db_value, representation in choices
            ],
        )

        self.choice_mappings = {
            representation: db_value for db_value, representation in choices
        }

    def filter(self, qs, value):
        value = [self.choice_mappings[v] for v in value if v in self.choice_mappings]
        return super().filter(qs, value)


class LooseMultipleChoiceField(MultipleChoiceField):
    def valid_value(self, value):
        return True


class LooseMultipleChoiceFilter(MultipleChoiceFilter):
    """
    A multiple choice filter field that skips validation of values.
    Based on https://github.com/carltongibson/django-filter/issues/137#issuecomment-37820702
    """

    field_class = LooseMultipleChoiceField


class CharInFilter(django_filters.BaseInFilter, django_filters.CharFilter):
    """A CharFilter that accepts multiple values (comma-separated)."""

    pass


class URLFilter(django_filters.CharFilter):
    """Filter by hyperlinks. ViewSet name must be supplied in order to validate URL."""

    def __init__(self, view_name, lookup_field="uuid", **kwargs):
        super().__init__(**kwargs)
        self.view_name = view_name
        self.lookup_field = lookup_field

    def get_uuid(self, value):
        uuid_value = ""
        path = urlparse(value).path
        if path.startswith("/"):
            match = resolve(path)
            if match.url_name == self.view_name:
                uuid_value = match.kwargs.get(self.lookup_field)
        return uuid_value

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs

        lookup_value = self.get_uuid(value)
        if not lookup_value:
            return qs.none()
        if self.lookup_field == "uuid" and not core_utils.is_uuid_like(lookup_value):
            return qs.none()
        return super().filter(qs, lookup_value)


class RelatedUUIDFilter(django_filters.UUIDFilter):
    """
    UUIDFilter that also stores view_name for OpenAPI schema generation.
    """

    def __init__(self, view_name=None, **kwargs):
        super().__init__(**kwargs)
        self.view_name = view_name


class RelatedUUIDInFilter(django_filters.BaseInFilter, RelatedUUIDFilter):
    """
    UUIDInFilter that also stores view_name for OpenAPI schema generation.
    """

    pass


class ModelMultipleChoiceFilter(django_filters.ModelMultipleChoiceFilter):
    """
    ModelMultipleChoiceFilter that also stores view_name for OpenAPI schema generation.
    """

    def __init__(self, view_name=None, **kwargs):
        super().__init__(**kwargs)
        self.view_name = view_name


class IntegerFilter(django_filters.NumberFilter):
    """A whole number, for a column that holds one."""

    # NumberFilter stubs type field_class as type[DecimalField], not Field.
    field_class = forms.IntegerField  # ty: ignore[invalid-assignment]


class YearFilter(django_filters.NumberFilter):
    """The year of a date. Django builds the first and the last day of the
    year to compare with, so it has to be one that ``datetime`` can hold."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("min_value", datetime.MINYEAR)
        kwargs.setdefault("max_value", datetime.MAXYEAR)
        super().__init__(*args, **kwargs)


class IPAddressFilter(django_filters.CharFilter):
    """An IPv4 or IPv6 address. The database refuses to compare an address
    with any other text."""

    field_class = forms.GenericIPAddressField


def validate_days_ahead(value):
    try:
        timezone.now() + datetime.timedelta(days=int(value))
    except OverflowError:
        raise DjangoValidationError(_("The number of days is too large."))


class DaysAheadFilter(django_filters.NumberFilter):
    """A number of days from now; the date they lead to has to exist.

    The filter method gets a Decimal, which ``timedelta`` does not take.
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("min_value", 0)
        kwargs.setdefault("validators", [validate_days_ahead])
        super().__init__(*args, **kwargs)


def validate_timestamp(value):
    try:
        core_utils.timestamp_to_datetime(value)
    except (ValueError, OverflowError, OSError):
        raise DjangoValidationError(_("Enter a valid UNIX timestamp."))


class TimestampFilter(django_filters.NumberFilter):
    """
    Filter for dates in timestamp format
    """

    def __init__(self, *args, **kwargs):
        # Checked by the form, whose errors name the parameter.
        kwargs.setdefault("validators", [validate_timestamp])
        super().__init__(*args, **kwargs)

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs

        field = core_fields.TimestampField()
        datetime_value = field.to_internal_value(value)
        return super().filter(qs, datetime_value)


class StaffOrUserFilter(BaseFilterBackend):
    """Staff see every row; support see every row read-only; others see their own.

    A personal access token without the staff or support scope sees only
    its user's own rows, as a user without that role would.
    """

    # Read by waldur_core.core.access: the first paragraph of the docstring
    # says what lists and retrieves show.
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        if has_staff_or_support_read_access(request):
            return queryset

        return queryset.filter(user=request.user)


class ExternalFilterBackend(BaseFilterBackend):
    """
    Support external filters registered in other apps
    """

    @classmethod
    def get_registered_filters(cls):
        return getattr(cls, "_filters", [])

    @classmethod
    def register(cls, external_filter):
        assert isinstance(external_filter, BaseFilterBackend), (
            "Registered filter has to inherit BaseFilterBackend"
        )
        if hasattr(cls, "_filters"):
            cls._filters.append(external_filter)
        else:
            cls._filters = [external_filter]

    def filter_queryset(self, request, queryset, view):
        for item in self.__class__.get_registered_filters():
            queryset = item.filter_queryset(request, queryset, view)
        return queryset

    def get_schema_operation_parameters(self, view):
        parameters = []
        for item in self.__class__.get_registered_filters():
            if hasattr(item, "get_schema_operation_parameters"):
                parameters.extend(item.get_schema_operation_parameters(view))
        return parameters


class EmptyFilter(django_filters.CharFilter):
    """
    This filter always returns empty queryset for non-empty value.
    It is used when model does not support particular filter field yet it
    should not simply ignore unknown field and instead should return empty queryset.
    """

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs
        else:
            return qs.none()


class ExtendedOrderingFilter(django_filters.OrderingFilter):
    """This filter allows to use list or tuple of model fields in defining of ordering fields in filter.

    For example:

    class MyFilterSet(django_filters.FilterSet):
        o = core_filters.ExtendedOrderingFilter(
            fields=(
                ('created', 'created'),
                (('first_name', 'last_name'), 'full_name'),
            )
        )
    """

    if TYPE_CHECKING:

        def __init__(
            self,
            field_name: str | None = None,
            lookup_expr: str | None = None,
            *,
            fields: dict[str, str]
            | Iterable[str | tuple[str | Sequence[str], str]] = ...,
            field_labels: dict[str, Any] = ...,
            null_value: Any = ...,
            label: Any = None,
            method: Any = None,
            distinct: bool = False,
            exclude: bool = False,
            **kwargs: Any,
        ) -> None: ...

    def get_ordering_value(self, param):
        descending = param.startswith("-")
        param = param[1:] if descending else param
        field_name = self.param_map.get(param, param)

        if not isinstance(field_name, tuple | list):
            field_name = [field_name]

        return list(map(lambda x: "-%s" % x if descending else x, field_name))

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs

        ordering = []

        for param_name in value:
            param = self.get_ordering_value(param_name)
            ordering += param

        return qs.order_by(*ordering)


class CreatedModifiedFilter(filter_contributions.ContributedFilterSet):
    created = django_filters.DateTimeFilter(lookup_expr="gte", label="Created after")
    created_before = django_filters.DateTimeFilter(
        field_name="created", lookup_expr="lte", label="Created before"
    )
    modified = django_filters.DateTimeFilter(lookup_expr="gte", label="Modified after")
    modified_before = django_filters.DateTimeFilter(
        field_name="modified", lookup_expr="lte", label="Modified before"
    )


def filter_by_full_name(queryset, value, field=""):
    field = field and field + "__"
    return queryset.filter(
        **{field + "query_field__icontains": core_utils.normalize_unicode(value)}
    )


def filter_by_user_keyword(queryset, value):
    return queryset.filter(
        Q(**{"query_field__icontains": core_utils.normalize_unicode(value)})
        | Q(email__icontains=value)
        | Q(username__icontains=value)
    ).distinct()


class ReviewStateFilter(MappedMultipleChoiceFilter):
    def __init__(self, *args, **kwargs):
        kwargs["choices"] = ReviewStates.choices
        super().__init__(*args, **kwargs)


def get_generic_field_filter(
    models_to_search: list[type[Model]],
    field_name: str = "uuid",
    lookup_expr: str = "exact",
) -> Callable[[QuerySet, str, str], QuerySet]:
    """
    A factory that produces a filter method for searching across generic relations.

    This function is designed to be used as the `method` for a django-filter Filter.
    It generates and returns a filter function that will query a specific field
    across a predefined list of models.

    Args:
        models_to_search (list[Model]): A list of model classes to search within.
        field_name (str): The name of the field to filter on in the scope models
                          (e.g., 'uuid', 'name'). Defaults to 'uuid'.
        lookup_expr (str): The lookup expression to use (e.g., 'exact', 'icontains').
                           Defaults to 'exact'.

    Returns:
        A callable with the signature `(queryset, name, value)` which performs the
        actual filtering logic.

    Example Usage:
        from waldur_core.structure import models

        class MyFilter(django_filters.FilterSet):
            scope_uuid = django_filters.UUIDFilter(
                method=get_generic_field_filter(
                    models_to_search=models.BaseResource.get_all_models(),
                    field_name='uuid'
                ),
                label="Scope UUID",
            )
    """

    def get_lookup_path(model_class: type[Model]) -> str | None:
        """
        Determine the lookup path for the target field on a model.

        Returns the lookup path string if the field can be queried, or None if the
        model should be skipped. Supports auto-fallback to customer__<field_name>
        for models that don't have the field directly but have a 'customer' FK
        (e.g., ServiceProvider, CallManagingOrganisation).
        """
        # First, check if the model has the field as a direct database field
        try:
            model_class._meta.get_field(field_name)
            return f"{field_name}__{lookup_expr}"
        except Exception:
            pass

        # Fallback: check if model has a 'customer' FK and the target field
        # can be accessed via customer (e.g., customer__name)
        try:
            customer_field = model_class._meta.get_field("customer")
            if (
                hasattr(customer_field, "related_model")
                and customer_field.related_model
            ):
                customer_field.related_model._meta.get_field(field_name)
                return f"customer__{field_name}__{lookup_expr}"
        except Exception:
            pass

        return None

    def generic_field_filter(queryset: QuerySet, name: str, value: str) -> QuerySet:
        """
        The actual filter function that will be executed by django-filter.
        It uses the models and field name provided by the parent factory.
        """
        # If no value is provided by the user, do not filter.
        if not value:
            return queryset

        # This Q object will aggregate all the conditions with OR.
        query = Q()

        # Iterate over the list of models provided to the factory.
        for model_class in models_to_search:
            # Determine the lookup path for this model
            lookup = get_lookup_path(model_class)
            if lookup is None:
                continue

            # Find the primary keys of all instances of this model
            # that match the user's value.
            matching_pks = model_class.objects.filter(**{lookup: value}).values_list(
                "pk", flat=True
            )

            # If we found any matches for this model type...
            if matching_pks.exists():
                content_type = ContentType.objects.get_for_model(model_class)
                # ...add a condition to our main query to include objects of this
                # content_type whose object_id is in our list of matching PKs.
                query |= Q(content_type=content_type, object_id__in=list(matching_pks))

        # If the final query is not empty, apply it.
        # Otherwise, it means the user searched for a value that exists nowhere,
        # so we should return an empty queryset.
        return queryset.filter(query) if query else queryset.none()

    # The factory returns the inner function.
    return generic_field_filter


class ServiceAccountTokenFilter(django_filters.FilterSet):
    """Service-account tokens by owner, state, or an entity they are bound to.

    ``scope_type`` and ``scope_uuid`` go together: the tokens restricted to
    that entity, such as an offering's agent tokens.
    """

    user_uuid = RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="User UUID"
    )
    is_active = django_filters.BooleanFilter()
    scope_type = django_filters.ChoiceFilter(
        choices=[(key, key) for key in BINDABLE_TYPE_MAP],
        method="filter_scope",
        help_text="Type of the entity in scope_uuid, such as offering.",
    )
    scope_uuid = django_filters.UUIDFilter(
        method="filter_scope",
        help_text="Only tokens restricted to this entity; needs scope_type.",
    )

    class Meta:
        model = core_models.PersonalAccessToken
        fields = []

    def filter_scope(self, queryset, name, value):
        # Applied once both are known, in filter_queryset.
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        type_key = self.form.cleaned_data.get("scope_type")
        entity_uuid = self.form.cleaned_data.get("scope_uuid")
        if not type_key and not entity_uuid:
            return queryset
        if not (type_key and entity_uuid):
            return queryset.none()
        model = apps.get_model(*BINDABLE_TYPE_MAP[type_key])
        entity = model.objects.filter(uuid=entity_uuid).only("pk").first()
        if entity is None:
            return queryset.none()
        binding = {
            "content_type_id": ContentType.objects.get_for_model(model).id,
            "object_id": entity.pk,
        }
        return queryset.filter(allowed_scopes__contains=[binding])
