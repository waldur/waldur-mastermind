"""Who may read the statistics of an offering or a service provider."""

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory, readable_by_support
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions

# The same check as the offering's component statistics in the catalog.
OFFERING_STATE_COUNTERS = catalog_permissions.OFFERING_STATISTICS_PERMISSIONS

# The provider's statistics, held on its organization or the ServiceProvider
# record behind it. Global support reads them too.
OFFERING_STATISTICS = [
    readable_by_support(
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
            catalog_permissions.OFFERING_PROVIDER_SOURCES,
        )
    )
]

# The same, asked of the service provider itself.
SERVICE_PROVIDER_STATISTICS = [
    readable_by_support(
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
            catalog_permissions.SERVICE_PROVIDER_SOURCES,
        )
    )
]
