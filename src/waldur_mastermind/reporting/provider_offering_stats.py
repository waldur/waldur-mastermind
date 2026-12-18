"""An offering's statistics: the state_counters and stats actions of
/api/marketplace-provider-offerings/{uuid}/."""

from django.db.models import Count
from drf_spectacular.utils import extend_schema
from rest_framework import permissions as rf_permissions
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import permissions as core_permissions
from waldur_core.core.serializers import EmptySerializer
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OfferingUserStates, ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.reporting import permissions as reporting_permissions
from waldur_mastermind.reporting import serializers as stats_serializers


class ProviderOfferingStatsViewSet(viewsets.GenericViewSet):
    """Counts of an offering's resources, customers and accounts.

    Registered on the marketplace-provider-offerings prefix beside the
    marketplace's ProviderOfferingViewSet, which keeps the list and detail
    routes: this one adds only detail actions. An offering is found among the
    ones the caller sees there.
    """

    queryset = catalog_models.Offering.objects.all()
    lookup_field = "uuid"
    filter_backends = []
    permission_classes = [
        rf_permissions.IsAuthenticated,
        core_permissions.ActionsPermission,
    ]
    serializer_class = EmptySerializer

    def get_queryset(self):
        # What ProviderOfferingViewSet's OfferingCustomersFilterBackend shows,
        # so an offering the caller cannot see there is not found here either.
        return catalog_models.Offering.objects.get_queryset().filter_for_user(
            self.request.user
        )

    state_counters_permissions = reporting_permissions.OFFERING_STATE_COUNTERS

    @extend_schema(
        summary="Get offering resource and user state counters",
        description=(
            "Returns resource and offering-user counts grouped by state for the "
            "given offering. Requires SERVICE_PROVIDER.GET_STATISTICS on the "
            "offering's customer or its service provider, or ORDER.LIST on the "
            "offering, its customer, or that customer's service provider."
        ),
        responses=stats_serializers.OfferingStateCountersSerializer,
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
        serializer = stats_serializers.OfferingStateCountersSerializer(instance=data)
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

    stats_permissions = reporting_permissions.OFFERING_STATISTICS
