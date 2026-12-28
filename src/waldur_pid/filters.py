import django_filters

from waldur_core.core import filters as core_filters
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings
from waldur_pid import models


class OfferingReferralFilter(django_filters.FilterSet):
    o = django_filters.OrderingFilter(
        fields=(
            "published",
            "relation_type",
            "resource_type",
        )
    )

    class Meta:
        model = models.DataciteReferral
        fields = []


class OfferingReferralScopeFilterBackend(core_filters.GenericKeyFilterBackend):
    def is_anonymous_allowed(self):
        return OfferingAccessSettings.load().anonymous_user_can_view_offerings

    def get_related_models(self):
        return [catalog_models.Offering]

    def get_field_name(self):
        return "scope"
