import django_filters
from django_filters.constants import EMPTY_VALUES

from waldur_core.core import filters as core_filters
from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_mastermind.marketplace.enums import expand_offering_types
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
