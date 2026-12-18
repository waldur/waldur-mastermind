"""A service provider's monthly revenue, from the invoices of its offerings.

It is served at ``/api/marketplace-service-providers/{uuid}/revenue/`` next to
the marketplace's own service provider routes, by a viewset of this app
registered on that prefix: the figures are invoice items, which the
marketplace does not read, and the route, operation id and schema component
stay those clients already use.
"""

from dateutil.relativedelta import relativedelta
from django.db.models import F, Sum
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import permissions as rf_permissions
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import permissions as core_permissions
from waldur_core.core.utils import month_start
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory, readable_by_support
from waldur_core.structure.models import Customer
from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import models


class ServiceProviderRevenues(serializers.Serializer):
    total = serializers.FloatField(read_only=True, help_text="Total revenue amount")
    year = serializers.IntegerField(
        read_only=True, source="invoice__year", help_text="Invoice year"
    )
    month = serializers.IntegerField(
        read_only=True, source="invoice__month", help_text="Invoice month"
    )


def monthly_revenue(customer: Customer, start):
    """The provider's invoice items since ``start``, summed per invoice month."""
    return (
        models.InvoiceItem.objects.filter(
            invoice__created__gte=start,
            resource__offering__customer=customer,
        )
        .values("invoice__year", "invoice__month")
        .annotate(total=Sum(F("unit_price") * F("quantity")))
        .order_by("invoice__year", "invoice__month")
    )


# A service provider manager holds the permission on the ServiceProvider itself,
# an owner of its organization on the customer; either may read the revenue.
REVENUE_HOLDERS = ["*", "customer"]


class ServiceProviderRevenueViewSet(viewsets.GenericViewSet):
    # Ordered as the marketplace's own service provider viewset is: the model
    # has no Meta.ordering, and every exposed queryset must be ordered.
    queryset = catalog_models.ServiceProvider.objects.all().order_by("customer__name")
    lookup_field = "uuid"
    filter_backends = []
    permission_classes = [
        rf_permissions.IsAuthenticated,
        core_permissions.ActionsPermission,
    ]
    serializer_class = ServiceProviderRevenues

    revenue_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_REVENUE,
                REVENUE_HOLDERS,
            )
        )
    ]

    @extend_schema(
        summary="Get service provider revenue",
        description="Returns monthly revenue data for the last year for the service provider.",
        responses=ServiceProviderRevenues(many=True),
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def revenue(self, request, uuid=None):
        start = month_start(timezone.datetime.today()) - relativedelta(years=1)
        service_provider: catalog_models.ServiceProvider = self.get_object()
        data = monthly_revenue(service_provider.customer, start)
        return Response(ServiceProviderRevenues(data, many=True).data)
