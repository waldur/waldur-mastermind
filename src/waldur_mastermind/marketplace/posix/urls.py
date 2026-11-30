from . import views


def register_urls(router):
    router.register(
        r"marketplace-posix-id-pools",
        views.PosixIdPoolViewSet,
        basename="marketplace-posix-id-pool",
    )
    router.register(
        r"marketplace-posix-identities",
        views.PosixIdentityViewSet,
        basename="marketplace-posix-identity",
    )
    router.register(
        r"marketplace-service-provider-project-groups",
        views.ServiceProviderProjectGroupViewSet,
        basename="marketplace-service-provider-project-group",
    )
    router.register(
        r"marketplace-project-posix-groups",
        views.ProjectPosixGroupsViewSet,
        basename="marketplace-project-posix-group",
    )
