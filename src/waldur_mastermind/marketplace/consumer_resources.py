"""The consumer resource API, composed in the app shell.

/api/marketplace-resources/ serves ``resources.views.ConsumerResourceViewSet``
with ``site_agent``'s poll-tracking mixin so ``resources`` stays ignorant of
site agents. See ``provider_resources`` and ``provider_offerings``.
"""

from waldur_mastermind.marketplace.resources import views as resources_views
from waldur_mastermind.marketplace.site_agent import views as site_agent_views


class ConsumerResourceViewSet(
    site_agent_views.ConsumerResourceSiteAgentMixin,
    resources_views.ConsumerResourceViewSet,
):
    __doc__ = resources_views.ConsumerResourceViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-resources",
        ConsumerResourceViewSet,
        basename="marketplace-resource",
    )
