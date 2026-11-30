import django_filters
from django_filters.constants import EMPTY_VALUES

from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_mastermind.marketplace.enums import (
    OfferingUserRuntimeStates,
    OfferingUserStates,
    expand_offering_types,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.managers import get_connected_offerings


class CharInFilter(django_filters.BaseInFilter, django_filters.CharFilter):
    pass


class OfferingTypeCharFilter(django_filters.CharFilter):
    """Single-value offering type filter that also matches legacy names."""

    def filter(self, qs, value):
        if value in EMPTY_VALUES:
            return qs
        types = expand_offering_types([value])
        return self.get_method(qs)(**{f"{self.field_name}__in": types})


class OfferingFilterMixin(django_filters.FilterSet):
    """Mixin to provide common offering-related filters."""

    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
    )
    offering_uuid = core_filters.RelatedUUIDInFilter(
        view_name="marketplace-provider-offering-detail", field_name="offering__uuid"
    )
    offering_slug = CharInFilter(field_name="offering__slug")
    parent_offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__parent__uuid",
    )

    def filter_service_manager(self, queryset, name, value):
        if not is_uuid_like(value):
            return queryset.none()

        try:
            user = User.objects.get(uuid=value)
        except User.DoesNotExist:
            return queryset.none()
        offerings = get_connected_offerings(user)
        return queryset.filter(
            offering__shared=True,
            offering__in=offerings,
        )


# Facets of the marketplace lists; see waldur_core.core.facets. A facet's
# params are every filter that selects by the same thing, so that counting it
# ignores the user's choice of it, however the choice was made.
OFFERING_OF_ROW_FACET = Facet(
    "offering",
    field="offering__uuid",
    label="offering__name",
    params=("offering", "offering_uuid", "offering_slug"),
)


PARENT_OFFERING_OF_ROW_FACET = Facet(
    "parent_offering",
    field="offering__parent__uuid",
    label="offering__parent__name",
    params=("parent_offering_uuid",),
)


PROVIDER_OF_ROW_FACET = Facet(
    "provider",
    field="offering__customer__uuid",
    label="offering__customer__name",
    params=("provider_uuid",),
)


CATEGORY_OF_ROW_FACET = Facet(
    "category",
    field="offering__category__uuid",
    label="offering__category__title",
    params=("category_uuid",),
)


OFFERING_TYPE_OF_ROW_FACET = Facet(
    "offering_type",
    field="offering__type",
    params=("offering_type",),
    normalize=normalize_offering_type,
)


PROJECT_FACET = Facet(
    "project",
    field="project__uuid",
    label="project__name",
    params=("project_uuid", "project_name"),
)


PROJECT_CUSTOMER_FACET = Facet(
    "customer",
    field="project__customer__uuid",
    label="project__customer__name",
    params=("customer_uuid", "customer"),
)


OFFERING_USER_FACETS = (
    OFFERING_OF_ROW_FACET,
    PARENT_OFFERING_OF_ROW_FACET,
    PROVIDER_OF_ROW_FACET,
    Facet(
        "state", field="state", params=("state",), choices=OfferingUserStates.CHOICES
    ),
    Facet(
        "runtime_state",
        field="runtime_state",
        params=("runtime_state",),
        choices=OfferingUserRuntimeStates.CHOICES,
    ),
)
