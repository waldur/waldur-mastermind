"""The provider resource API, composed from the domains that own its actions.

/api/marketplace-provider-resources/ serves one viewset. ``resources`` owns
the resource and its lifecycle; ``posix`` contributes the GLAuth directory of
the resource's project; ``site_agent`` tracks agent and GLAuth polls against
``IntegrationStatus``. Composing them here, in the app shell, keeps the
dependencies pointing one way: ``posix`` and ``site_agent`` depend on
``resources``, and ``resources`` depends on none of the mixins. See
``provider_offerings`` for the same arrangement around offerings.
"""

from waldur_mastermind.marketplace.posix import views as posix_views
from waldur_mastermind.marketplace.resources import views as resources_views
from waldur_mastermind.marketplace.site_agent import views as site_agent_views


class ProviderResourceViewSet(
    site_agent_views.ProviderResourceSiteAgentMixin,
    posix_views.ProviderResourcePosixMixin,
    resources_views.ProviderResourceViewSet,
):
    __doc__ = resources_views.ProviderResourceViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-provider-resources",
        ProviderResourceViewSet,
        basename="marketplace-provider-resource",
    )
