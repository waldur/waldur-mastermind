from . import views


def register_urls(router):
    router.register(
        r"marketplace-software-catalogs",
        views.SoftwareCatalogViewSet,
        basename="marketplace-software-catalog",
    )
    router.register(
        r"marketplace-software-packages",
        views.SoftwarePackageViewSet,
        basename="marketplace-software-package",
    )
    router.register(
        r"marketplace-software-versions",
        views.SoftwareVersionViewSet,
        basename="marketplace-software-version",
    )
    router.register(
        r"marketplace-software-targets",
        views.SoftwareTargetViewSet,
        basename="marketplace-software-target",
    )
