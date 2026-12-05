"""Marketplace statistics and reporting: read-only aggregates across domains.

Response serializers for ``StatsViewSet``. Class names are part of the OpenAPI
contract (they become schema component and SDK type names), so keep them.
"""

from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.shared.fields import LimitValueField


class OfferingStateCounterSerializer(serializers.Serializer):
    state = serializers.CharField()
    count = serializers.IntegerField()


class OfferingStateCountersSerializer(serializers.Serializer):
    resources = OfferingStateCounterSerializer(many=True)
    users = OfferingStateCounterSerializer(many=True)


class ServiceProviderStatisticsSerializer(serializers.Serializer):
    active_campaigns = serializers.IntegerField(
        read_only=True, help_text="Number of active campaigns"
    )
    current_customers = serializers.IntegerField(
        read_only=True, help_text="Number of current customers"
    )
    customers_number_change = serializers.IntegerField(
        read_only=True, help_text="Change in number of customers"
    )
    active_resources = serializers.IntegerField(
        read_only=True, help_text="Number of active resources"
    )
    resources_number_change = serializers.IntegerField(
        read_only=True, help_text="Change in number of resources"
    )
    active_and_paused_offerings = serializers.IntegerField(
        read_only=True, help_text="Number of active and paused offerings"
    )
    unresolved_tickets = serializers.IntegerField(
        read_only=True, help_text="Number of unresolved support tickets"
    )
    pending_orders = serializers.IntegerField(
        read_only=True, help_text="Number of pending orders"
    )
    erred_resources = serializers.IntegerField(
        read_only=True, help_text="Number of resources in error state"
    )


class UserAuthMethodCountSerializer(serializers.Serializer):
    method = serializers.CharField(help_text="Authentication method")
    count = serializers.IntegerField(help_text="Number of users")


class UserIdentitySourceCountSerializer(serializers.Serializer):
    identity_source = serializers.CharField(help_text="Identity source")
    count = serializers.IntegerField(help_text="Number of users")


class UserOrganizationCountSerializer(serializers.Serializer):
    organization = serializers.CharField(help_text="Organization name")
    count = serializers.IntegerField(help_text="Number of users")


class UserAffiliationCountSerializer(serializers.Serializer):
    affiliation = serializers.CharField(help_text="Affiliation name")
    count = serializers.IntegerField(help_text="Number of users")


class UserAffiliationDetailSerializer(serializers.Serializer):
    affiliation = serializers.CharField(help_text="Raw affiliation URN")
    organization = serializers.CharField(allow_null=True)
    country = serializers.CharField(allow_null=True, help_text="ISO country code")
    category = serializers.CharField()
    identifier = serializers.CharField(allow_null=True)
    count = serializers.IntegerField(help_text="Number of users")


class UserOrganizationTypeCountSerializer(serializers.Serializer):
    organization_type = serializers.CharField(
        help_text="Organization type (SCHAC URN)", allow_null=True
    )
    count = serializers.IntegerField(help_text="Number of users")


class UserJobTitleCountSerializer(serializers.Serializer):
    job_title = serializers.CharField(help_text="Job title", allow_null=True)
    count = serializers.IntegerField(help_text="Number of users")


class OfferingCostSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        source="resource__offering__uuid", help_text="UUID of the offering"
    )
    offering_name = serializers.CharField(
        source="resource__offering__name", help_text="Name of the offering"
    )
    cost = serializers.FloatField(help_text="Total cost for the offering")


class CountStatsSerializer(serializers.Serializer):
    name = serializers.SerializerMethodField(help_text="Name from the record")
    uuid = serializers.SerializerMethodField(help_text="UUID from the record")
    count = serializers.SerializerMethodField(help_text="Count value from the record")

    def _get_value(self, record, name):
        for k in record.keys():
            if name in k:
                return record[k]

    def get_name(self, record) -> str:
        return self._get_value(record, "name")

    def get_uuid(self, record) -> str:
        return self._get_value(record, "uuid")

    def get_count(self, record) -> int:
        return self._get_value(record, "count")


class OfferingStatsCounterSerializer(serializers.Serializer):
    category_uuid = serializers.UUIDField(help_text="UUID of the category")
    category_title = serializers.CharField(help_text="Title of the category")
    service_provider_name = serializers.CharField(
        help_text="Name of the service provider"
    )
    service_provider_uuid = serializers.UUIDField(
        help_text="UUID of the service provider"
    )
    count = serializers.IntegerField(help_text="Number of offerings")


class UserNationalityStatsSerializer(serializers.Serializer):
    nationality = serializers.CharField(help_text="Nationality code")
    count = serializers.IntegerField(help_text="Number of users")


class UserResidenceCountryStatsSerializer(serializers.Serializer):
    country_of_residence = serializers.CharField(help_text="Country of residence code")
    count = serializers.IntegerField(help_text="Number of users")


class ProjectCreationTrendSerializer(serializers.Serializer):
    """Monthly creation trend data point."""

    month = serializers.CharField(help_text="Month in YYYY-MM format")
    count = serializers.IntegerField(help_text="Number of items created")


class TopServiceProviderByResourcesSerializer(serializers.Serializer):
    """Service provider ranked by active resource count."""

    customer_uuid = serializers.UUIDField(help_text="UUID of the service provider")
    customer_name = serializers.CharField(help_text="Name of the service provider")
    resources_count = serializers.IntegerField(help_text="Number of active resources")
    projects_count = serializers.IntegerField(help_text="Number of distinct projects")


class MarketplaceCustomerStatsSerializer(CountStatsSerializer):
    abbreviation = serializers.SerializerMethodField(
        help_text="Customer abbreviation from the record"
    )

    def get_abbreviation(self, record) -> str:
        return self._get_value(record, "abbreviation")


class CustomerOecdCodeStatsSerializer(MarketplaceCustomerStatsSerializer):
    oecd = serializers.CharField(source="oecd_fos_2007_name")


class CustomerIndustryFlagStatsSerializer(MarketplaceCustomerStatsSerializer):
    is_industry = serializers.CharField(help_text="Industry classification flag")


class OfferingCountryStatsSerializer(serializers.Serializer):
    country = serializers.CharField(
        source="offering__country", help_text="Country code of the offering"
    )
    count = serializers.IntegerField(help_text="Number of offerings in this country")


class BaseServiceProviderStatsSerializer(serializers.Serializer):
    service_provider_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the service provider"
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the customer"
    )
    customer_name = serializers.CharField(
        read_only=True, help_text="Name of the customer"
    )
    customer_organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the customer's organization group"
    )
    customer_organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the customer's organization group"
    )
    count = serializers.IntegerField(read_only=True, help_text="Count value")


class CountUsersOfServiceProvidersSerializer(BaseServiceProviderStatsSerializer):
    pass


class CountProjectsOfServiceProvidersSerializer(BaseServiceProviderStatsSerializer):
    pass


class CountProjectsOfServiceProvidersGroupedByOecdSerializer(
    BaseServiceProviderStatsSerializer
):
    oecd_fos_2007_name = serializers.CharField(read_only=True)


class BaseNestedLimitsSerializer(serializers.Serializer):
    limits = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of resource limits by category and component type",
    )


class ProjectsLimitsGroupedByOecdSerializer(BaseNestedLimitsSerializer):
    pass


class ProjectsLimitsGroupedByIndustryFlagSerializer(BaseNestedLimitsSerializer):
    pass


class CountUniqueUsersConnectedWithActiveResourcesOfServiceProviderSerializer(
    serializers.Serializer
):
    customer_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the customer"
    )
    customer_name = serializers.CharField(
        read_only=True, help_text="Name of the customer"
    )
    count_users = serializers.IntegerField(
        read_only=True, help_text="Number of unique users"
    )


class OfferingStatsSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Number of resources for the offering")
    name = serializers.CharField(
        source="offering__name", help_text="Name of the offering"
    )
    uuid = serializers.CharField(
        source="offering__uuid", help_text="UUID of the offering"
    )
    country = serializers.CharField(
        source="offering__country", help_text="Country of the offering"
    )


class CustomerMemberCountSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the customer")
    name = serializers.CharField(read_only=True, help_text="Name of the customer")
    abbreviation = serializers.CharField(
        read_only=True, help_text="Abbreviation of the customer"
    )
    count = serializers.IntegerField(read_only=True, help_text="Number of members")
    has_resources = serializers.BooleanField(
        read_only=True, help_text="Whether the customer has resources"
    )


class ProviderResourceTopOfferingSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    count = serializers.IntegerField()


class ProviderResourceMonthlySerializer(serializers.Serializer):
    month = serializers.CharField()
    count = serializers.IntegerField()


class ProviderResourceStatsSerializer(serializers.Serializer):
    """Resource statistics for a service provider."""

    total = serializers.IntegerField(help_text="Total number of resources")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Resource counts grouped by state",
    )
    by_offering = ProviderResourceTopOfferingSerializer(
        many=True,
        help_text="Resource counts grouped by offering",
    )
    monthly = ProviderResourceMonthlySerializer(
        many=True,
        help_text="Monthly resource counts",
    )


class ProviderCustomerTopRevenueSerializer(serializers.Serializer):
    customer_uuid = serializers.UUIDField()
    customer_name = serializers.CharField()
    revenue = serializers.DecimalField(max_digits=20, decimal_places=2, allow_null=True)


class ProviderCustomerTopResourceSerializer(serializers.Serializer):
    customer_uuid = serializers.UUIDField()
    customer_name = serializers.CharField()
    resource_count = serializers.IntegerField()


class ProviderCustomerMonthlySerializer(serializers.Serializer):
    month = serializers.CharField()
    customer_count = serializers.IntegerField()


class ProviderCustomerStatsSerializer(serializers.Serializer):
    """Customer statistics for a service provider."""

    total = serializers.IntegerField(help_text="Total number of customers")
    new_this_month = serializers.IntegerField(help_text="New customers this month")
    top_by_revenue = ProviderCustomerTopRevenueSerializer(
        many=True,
        help_text="Top customers by revenue",
    )
    top_by_resources = ProviderCustomerTopResourceSerializer(
        many=True,
        help_text="Top customers by resource count",
    )
    monthly = ProviderCustomerMonthlySerializer(
        many=True,
        help_text="Monthly customer counts",
    )


class ProviderOfferingPlanStatsSerializer(serializers.Serializer):
    plan_uuid = serializers.UUIDField()
    plan_name = serializers.CharField()
    usage = serializers.IntegerField()
    limit = serializers.IntegerField(allow_null=True)
    utilization = serializers.FloatField(allow_null=True)


class ProviderOfferingStatsItemSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    category_name = serializers.CharField()
    state = serializers.CharField()
    active_resources = serializers.IntegerField()
    total_resources = serializers.IntegerField()
    revenue = serializers.DecimalField(max_digits=20, decimal_places=2, allow_null=True)
    plans = ProviderOfferingPlanStatsSerializer(many=True)


class ProviderOfferingStatsSerializer(serializers.Serializer):
    """Offering performance statistics for a service provider."""

    offerings = ProviderOfferingStatsItemSerializer(
        many=True,
        help_text="Offering statistics including resources, revenue, and utilization",
    )


class OfferingCostsSummarySerializer(serializers.Serializer):
    """Summary statistics for offering costs."""

    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Total cost of all active resources across all offerings",
    )
    offering_count = serializers.IntegerField(
        help_text="Number of offerings with active resources"
    )
    average_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Average cost per offering",
    )


class CustomerMemberSummarySerializer(serializers.Serializer):
    """Summary statistics for customer members."""

    total_organizations = serializers.IntegerField(
        help_text="Total number of organizations"
    )
    total_members = serializers.IntegerField(
        help_text="Total number of members across all organizations"
    )
    organizations_with_resources = serializers.IntegerField(
        help_text="Number of organizations with active resources"
    )
    average_members_per_org = serializers.IntegerField(
        help_text="Average number of members per organization"
    )


class ProjectClassificationSummarySerializer(serializers.Serializer):
    """Summary statistics for project classification."""

    total_projects = serializers.IntegerField(help_text="Total number of projects")
    academic_projects = serializers.IntegerField(
        help_text="Number of academic projects (industry_flag=False)"
    )
    industry_projects = serializers.IntegerField(
        help_text="Number of industry projects (industry_flag=True)"
    )


class OpenStackInstanceReportSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="Instance UUID")
    name = serializers.CharField(help_text="Instance name")
    created = serializers.DateTimeField(help_text="Creation timestamp")
    cores = serializers.IntegerField(help_text="Number of vCPUs")
    ram = serializers.IntegerField(help_text="RAM in MiB")
    disk = serializers.IntegerField(help_text="Root disk in MiB")
    flavor_name = serializers.CharField(help_text="Flavor name")
    flavor_disk = serializers.IntegerField(help_text="Flavor disk in MiB")
    image_name = serializers.CharField(help_text="Image name")
    hypervisor_hostname = serializers.CharField(help_text="Hypervisor hostname")
    runtime_state = serializers.CharField(
        help_text="Runtime state (e.g. ACTIVE, SHUTOFF)"
    )
    state = serializers.CharField(help_text="Provisioning state")
    availability_zone_name = serializers.CharField(
        allow_null=True, help_text="Availability zone name"
    )
    start_time = serializers.DateTimeField(
        allow_null=True, help_text="Last start time of the VM"
    )
    service_settings_uuid = serializers.UUIDField(help_text="Cluster UUID")
    service_settings_name = serializers.CharField(help_text="Cluster name")
    tenant_uuid = serializers.UUIDField(help_text="Tenant UUID")
    tenant_name = serializers.CharField(help_text="Tenant name")
    project_uuid = serializers.UUIDField(help_text="Project UUID")
    project_name = serializers.CharField(help_text="Project name")
    customer_uuid = serializers.UUIDField(help_text="Customer UUID")
    customer_name = serializers.CharField(help_text="Customer name")
    customer_abbreviation = serializers.CharField(help_text="Customer abbreviation")
    volume_count = serializers.IntegerField(help_text="Number of attached volumes")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    floating_ip_count = serializers.IntegerField(help_text="Number of floating IPs")
    port_count = serializers.IntegerField(help_text="Number of ports")
    internal_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of internal IP addresses"
    )
    external_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of external IP addresses"
    )


class OpenStackInstanceAggregateSerializer(serializers.Serializer):
    group_key = serializers.CharField(help_text="Group key value")
    group_label = serializers.CharField(help_text="Human-readable group label")
    instance_count = serializers.IntegerField(help_text="Number of instances")
    total_cores = serializers.IntegerField(help_text="Total vCPUs")
    total_ram_mb = serializers.IntegerField(help_text="Total RAM in MiB")
    total_disk_mb = serializers.IntegerField(help_text="Total disk in MiB")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    total_floating_ips = serializers.IntegerField(
        help_text="Total number of floating IPs"
    )


class ComponentUsagesStatsSerializer(serializers.Serializer):
    usage = serializers.DecimalField(
        decimal_places=2, max_digits=20, help_text="Total usage amount"
    )
    offering_uuid = serializers.UUIDField(
        source="resource__offering__uuid", help_text="UUID of the offering"
    )
    component_type = serializers.CharField(
        source="component__type", help_text="Type of the component"
    )
    offering_country = serializers.CharField(
        read_only=True, help_text="Country of the offering"
    )
    organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the organization group"
    )
    organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the organization group"
    )


class ComponentUsagesPerMonthStatsSerializer(ComponentUsagesStatsSerializer):
    month = serializers.IntegerField(
        source="billing_period__month", help_text="Month of the billing period"
    )
    year = serializers.IntegerField(
        source="billing_period__year", help_text="Year of the billing period"
    )


class ComponentUsagesPerProjectSerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(help_text="UUID of the project")
    component_type = serializers.CharField(help_text="Type of the component")
    usage = serializers.IntegerField(
        read_only=True, help_text="Total usage for the component"
    )


class BaseNestedUsagesSerializer(serializers.Serializer):
    usages = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of usage values by category and component type",
    )


class ProjectsUsagesGroupedByOecdSerializer(BaseNestedUsagesSerializer):
    pass


class ProjectsUsagesGroupedByIndustryFlagSerializer(BaseNestedUsagesSerializer):
    pass


class ResourceMissingUsageSerializer(serializers.ModelSerializer):
    """Serializer for resources with missing usage reports."""

    state = serializers.CharField(read_only=True, source="get_state_display")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid")
    provider_name = serializers.ReadOnlyField(source="offering.customer.name")
    provider_uuid = serializers.ReadOnlyField(source="offering.customer.uuid")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.ReadOnlyField(source="project.customer.uuid")
    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.ReadOnlyField(source="project.uuid")
    last_usage_date = serializers.DateTimeField(
        allow_null=True, help_text="Date of the last usage report"
    )
    days_since_last_report = serializers.SerializerMethodField(
        help_text="Number of days since last usage report"
    )

    class Meta:
        model = resources_models.Resource
        fields = (
            "uuid",
            "name",
            "state",
            "created",
            "offering_name",
            "offering_uuid",
            "provider_name",
            "provider_uuid",
            "customer_name",
            "customer_uuid",
            "project_name",
            "project_uuid",
            "last_usage_date",
            "days_since_last_report",
        )

    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "offering",
            "offering__customer",
            "project",
            "project__customer",
        )

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_days_since_last_report(self, resource):
        if resource.last_usage_date:
            return (timezone.now() - resource.last_usage_date).days
        return None

    def get_name(self, resource):
        return resource.name or "Unnamed Resource"


class ResourceUsageByOrgTypeSerializer(serializers.Serializer):
    """Resource usage grouped by creator's organization type."""

    organization_type = serializers.CharField(
        allow_null=True, help_text="SCHAC organization type URN"
    )
    component_type = serializers.CharField(help_text="Component type (e.g., cpu, gpu)")
    usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage for this component"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class ResourceUsageByCustomerSerializer(serializers.Serializer):
    """Full resource breakdown per customer."""

    customer_uuid = serializers.UUIDField(help_text="UUID of the customer")
    customer_name = serializers.CharField(help_text="Name of the customer")
    customer_abbreviation = serializers.CharField(
        allow_null=True, help_text="Abbreviation of the customer"
    )
    resources_ok = serializers.IntegerField(help_text="Number of OK resources")
    resources_erred = serializers.IntegerField(help_text="Number of erred resources")
    resources_total = serializers.IntegerField(
        help_text="Total number of active resources"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost of resources"
    )
    usages = serializers.DictField(
        child=serializers.DecimalField(max_digits=20, decimal_places=2),
        help_text="Component usages keyed by component type",
    )
    limits = serializers.DictField(
        child=LimitValueField(),
        help_text="Resource limits keyed by limit name",
    )


class ResourceUsageByAffiliationSerializer(serializers.Serializer):
    """Resource usage grouped by creator's affiliation."""

    affiliation = serializers.CharField(help_text="User affiliation value")
    component_type = serializers.CharField(help_text="Component type")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class AggregatedUsageTrendSerializer(serializers.Serializer):
    """Aggregated usage data per month for trends reporting."""

    period = serializers.CharField(help_text="Period in YYYY-MM format")
    year = serializers.IntegerField(help_text="Year")
    month = serializers.IntegerField(help_text="Month (1-12)")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage across all components"
    )
    resource_count = serializers.IntegerField(
        help_text="Number of distinct resources with usage"
    )
    component_count = serializers.IntegerField(
        help_text="Number of component usage records"
    )


class ResourcesLimitsSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the offering"
    )
    name = serializers.CharField(read_only=True, help_text="Name of the limit")
    value = serializers.IntegerField(read_only=True, help_text="Limit value")
    offering_country = serializers.CharField(
        read_only=True, help_text="Country of the offering"
    )
    organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the organization group"
    )
    organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the organization group"
    )


class ResourceProvisioningStatsSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the offering"
    )
    offering_name = serializers.CharField(
        read_only=True, help_text="Name of the offering"
    )
    service_provider_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the service provider"
    )
    service_provider_name = serializers.CharField(
        read_only=True, help_text="Name of the service provider"
    )
    provisioning_count = serializers.IntegerField(
        read_only=True, help_text="Total finished provisioning attempts (DONE + ERRED)"
    )
    provisioning_success_count = serializers.IntegerField(
        read_only=True, help_text="Total successful provisioning attempts (DONE)"
    )
    provisioning_error_count = serializers.IntegerField(
        read_only=True, help_text="Total failed provisioning attempts (ERRED)"
    )
    provisioning_in_progress_count = serializers.IntegerField(
        read_only=True, help_text="Total currently in-progress provisioning attempts"
    )
    provisioning_success_rate = serializers.FloatField(
        read_only=True, help_text="Rate of successful provisioning (0.0 to 1.0)"
    )
    avg_provisioning_duration = serializers.FloatField(
        read_only=True,
        help_text="Average duration in seconds from Executing to Terminal state",
    )
    avg_pending_duration = serializers.FloatField(
        read_only=True,
        help_text="Average duration in seconds from Creation to Executing state",
    )


class ResourcesGeographySummarySerializer(serializers.Serializer):
    """Summary statistics for resource geographic distribution."""

    total_resources = serializers.IntegerField(
        help_text="Total number of active resources"
    )
    countries_count = serializers.IntegerField(
        help_text="Number of countries with active resources"
    )
    org_groups_count = serializers.IntegerField(
        help_text="Number of organization groups with active resources"
    )
    offerings_count = serializers.IntegerField(
        help_text="Number of offerings with active resources"
    )


class DailyOrderStatsSerializer(serializers.Serializer):
    """Serializer for daily aggregated order statistics."""

    date = serializers.DateField(help_text="Date of the statistics")
    total = serializers.IntegerField(help_text="Total number of orders")
    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "Total cost of orders. A renewal counts its charge; a limit change"
            " of prepaid components quoted on the order counts its one-off"
            " prepaid charge (negative for a credit) plus the estimated change"
            " of the recurring cost of its other components."
        ),
    )
    revenue = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "Revenue from create/update orders."
            " A renewal counts its charge; a limit change of prepaid components"
            " quoted on the order counts its one-off prepaid charge (negative"
            " for a credit) plus the estimated change of the recurring cost of"
            " its other components."
        ),
    )
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Order counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Order counts grouped by type",
    )


class OrderStatsSummarySerializer(serializers.Serializer):
    """Serializer for order summary statistics."""

    total = serializers.IntegerField(help_text="Total number of orders")
    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "Total cost of orders. A renewal counts its charge; a limit change"
            " of prepaid components quoted on the order counts its one-off"
            " prepaid charge (negative for a credit) plus the estimated change"
            " of the recurring cost of its other components."
        ),
    )
    total_revenue = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "Total revenue from create/update orders."
            " A renewal counts its charge; a limit change of prepaid components"
            " quoted on the order counts its one-off prepaid charge (negative"
            " for a credit) plus the estimated change of the recurring cost of"
            " its other components."
        ),
    )
    pending = serializers.IntegerField(help_text="Number of pending orders")
    executing = serializers.IntegerField(help_text="Number of executing orders")
    done = serializers.IntegerField(help_text="Number of completed orders")
    erred = serializers.IntegerField(help_text="Number of erred orders")
    canceled = serializers.IntegerField(help_text="Number of canceled orders")
    rejected = serializers.IntegerField(help_text="Number of rejected orders")


class OrderStatsResponseSerializer(serializers.Serializer):
    """Comprehensive order statistics response."""

    summary = OrderStatsSummarySerializer(help_text="Summary statistics")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total order counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total order counts grouped by type",
    )
    daily = DailyOrderStatsSerializer(many=True, help_text="Daily breakdown")
