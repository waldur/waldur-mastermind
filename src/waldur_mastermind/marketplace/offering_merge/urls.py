from . import views


def register_urls(router):
    router.register(
        r"marketplace-offering-merges",
        views.OfferingMergeViewSet,
        basename="marketplace-offering-merge",
    )
