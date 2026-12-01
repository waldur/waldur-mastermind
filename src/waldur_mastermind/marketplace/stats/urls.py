from waldur_mastermind.marketplace.stats import views


def register_urls(router):
    router.register(
        r"marketplace-stats",
        views.StatsViewSet,
        basename="marketplace-stats",
    )
