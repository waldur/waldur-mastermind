"""The provider plan API, composed from the domains that own its actions.

``catalog`` owns the plan; ``usage`` contributes the usage reported against
it. As in ``provider_offerings``, composing them here, in the app shell, keeps
``catalog`` from importing ``usage``.
"""

from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.usage import views as usage_views


class ProviderPlanViewSet(
    usage_views.ProviderPlanUsageMixin,
    catalog_views.BaseProviderPlanViewSet,
):
    __doc__ = catalog_views.BaseProviderPlanViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-plans",
        ProviderPlanViewSet,
        basename="marketplace-plan",
    )
