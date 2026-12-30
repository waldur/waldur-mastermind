from . import views


def register_in(router):
    router.register(
        r"openstack-marketplace-tenants",
        views.MarketplaceTenantActionsViewSet,
        basename="openstack-marketplace-tenant",
    )
    router.register(
        r"marketplace-openstack-instance-metrics",
        views.InstanceMetricsViewSet,
        basename="marketplace-openstack-instance-metrics",
    )
    router.register(
        r"marketplace-openstack-duplicate-offerings",
        views.DuplicateTenantOfferingViewSet,
        basename="marketplace-openstack-duplicate-offering",
    )
    router.register(
        r"marketplace-openstack-server-usages",
        views.ServerComponentUsageViewSet,
        basename="marketplace-openstack-server-usage",
    )
    router.register(
        r"marketplace-openstack-offering-pci-aliases",
        views.OfferingPciAliasesViewSet,
        basename="marketplace-openstack-offering-pci-aliases",
    )


urlpatterns = []
