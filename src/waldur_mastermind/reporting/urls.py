from waldur_mastermind.reporting import (
    provider_offering_stats,
    service_provider_stats,
    views,
)


def register_in(router):
    router.register(
        r"marketplace-stats",
        views.StatsViewSet,
        basename="marketplace-stats",
    )
    # Beside the marketplace's own viewsets on these prefixes, which keep
    # their list and detail routes: these add only detail actions.
    router.register(
        r"marketplace-provider-offerings",
        provider_offering_stats.ProviderOfferingStatsViewSet,
        basename="marketplace-provider-offering-stats",
    )
    router.register(
        r"marketplace-service-providers",
        service_provider_stats.ServiceProviderStatsViewSet,
        basename="marketplace-service-provider-stats",
    )
