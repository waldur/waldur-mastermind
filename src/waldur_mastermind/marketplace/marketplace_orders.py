"""The marketplace order API, composed in the app shell.

/api/marketplace-orders/ serves ``orders.views.OrderViewSet`` with
``site_agent``'s poll-tracking mixin so ``orders`` stays ignorant of site
agents. See ``provider_offerings`` for the same arrangement around offerings.
"""

from waldur_mastermind.marketplace.orders import views as orders_views
from waldur_mastermind.marketplace.site_agent import views as site_agent_views


class OrderViewSet(
    site_agent_views.OrderSiteAgentMixin,
    orders_views.OrderViewSet,
):
    __doc__ = orders_views.OrderViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-orders",
        OrderViewSet,
        basename="marketplace-order",
    )
