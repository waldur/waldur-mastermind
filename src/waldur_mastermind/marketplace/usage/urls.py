from waldur_mastermind.marketplace.usage import views


def register_urls(router):
    router.register(
        r"marketplace-public-api",
        views.MarketplaceAPIViewSet,
        basename="marketplace-public-api",
    )
    router.register(
        r"marketplace-category-component-usages",
        views.CategoryComponentUsageViewSet,
        basename="marketplace-category-component-usage",
    )
    router.register(
        r"marketplace-component-usages",
        views.ComponentUsageViewSet,
        basename="marketplace-component-usage",
    )
    router.register(
        r"marketplace-component-user-usages",
        views.ComponentUserUsageViewSet,
        basename="marketplace-component-user-usage",
    )
    router.register(
        r"marketplace-component-usage-monthly",
        views.ComponentUsageMonthlyViewSet,
        basename="marketplace-component-usage-monthly",
    )
    router.register(
        r"marketplace-customer-usage",
        views.MarketplaceCustomerUsageViewSet,
        basename="marketplace-customer-usage",
    )
    router.register(
        r"marketplace-project-usage",
        views.MarketplaceProjectUsageViewSet,
        basename="marketplace-project-usage",
    )
    router.register(
        r"component-user-usage-limits",
        views.ComponentUserUsageLimitViewSet,
        basename="component-user-usage-limit",
    )
