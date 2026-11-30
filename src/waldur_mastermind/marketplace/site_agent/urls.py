from waldur_mastermind.marketplace.site_agent import views


def register_urls(router):
    router.register(
        r"marketplace-integration-statuses",
        views.IntegrationStatusViewSet,
        basename="marketplace-integration-status",
    )
    router.register(
        r"backend-resources",
        views.BackendResourceViewSet,
        basename="backend-resource",
    )
    router.register(
        r"backend-resource-requests",
        views.BackendResourceRequestViewSet,
        basename="backend-resource-request",
    )
