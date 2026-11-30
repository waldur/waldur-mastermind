from . import views


def register_urls(router):
    router.register(
        r"marketplace-resource-api-keys",
        views.ResourceApiKeyViewSet,
        basename="marketplace-resource-api-key",
    )
