from waldur_mastermind.marketplace import (
    consumer_resources,
    marketplace_orders,
    provider_offerings,
    provider_plans,
    provider_resources,
    service_providers,
)
from waldur_mastermind.marketplace.catalog import urls as catalog_urls
from waldur_mastermind.marketplace.resources import urls as resources_urls


def register_in(router):
    from waldur_mastermind.marketplace.accounts import urls as accounts_urls
    from waldur_mastermind.marketplace.api_keys import urls as api_keys_urls
    from waldur_mastermind.marketplace.maintenance import urls as maintenance_urls
    from waldur_mastermind.marketplace.offering_merge import (
        urls as offering_merge_urls,
    )
    from waldur_mastermind.marketplace.offering_templates import (
        urls as offering_templates_urls,
    )
    from waldur_mastermind.marketplace.orders import urls as orders_urls
    from waldur_mastermind.marketplace.posix import urls as posix_urls
    from waldur_mastermind.marketplace.resource_projects import (
        urls as resource_projects_urls,
    )
    from waldur_mastermind.marketplace.s3_browser import urls as s3_browser_urls
    from waldur_mastermind.marketplace.site_agent import urls as site_agent_urls
    from waldur_mastermind.marketplace.software_catalog import (
        urls as software_catalog_urls,
    )
    from waldur_mastermind.marketplace.usage import urls as usage_urls

    service_providers.register_urls(router)
    catalog_urls.register_urls(router)
    provider_offerings.register_urls(router)
    provider_plans.register_urls(router)
    offering_templates_urls.register_urls(router)
    posix_urls.register_urls(router)
    accounts_urls.register_urls(router)
    marketplace_orders.register_urls(router)
    orders_urls.register_urls(router)
    consumer_resources.register_urls(router)
    resources_urls.register_urls(router)
    provider_resources.register_urls(router)
    api_keys_urls.register_urls(router)
    s3_browser_urls.register_urls(router)
    maintenance_urls.register_urls(router)
    site_agent_urls.register_urls(router)
    usage_urls.register_urls(router)
    software_catalog_urls.register_urls(router)
    resource_projects_urls.register_urls(router)
    offering_merge_urls.register_urls(router)


urlpatterns = [
    *catalog_urls.urlpatterns,
    *provider_offerings.urlpatterns,
    *resources_urls.urlpatterns,
]
