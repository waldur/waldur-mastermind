"""The service provider API, composed from the domains that own its actions.

/api/marketplace-service-providers/ serves one viewset, but its actions
belong to different domains: account options, offering usernames and robot
accounts to ``accounts``, the shared GLAuth directory to ``posix``, the site
agent configuration to ``site_agent``, its statistics, read from its resources
and orders, to ``stats``. ``catalog`` owns the service provider itself: its
profile, team and API secret code. Each other domain
contributes a mixin with its own actions, permissions and access
declarations, next to the code they call.

As in ``provider_offerings``, composing them here, in the app shell, keeps the
dependencies pointing one way: every domain depends on ``catalog``, and
``catalog`` depends on none of the mixins.
"""

from waldur_mastermind.marketplace.accounts import views as accounts_views
from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.posix import views as posix_views
from waldur_mastermind.marketplace.site_agent import views as site_agent_views
from waldur_mastermind.marketplace.stats import service_provider_stats


class ServiceProviderViewSet(
    accounts_views.ServiceProviderAccountsMixin,
    posix_views.ServiceProviderPosixMixin,
    site_agent_views.ServiceProviderSiteAgentMixin,
    service_provider_stats.ServiceProviderStatsMixin,
    catalog_views.BaseServiceProviderViewSet,
):
    __doc__ = catalog_views.BaseServiceProviderViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-service-providers",
        ServiceProviderViewSet,
        basename="marketplace-service-provider",
    )
