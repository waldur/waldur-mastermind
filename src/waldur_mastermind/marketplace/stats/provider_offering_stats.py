"""An offering's resource and account counts by state: the state_counters
action of /api/marketplace-provider-offerings/."""

from django.db.models import Count
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.catalog.views import (
    OFFERING_PROVIDER_SOURCES,
    readable_by_support,
)
from waldur_mastermind.marketplace.enums import OfferingUserStates, ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models


class ProviderOfferingStatsMixin:
    """Counts of an offering's resources and accounts by state.

    Served under /api/marketplace-provider-offerings/: the composition root,
    waldur_mastermind.marketplace.provider_offerings, mixes it into
    ProviderOfferingViewSet. It reads the offering's resources and its users'
    accounts, which the catalog that owns the offering does not depend on.
    """

    # The same check as the offering's component statistics.
    state_counters_permissions = (
        catalog_views.BaseProviderOfferingViewSet.component_stats_permissions
    )

    @extend_schema(
        summary="Get offering resource and user state counters",
        description=(
            "Returns resource and offering-user counts grouped by state for the "
            "given offering. Requires SERVICE_PROVIDER.GET_STATISTICS on the "
            "offering's customer or its service provider, or ORDER.LIST on the "
            "offering, its customer, or that customer's service provider."
        ),
        responses=catalog_serializers.OfferingStateCountersSerializer,
    )
    @action(detail=True)
    def state_counters(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()

        resource_counts = (
            resources_models.Resource.objects.filter(offering=offering)
            .values("state")
            .annotate(count=Count("id"))
            .order_by("state")
        )

        user_counts = (
            accounts_models.OfferingUser.objects.filter(offering=offering)
            .values("state")
            .annotate(count=Count("id"))
            .order_by("state")
        )

        resource_state_map = dict(ResourceStates.CHOICES)
        user_state_map = dict(OfferingUserStates.CHOICES)

        data = {
            "resources": [
                {
                    "state": resource_state_map.get(item["state"], str(item["state"])),
                    "count": item["count"],
                }
                for item in resource_counts
            ],
            "users": [
                {
                    "state": user_state_map.get(item["state"], str(item["state"])),
                    "count": item["count"],
                }
                for item in user_counts
            ],
        }
        serializer = catalog_serializers.OfferingStateCountersSerializer(instance=data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Get offering statistics",
        description="Returns basic statistics for an offering, such as the number of active resources and customers.",
        responses={
            200: {
                "type": "object",
                "properties": {
                    "resources_count": {"type": "integer"},
                    "customers_count": {"type": "integer"},
                },
            }
        },
    )
    @action(detail=True)
    def stats(self, *args, **kwargs):
        offering: catalog_models.Offering = self.get_object()
        resources_count = (
            resources_models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .count()
        )
        customers_count = (
            resources_models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values("project__customer")
            .distinct()
            .count()
        )
        return Response(
            {
                "resources_count": resources_count,
                "customers_count": customers_count,
            },
            status=status.HTTP_200_OK,
        )

    stats_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
                OFFERING_PROVIDER_SOURCES,
            )
        )
    ]
