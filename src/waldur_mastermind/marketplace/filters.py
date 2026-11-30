from waldur_core.structure import filters as structure_filters
from waldur_mastermind.marketplace.catalog.filters import (  # noqa: F401
    OFFERING_FACETS,
    AttributeFilter,
    AttributeOptionFilter,
    CategoryColumnFilter,
    CategoryFilter,
    CategoryGroupFilter,
    CustomerServiceProviderFilter,
    ExternalOfferingFilterBackend,
    OfferingAccessSubnetFilter,
    OfferingCustomersFilterBackend,
    OfferingFileFilter,
    OfferingFilter,
    OfferingGroupFilter,
    OfferingImportableFilterBackend,
    OfferingPermissionFilter,
    OfferingRoleFilter,
    OfferingTermsOfServiceFilter,
    OfferingTypeMultipleChoiceFilter,
    PlanComponentFilter,
    PlanFilter,
    ProviderOfferingPlanFilterBackend,
    ProviderPlanFilterBackend,
    ScreenshotFilter,
    SectionFilter,
    ServiceProviderFilter,
    ServiceProviderOfferingFilter,
    TagFilter,
    UserOfferingConsentFilter,
    user_extra_query,
)
from waldur_mastermind.marketplace.orders.filters import (  # noqa: F401
    ORDER_FACETS,
    OrderFilter,
    ProjectOrderAutoApprovalFilter,
    filter_orders_awaiting_consumer_approval,
    filter_orders_awaiting_provider_approval,
    filter_orders_by_resource_visibility,
)
from waldur_mastermind.marketplace.resources.filters import (  # noqa: F401
    CONSUMER_ACCESS_VISIBILITY,
    RESOURCE_FACETS,
    CustomerResourceFilter,
    PluginResourceConcealmentFilter,
    ResourceAccessSubnetConcealmentFilterBackend,
    ResourceEndDateChangeRequestFilter,
    ResourceFilter,
    ResourceLimitChangeRequestFilter,
    ResourceScopeFilterBackend,
    _concealment_parents,
    filter_resources_by_consumer_access,
    filter_resources_by_network,
    filter_resources_for_consumer,
    register_concealment_parent,
)

from .filter_mixins import (  # noqa: F401
    CATEGORY_OF_ROW_FACET,
    OFFERING_OF_ROW_FACET,
    OFFERING_TYPE_OF_ROW_FACET,
    OFFERING_USER_FACETS,
    PARENT_OFFERING_OF_ROW_FACET,
    PROJECT_CUSTOMER_FACET,
    PROJECT_FACET,
    PROVIDER_OF_ROW_FACET,
    CharInFilter,
    OfferingFilterMixin,
    OfferingTypeCharFilter,
)

structure_filters.ExternalCustomerFilterBackend.register(CustomerResourceFilter())


structure_filters.ExternalResourceVisibilityBackend.register(
    PluginResourceConcealmentFilter()
)


structure_filters.ExternalCustomerFilterBackend.register(
    ServiceProviderOfferingFilter()
)


structure_filters.ExternalCustomerFilterBackend.register(
    CustomerServiceProviderFilter()
)


structure_filters.UserFilterBackend.register_extra_query(user_extra_query)


from waldur_mastermind.marketplace.accounts.filters import (  # noqa: E402, F401
    BaseScopedServiceAccountFilter,
    CourseAccountFilter,
    CustomerServiceAccountFilter,
    OfferingUserChecklistCompletionsFilter,
    OfferingUserFilter,
    ProjectServiceAccountFilter,
    RobotAccountFilter,
    ServiceProviderAccountFilter,
)
from waldur_mastermind.marketplace.api_keys.filters import (  # noqa: E402, F401
    ResourceApiKeyFilter,
)
from waldur_mastermind.marketplace.maintenance.filters import (  # noqa: E402, F401
    MaintenanceAnnouncementFilter,
    MaintenanceAnnouncementOfferingTemplateFilter,
    MaintenanceAnnouncementTemplateFilter,
    MaintenanceOrderingFilter,
    annotate_timing_deltas,
)
from waldur_mastermind.marketplace.offering_merge.filters import (  # noqa: E402, F401
    OfferingMergeFilter,
)
from waldur_mastermind.marketplace.offering_templates.filters import (  # noqa: E402, F401
    OfferingTemplateFilter,
)
from waldur_mastermind.marketplace.posix.filters import (  # noqa: E402, F401
    PosixIdentityFilter,
    PosixIdPoolFilter,
    ServiceProviderProjectGroupFilter,
)
from waldur_mastermind.marketplace.resource_projects.filters import (  # noqa: E402, F401
    ResourceProjectFilter,
)
from waldur_mastermind.marketplace.site_agent.filters import (  # noqa: E402, F401
    BackendResourceFilter,
    BackendResourceRequestFilter,
    IntegrationStatusFilter,
)
from waldur_mastermind.marketplace.slurm_qos.filters import (  # noqa: E402, F401
    OfferingPartitionFilter,
)
from waldur_mastermind.marketplace.software_catalog.filters import (  # noqa: E402, F401
    SOFTWARE_PACKAGE_FACETS,
    OfferingSoftwareCatalogFilter,
    SoftwareCatalogFilter,
    SoftwarePackageFilter,
    SoftwareTargetFilter,
    SoftwareVersionFilter,
)
from waldur_mastermind.marketplace.usage.filters import (  # noqa: E402, F401
    CategoryComponentUsageFilter,
    CategoryComponentUsageScopeFilterBackend,
    CategoryComponentUsageVisibilityFilterBackend,
    ComponentUsageFilter,
    ComponentUsageMonthlyFilter,
    ComponentUserUsageFilter,
    ComponentUserUsageLimitFilter,
)
