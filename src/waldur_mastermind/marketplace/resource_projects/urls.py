from . import views


def register_urls(router):
    router.register(
        r"marketplace-resource-projects",
        views.ConsumerResourceProjectViewSet,
        basename="marketplace-resource-project",
    )
    router.register(
        r"marketplace-provider-resource-projects",
        views.ProviderResourceProjectViewSet,
        basename="marketplace-provider-resource-project",
    )
