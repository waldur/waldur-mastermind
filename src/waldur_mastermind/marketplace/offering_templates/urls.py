from . import views


def register_urls(router):
    router.register(
        r"marketplace-offering-templates",
        views.OfferingTemplateViewSet,
        basename="marketplace-offering-template",
    )
