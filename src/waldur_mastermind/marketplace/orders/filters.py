import django_filters
from django.db.models import (
    Q,
)

from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
from waldur_core.core.utils import (
    is_uuid_like,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure.managers import (
    get_connected_customers_by_permission,
    get_connected_projects_by_permission,
)
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.catalog.filters import (
    OfferingTypeMultipleChoiceFilter,
)
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.filter_mixins import (
    CATEGORY_OF_ROW_FACET,
    OFFERING_OF_ROW_FACET,
    OFFERING_TYPE_OF_ROW_FACET,
    PARENT_OFFERING_OF_ROW_FACET,
    PROVIDER_OF_ROW_FACET,
    OfferingFilterMixin,
)
from waldur_mastermind.marketplace.managers import (
    get_connected_offerings_by_permission,
    get_connected_provider_customers_by_permission,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources.filters import (
    filter_resources_by_network,
)


def filter_orders_by_resource_visibility(orders, request):
    """Drop the orders whose resource network rules hide from the caller.

    An order names its resource, so it is hidden with it, unless the caller
    sees the resource through the provider resource view, which applies
    neither network rule. Permission narrowing is left to the caller: this only
    removes what the network rules hide.
    """
    user = request.user
    if user.is_staff or user.is_support:
        return orders
    # Only the resources of these orders: both sets end up in an OR, which
    # Postgres runs as subplans collecting their ids, so they are bounded by
    # the caller's orders rather than every resource on the platform.
    candidates = resources_models.Resource.objects.filter(
        pk__in=orders.values("resource_id")
    )
    shown_to_consumer = filter_resources_by_network(candidates, request)
    shown_to_provider = candidates.filter_for_service_provider(user)
    # Through the resource, not the order's own project and offering: they
    # match the resource's today (moving a resource moves its orders), but
    # the rule is about the resource.
    return orders.filter(
        Q(resource__in=shown_to_consumer.values("pk"))
        | Q(resource__in=shown_to_provider.values("pk"))
    )


def filter_orders_awaiting_consumer_approval(queryset, user, staff_sees_all=True):
    """Orders of ``queryset`` waiting for ``user`` to approve as the consumer.

    What the pending confirmations drawer lists (``can_approve_as_consumer``):
    pending-consumer orders of projects where the user holds ORDER.APPROVE on
    the project or its organization. Staff approve every one, so the drawer
    shows them all; ``staff_sees_all=False`` keeps staff to their own roles.
    """
    queryset = queryset.filter(state=OrderStates.PENDING_CONSUMER)
    if user.is_staff and staff_sees_all:
        return queryset
    connected_customers = get_connected_customers_by_permission(
        user, PermissionEnum.APPROVE_ORDER
    )
    connected_projects = get_connected_projects_by_permission(
        user, PermissionEnum.APPROVE_ORDER
    )
    return queryset.filter(
        Q(project__customer__in=connected_customers) | Q(project__in=connected_projects)
    )


def filter_orders_awaiting_provider_approval(queryset, user, staff_sees_all=True):
    """Orders of ``queryset`` waiting for ``user`` to approve as the provider.

    What the pending confirmations drawer lists (``can_approve_as_provider``):
    pending-provider orders for offerings whose provider, or the offering
    itself, the user holds ORDER.APPROVE on. Staff approve every one, so the
    drawer shows them all; ``staff_sees_all=False`` keeps staff to their own
    roles.
    """
    queryset = queryset.filter(state=OrderStates.PENDING_PROVIDER)
    if user.is_staff and staff_sees_all:
        return queryset
    provider_customers = get_connected_provider_customers_by_permission(
        user, PermissionEnum.APPROVE_ORDER
    )
    # The offering's own manager approves its orders as well, as the
    # approve_by_provider action already lets them.
    managed_offerings = get_connected_offerings_by_permission(
        user, PermissionEnum.APPROVE_ORDER
    )
    return queryset.filter(
        Q(offering__customer__in=provider_customers) | Q(offering__in=managed_offerings)
    )


class OrderFilter(
    core_filters.CreatedModifiedFilter, OfferingFilterMixin, django_filters.FilterSet
):
    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by order UUID, slug, project name or resource name",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    offering_type = OfferingTypeMultipleChoiceFilter(
        field_name="offering__type",
        lookup_expr="exact",
        label="Offering type",
        distinct=False,
    )
    category_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-detail",
        field_name="offering__category__uuid",
        label="Category UUID",
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="offering__customer__uuid",
        label="Provider UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    service_manager_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        method="filter_service_manager",
        label="Service manager UUID",
    )
    # A column: no row can repeat, and a DISTINCT over the order list only
    # costs.
    state = core_filters.MappedMultipleChoiceFilter(
        OrderStates.CHOICES, label="Order state", distinct=False
    )
    type = core_filters.MappedMultipleChoiceFilter(
        OrderTypes.CHOICES, label="Order type", distinct=False
    )
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource URL",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    resource_name = django_filters.CharFilter(
        field_name="resource__name", lookup_expr="exact", label="Resource name"
    )
    can_approve_as_consumer = django_filters.BooleanFilter(
        method="filter_can_approve_as_consumer",
        label="Can approve as consumer",
    )
    can_approve_as_provider = django_filters.BooleanFilter(
        method="filter_can_approve_as_provider",
        label="Can approve as provider",
    )
    was_auto_approved = django_filters.BooleanFilter(
        method="filter_was_auto_approved",
        label="Auto-approved",
    )
    from_award = django_filters.BooleanFilter(
        method="filter_from_award",
        label="Placed by a proposal's award",
    )

    o = django_filters.OrderingFilter(
        fields=("created", "consumer_reviewed_at", "cost", "state")
    )

    class Meta:
        model = orders_models.Order
        fields = []

    def filter_query(self, queryset, name, value):
        if is_uuid_like(value):
            if queryset.filter(uuid=value).exists():
                return queryset.filter(uuid=value)

        query = queryset.filter(
            Q(project__name__icontains=value)
            | Q(attributes__name__icontains=value)
            | Q(slug__icontains=value)
        )
        return query

    def filter_can_approve_as_consumer(self, queryset, name, value):
        if value:
            return filter_orders_awaiting_consumer_approval(queryset, self.request.user)
        return queryset.filter(state=OrderStates.PENDING_CONSUMER)

    def filter_can_approve_as_provider(self, queryset, name, value):
        if value:
            return filter_orders_awaiting_provider_approval(queryset, self.request.user)
        return queryset.filter(state=OrderStates.PENDING_PROVIDER)

    def filter_was_auto_approved(self, queryset, name, value):
        # Approved by the project's rule or by the organization's.
        by_rule = Q(auto_approved_by_rule__isnull=False) | Q(
            auto_approved_by_customer_rule__isnull=False
        )
        return queryset.filter(by_rule) if value else queryset.exclude(by_rule)

    def filter_from_award(self, queryset, name, value):
        """Orders an allocation placed to provision an awarded proposal (or
        every other order): the create order of a resource an award item
        points at, as the proposal app tells the award's order apart
        (``awarded_order_refused``). Later orders on that resource -- a
        limit change, the termination -- are ordinary orders."""
        return hooks.filter_orders_from_award(queryset, bool(value))


class ProjectOrderAutoApprovalFilter(django_filters.FilterSet):
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="project__uuid",
        label="Project UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    enabled = django_filters.BooleanFilter()

    class Meta:
        model = orders_models.ProjectOrderAutoApproval
        fields = []


class CustomerOrderAutoApprovalFilter(django_filters.FilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer UUID",
    )
    enabled = django_filters.BooleanFilter()

    class Meta:
        model = orders_models.CustomerOrderAutoApproval
        fields = []


ORDER_FACETS = (
    OFFERING_OF_ROW_FACET,
    PARENT_OFFERING_OF_ROW_FACET,
    PROVIDER_OF_ROW_FACET,
    CATEGORY_OF_ROW_FACET,
    OFFERING_TYPE_OF_ROW_FACET,
    # Orders have no project_name filter.
    Facet(
        "project",
        field="project__uuid",
        label="project__name",
        params=("project_uuid",),
    ),
    Facet(
        "customer",
        field="project__customer__uuid",
        label="project__customer__name",
        params=("customer_uuid",),
    ),
    Facet("state", field="state", params=("state",), choices=OrderStates.CHOICES),
    Facet("type", field="type", params=("type",), choices=OrderTypes.CHOICES),
)
