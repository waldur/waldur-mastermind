"""A service provider's statistics: the stat action of /api/marketplace-service-providers/."""

from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import permissions as rf_permissions
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import permissions as core_permissions
from waldur_core.core import utils as core_utils
from waldur_core.core.serializers import EmptySerializer
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.promotions import handlers as promotions_handlers
from waldur_mastermind.reporting import permissions as reporting_permissions
from waldur_mastermind.reporting import serializers as stats_serializers
from waldur_mastermind.support import handlers as support_handlers


def count_customers_number_change(service_provider):
    to_day = timezone.datetime.today().date()
    new_customers = []
    lost_customers = []

    for customer_id in (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.CREATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("project__customer_id", flat=True)
        .distinct()
    ):
        if (
            not resources_models.Resource.objects.filter(
                offering__customer=service_provider.customer,
                project__customer_id=customer_id,
                created__lt=core_utils.month_start(to_day),
            )
            .exclude(state=ResourceStates.TERMINATED)
            .exists()
        ):
            new_customers.append(customer_id)

    for customer_id in (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.TERMINATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("project__customer_id", flat=True)
        .distinct()
    ):
        if (
            not resources_models.Resource.objects.filter(
                offering__customer=service_provider.customer,
                project__customer=customer_id,
            )
            .exclude(state=ResourceStates.TERMINATED)
            .exists()
        ):
            lost_customers.append(customer_id)

    return len(new_customers) - len(lost_customers)


def count_resources_number_change(service_provider):
    to_day = timezone.datetime.today().date()

    created = (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.CREATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("resource", flat=True)
        .distinct()
        .count()
    )

    terminated = (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.TERMINATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("resource", flat=True)
        .distinct()
        .count()
    )

    return created - terminated


class ServiceProviderStatsViewSet(viewsets.GenericViewSet):
    """The statistics of a service provider: campaigns, customers, resources,
    offerings, tickets and orders.

    Registered on the marketplace-service-providers prefix beside the
    marketplace's ServiceProviderViewSet, which keeps the list and detail
    routes: this one adds only the stat action. Service providers are a public
    directory, so the lookup is not narrowed; the permission check is.
    """

    # Ordered as the marketplace's own service provider viewset is: the model
    # has no Meta.ordering, and every exposed queryset must be ordered.
    queryset = catalog_models.ServiceProvider.objects.all().order_by("customer__name")
    lookup_field = "uuid"
    filter_backends = []
    permission_classes = [
        rf_permissions.IsAuthenticated,
        core_permissions.ActionsPermission,
    ]
    serializer_class = EmptySerializer

    stat_permissions = reporting_permissions.SERVICE_PROVIDER_STATISTICS

    @extend_schema(
        summary="Get service provider statistics",
        description="Returns various statistics for the service provider, such as number of active campaigns, customers, and resources.",
        responses=stats_serializers.ServiceProviderStatisticsSerializer,
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def stat(self, request, uuid=None):
        to_day = timezone.datetime.today().date()
        service_provider: catalog_models.ServiceProvider = self.get_object()

        active_campaigns = promotions_handlers.count_active_campaigns(
            service_provider, to_day
        )

        current_customers = (
            resources_models.Resource.objects.filter(
                offering__customer=service_provider.customer,
            )
            .exclude(state=ResourceStates.TERMINATED)
            .order_by()
            .values_list("project__customer", flat=True)
            .distinct()
            .count()
        )

        active_resources = resources_models.Resource.objects.filter(
            offering__customer=service_provider.customer,
        ).exclude(state=ResourceStates.TERMINATED)

        active_and_paused_offerings = catalog_models.Offering.objects.filter(
            customer=service_provider.customer,
            billable=True,
            shared=True,
            state__in=(
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
                OfferingStates.UNAVAILABLE,
            ),
        ).count()

        unresolved_tickets = support_handlers.count_unresolved_tickets_for_resources(
            active_resources
        )

        pending_orders = orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            state=OrderStates.PENDING_PROVIDER,
        ).count()

        erred_resources = resources_models.Resource.objects.filter(
            offering__customer=service_provider.customer,
            state=ResourceStates.ERRED,
        ).count()

        return Response(
            dict(
                active_campaigns=active_campaigns,
                current_customers=current_customers,
                customers_number_change=count_customers_number_change(service_provider),
                active_resources=active_resources.count(),
                resources_number_change=count_resources_number_change(service_provider),
                active_and_paused_offerings=active_and_paused_offerings,
                unresolved_tickets=unresolved_tickets,
                pending_orders=pending_orders,
                erred_resources=erred_resources,
            ),
            status=status.HTTP_200_OK,
        )
