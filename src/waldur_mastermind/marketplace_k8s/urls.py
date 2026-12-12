from waldur_mastermind.marketplace_k8s import views


def register_in(router):
    # Beside catalog's PublicOfferingViewSet, on its prefix: see views.
    router.register(
        r"marketplace-public-offerings",
        views.K8sSitesViewSet,
        basename="marketplace-public-offering-k8s",
    )
