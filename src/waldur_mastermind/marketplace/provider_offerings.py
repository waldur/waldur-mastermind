"""The provider offering API, composed from the domains that own its actions.

/api/marketplace-provider-offerings/ serves one viewset, but its actions
belong to different domains: an offering's orders to ``orders``, its GLAuth
directory to ``posix``, its SLURM partitions to ``slurm_qos``, its resource and
account counts by state to ``stats``, and so on.
``catalog`` owns the offering itself and its lifecycle; each other domain
contributes a mixin with its own actions, permissions and access
declarations, next to the code they call.

Composing them here, in the app shell, keeps the dependencies pointing one
way: every domain depends on ``catalog``, and ``catalog`` depends on none of
the mixins. A new offering action goes into the mixin of the domain it acts
on, or into ``catalog.views.BaseProviderOfferingViewSet`` when it acts on the
offering alone.
"""

from django.urls import re_path

from waldur_mastermind.marketplace.accounts import views as accounts_views
from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.maintenance import views as maintenance_views
from waldur_mastermind.marketplace.offering_templates import (
    views as offering_templates_views,
)
from waldur_mastermind.marketplace.orders import views as orders_views
from waldur_mastermind.marketplace.posix import views as posix_views
from waldur_mastermind.marketplace.resources import views as resources_views
from waldur_mastermind.marketplace.site_agent import views as site_agent_views
from waldur_mastermind.marketplace.slurm_qos import views as slurm_qos_views
from waldur_mastermind.marketplace.software_catalog import (
    views as software_catalog_views,
)
from waldur_mastermind.marketplace.stats import provider_offering_stats


class ProviderOfferingViewSet(
    accounts_views.ProviderOfferingAccountsMixin,
    maintenance_views.ProviderOfferingMaintenanceMixin,
    offering_templates_views.ProviderOfferingTemplatesMixin,
    orders_views.ProviderOfferingOrdersMixin,
    posix_views.ProviderOfferingPosixMixin,
    resources_views.ProviderOfferingResourcesMixin,
    site_agent_views.ProviderOfferingSiteAgentMixin,
    slurm_qos_views.ProviderOfferingSlurmQosMixin,
    software_catalog_views.ProviderOfferingSoftwareCatalogMixin,
    provider_offering_stats.ProviderOfferingStatsMixin,
    catalog_views.BaseProviderOfferingViewSet,
):
    __doc__ = catalog_views.BaseProviderOfferingViewSet.__doc__


def register_urls(router):
    router.register(
        r"marketplace-provider-offerings",
        ProviderOfferingViewSet,
        basename="marketplace-provider-offering",
    )


urlpatterns = [
    re_path(
        r"^api/marketplace-provider-offerings/(?P<uuid>[a-f0-9]+)/orders/(?P<order_uuid>[a-f0-9]+)/$",
        ProviderOfferingViewSet.as_view({"get": "order_detail"}),
        name="marketplace-provider-offering-order-detail",
    ),
]
