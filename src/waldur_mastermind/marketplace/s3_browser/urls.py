from . import views


def register_urls(router):
    # Under the key the browser acts with. The basename keeps the route names
    # these endpoints had as actions of the API key viewset.
    router.register(
        r"marketplace-resource-api-keys/(?P<uuid>[^/.]+)/s3",
        views.S3BrowserViewSet,
        basename="marketplace-resource-api-key-s3",
    )
