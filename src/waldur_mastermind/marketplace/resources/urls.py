from django.urls import re_path

from waldur_mastermind.marketplace.resources import views


def register_urls(router):
    router.register(
        r"marketplace-resources",
        views.ConsumerResourceViewSet,
        basename="marketplace-resource",
    )
    router.register(
        r"marketplace-provider-resources",
        views.ProviderResourceViewSet,
        basename="marketplace-provider-resource",
    )
    router.register(
        r"marketplace-resource-limit-change-requests",
        views.ResourceLimitChangeRequestViewSet,
        basename="marketplace-resource-limit-change-request",
    )
    router.register(
        r"marketplace-resource-end-date-change-requests",
        views.ResourceEndDateChangeRequestViewSet,
        basename="marketplace-resource-end-date-change-request",
    )


urlpatterns = [
    re_path(
        r"^api/marketplace-related-customers/(?P<customer_uuid>[a-f0-9]+)/$",
        views.RelatedCustomersViewSet.as_view(),
    ),
    re_path(
        r"^api/marketplace-global-categories/$",
        views.GlobalCategoriesViewSet.as_view(),
    ),
    re_path(
        r"^api/marketplace-resource-offerings/(?P<category_uuid>[a-f0-9]+)/$",
        views.ResourceOfferingsViewSet.as_view(),
    ),
    re_path(
        r"^api/marketplace-runtime-states/$",
        views.RuntimeStatesViewSet.as_view(),
        name="marketplace-runtime-states-list",
    ),
]
