import datetime
import json

import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Case,
    Count,
    DateField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Least
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters.widgets import BooleanWidget
from rest_framework import exceptions as rf_exceptions
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import filter_contributions
from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
from waldur_core.core.filters import (
    ReviewStateFilter,
)
from waldur_core.core.models import User
from waldur_core.core.utils import (
    get_ip_address,
    is_internal_request,
    is_uuid_like,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    filter_queryset_by_user_ip,
)
from waldur_mastermind.marketplace import billing_mode, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.filter_mixins import (
    CATEGORY_OF_ROW_FACET,
    OFFERING_OF_ROW_FACET,
    OFFERING_TYPE_OF_ROW_FACET,
    PARENT_OFFERING_OF_ROW_FACET,
    PROJECT_CUSTOMER_FACET,
    PROJECT_FACET,
    PROVIDER_OF_ROW_FACET,
    OfferingFilterMixin,
    OfferingTypeCharFilter,
)
from waldur_mastermind.marketplace.managers import (
    ResourceQuerySet,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources.flag_attribution import ATTRIBUTION_KEY


class ResourceAccessSubnetConcealmentFilterBackend(BaseFilterBackend):
    """Hide resources whose offering opted into subnet-based concealment when the
    caller's IP is not covered by the applicable access subnets.

    Mirrors the organization-level ``filter_queryset_by_user_ip`` semantics:
    staff/support bypass the check, and a request whose address cannot be
    determined is outside every subnet. A resource is hidden only when its
    offering enabled ``conceal_subnet_restricted_resources`` AND it is
    restricted (its owning customer has at least one subnet for that offering,
    or the offering has at least one provider-default subnet) AND the caller's
    IP is in neither set.
    The provider defaults widen the allow-list.

    Note the fail-open default this preserves: a customer that has defined no
    subnets for an offering with no provider defaults is not restricted at all.
    Concealment is opt-in by having a list, not by the flag alone.
    """

    FLAG = "conceal_subnet_restricted_resources"

    # What filter_queryset hides, for the API reference. Change the two
    # together.
    access_visibility_note = (
        "An offering set to conceal subnet-restricted resources hides a "
        "resource from callers outside its access subnets, and from callers "
        "whose address cannot be determined, except staff and support."
    )

    def filter_queryset(self, request, queryset, view):
        if self.is_exempt(request):
            return queryset
        return queryset.exclude(self.concealed(get_ip_address(request)))

    @staticmethod
    def is_exempt(request) -> bool:
        """Whether the caller is not checked against the subnets at all."""
        user = request.user
        if user is None or not user.is_authenticated:
            return True
        if user.is_staff or user.is_support:
            return True
        # A processor replaying a view for the user it acts for (an order's
        # creator, say) has no client of its own: the user's own request was
        # already checked, and the replay carries the loopback address.
        return is_internal_request(request)

    @classmethod
    def concealed(cls, user_ip: str | None) -> Q:
        """Matches the marketplace resources concealed from ``user_ip``.

        None, an address that could not be determined, is in no subnet, so
        every restricted resource is concealed from it.
        """
        concealing = Q(
            **{
                "offering__plugin_options__has_key": cls.FLAG,
                f"offering__plugin_options__{cls.FLAG}": True,
            }
        )

        def customer_list(**lookups):
            # Correlated on both columns, so one organization's list never
            # restricts — or admits — another organization's resources of the
            # same offering. A subquery rather than an enumerated set of pairs:
            # the pair count grows with customers x offerings and must not be
            # inlined into the SQL on every resource listing.
            return Exists(
                catalog_models.AccessSubnetOfferingScope.objects.filter(
                    access_subnet__customer_id=OuterRef("project__customer_id"),
                    offering_id=OuterRef("offering_id"),
                    **{
                        f"access_subnet__{key}": value for key, value in lookups.items()
                    },
                )
            )

        # Offerings carrying provider-default subnets: every resource of such an
        # offering is restricted, and checked against those defaults.
        offerings_with_defaults = catalog_models.OfferingAccessSubnet.objects.filter(
            inet__isnull=False,
        ).values_list("offering_id", flat=True)
        restricted = concealing & (
            Q(customer_list(inet__isnull=False))
            | Q(offering_id__in=offerings_with_defaults)
        )
        if not user_ip:
            return restricted
        # Offerings whose provider-default subnets cover the IP.
        offerings_allowing_ip = catalog_models.OfferingAccessSubnet.objects.filter(
            inet__net_contains_or_equals=user_ip,
        ).values_list("offering_id", flat=True)
        allowed = Q(customer_list(inet__net_contains_or_equals=user_ip)) | Q(
            offering_id__in=offerings_allowing_ip
        )
        return restricted & ~allowed


# Plugin models whose objects belong to a marketplace resource's scope without
# being the scope themselves, mapped to (path to the scope, scope model) pairs.
# Filled in by the plugins' marketplace apps; see register_concealment_parent.
_concealment_parents: dict[type, list[tuple[str, type]]] = {}


def register_concealment_parent(model, path: str, scope_model) -> None:
    """Conceal a ``model`` object with the resource whose scope ``path`` reaches.

    ``path`` is a lookup from ``model`` to a ``scope_model`` object, such as
    ``"tenant"`` for an OpenStack network or ``"instance"`` for a volume. A
    model may register several paths; an object is hidden when any of them
    leads to a concealed resource's scope. A null path hides nothing.

    Register only objects that are not marketplace resources themselves. An
    OpenStack instance in a concealed tenant is the scope of its own resource,
    of its own offering, and follows that resource: hiding it with the tenant
    would hide it from the plugin API while the consumer resource view lists
    it.
    """
    _concealment_parents.setdefault(model, []).append((path, scope_model))


class PluginResourceConcealmentFilter(BaseFilterBackend):
    """Offering subnet concealment, applied to the plugin APIs.

    The consumer resource view hides a concealed marketplace resource
    (ResourceAccessSubnetConcealmentFilterBackend); the plugin views serve the
    object behind it, such as an OpenStack instance, and the objects that
    belong to it, such as its volumes. This hides those as well. Registered
    with structure's ExternalResourceVisibilityBackend, so it runs in every view
    that filters with GenericRoleFilter.

    Exempt, as on the consumer resource view: staff and support. A caller who
    sees the marketplace resource through the provider resource view keeps its
    objects, as with orders.
    """

    def filter_queryset(self, request, queryset, view):
        model = getattr(queryset, "model", None)
        if model is None:
            return queryset
        is_scope = issubclass(model, structure_models.BaseResource)
        parents = _concealment_parents.get(model, [])
        if not is_scope and not parents:
            return queryset
        backend = ResourceAccessSubnetConcealmentFilterBackend
        if backend.is_exempt(request):
            return queryset

        concealed = resources_models.Resource.objects.filter(
            backend.concealed(get_ip_address(request))
        )
        # Bounded by the concealed resources, which are few, rather than by
        # every resource the caller provides.
        as_provider = concealed.filter_for_service_provider(request.user)
        concealed = concealed.exclude(pk__in=as_provider.values("pk"))

        def scope_ids(scope_model):
            # Not null: a NULL in the ids would make the NOT IN of the
            # exclude below match nothing, and hide every row.
            return concealed.filter(
                content_type=ContentType.objects.get_for_model(scope_model),
                object_id__isnull=False,
            ).values("object_id")

        hidden = Q(pk__in=scope_ids(model)) if is_scope else Q()
        for path, scope_model in parents:
            hidden |= Q(**{f"{path}__in": scope_ids(scope_model)})
        return queryset.exclude(hidden)


def filter_resources_by_network(resources, request):
    """The resources that network rules leave visible to the caller as a consumer.

    The two rules the consumer resource view applies on top of its permission
    narrowing: the organization's portal network restriction and the offering's
    subnet concealment. Both exempt staff and support, and treat a request
    whose address cannot be determined as outside every subnet.
    """
    resources = filter_queryset_by_user_ip(resources, request)
    return ResourceAccessSubnetConcealmentFilterBackend().filter_queryset(
        request, resources, None
    )


# What filter_resources_by_consumer_access shows; the second sentence is
# filter_queryset_by_user_ip's rule. Change the three together.
CONSUMER_ACCESS_VISIBILITY = (
    f"{ResourceQuerySet.CONSUMER_VISIBILITY} Except to staff and support, an "
    "organization that limits portal access to some networks hides its "
    "resources from callers outside them, and from callers whose address "
    "cannot be determined."
)


def filter_resources_by_consumer_access(queryset, request, read_only=False):
    """The resources of ``queryset`` the caller's consumer roles reach, within
    the organization's network restriction.

    ConsumerResourceViewSet.get_queryset and ManagedRancherViewSet.get_queryset
    start from this; their filter backends then conceal subnet-restricted
    resources. ``read_only`` also lets through the resources an app grants
    read-only access to (see filter_for_service_consumer); pass it only from
    read paths.
    """
    return filter_queryset_by_user_ip(
        queryset.filter_for_service_consumer(request.user, read_only=read_only),
        request,
    )


def filter_resources_for_consumer(queryset, request, view=None, read_only=False):
    """The resources of ``queryset`` that the consumer resource list shows.

    What ConsumerResourceViewSet shows: filter_resources_by_consumer_access,
    which its get_queryset applies, and the subnet concealment of
    ResourceAccessSubnetConcealmentFilterBackend, among its filter backends.
    For views that count or summarize resources rather than list them.
    """
    return ResourceAccessSubnetConcealmentFilterBackend().filter_queryset(
        request,
        filter_resources_by_consumer_access(queryset, request, read_only=read_only),
        view,
    )


def _with_effective_end(queryset):
    """``queryset`` with the date each resource is scheduled to terminate as
    ``_grace_effective_end``: ``Resource.effective_end_date``, evaluated in the
    database. Null when neither the resource nor its project has an end date."""
    # An offering length that is absent, JSON null, or not a whole number of
    # days inherits; disable_grace_period true is 0 only in that case. Only
    # digits are cast, so a value written outside the serializer cannot fail
    # the whole list.
    offering_days = Case(
        When(
            _offering_grace_text__regex=r"^[0-9]{1,9}$",
            then=Cast(F("_offering_grace_text"), IntegerField()),
        ),
        default=None,
        output_field=IntegerField(),
    )
    inherited = Coalesce(
        "project__grace_period_days",
        "project__customer__grace_period_days",
        Value(0),
        output_field=IntegerField(),
    )
    disabled = Q(offering__plugin_options__disable_grace_period=True)
    annotated = queryset.alias(
        _offering_grace_text=KeyTextTransform(
            "grace_period_days", "offering__plugin_options"
        )
    ).alias(_offering_grace_days=offering_days)
    annotated = annotated.alias(
        _project_grace_days=Case(
            When(_offering_grace_days__isnull=False, then=F("_offering_grace_days")),
            When(disabled, then=Value(0)),
            default=inherited,
            output_field=IntegerField(),
        ),
        _resource_grace_days=Case(
            When(_offering_grace_days__isnull=False, then=F("_offering_grace_days")),
            default=Value(0),
            output_field=IntegerField(),
        ),
    )
    one_day = Value(datetime.timedelta(days=1))
    annotated = annotated.alias(
        _project_grace_end=Cast(
            F("project__end_date") + F("_project_grace_days") * one_day,
            output_field=DateField(),
        ),
        _resource_grace_end=Cast(
            F("end_date") + F("_resource_grace_days") * one_day,
            output_field=DateField(),
        ),
    )
    return annotated.alias(
        _grace_effective_end=Least(
            "_project_grace_end",
            "_resource_grace_end",
            output_field=DateField(),
        )
    )


class ResourceFilter(
    OfferingFilterMixin,
    structure_filters.NameFilterSet,
    core_filters.CreatedModifiedFilter,
):
    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by resource UUID, name, slug, backend ID, effective ID, IPs or hypervisor",
    )

    offering_type = OfferingTypeCharFilter(
        field_name="offering__type", label="Offering type"
    )
    offering_billable = django_filters.BooleanFilter(
        field_name="offering__billable", label="Offering billable"
    )
    plan_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-plan-detail", field_name="plan__uuid", label="Plan UUID"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    project_name = django_filters.CharFilter(
        field_name="project__name", label="Project name"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    customer = core_filters.URLFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer URL",
    )
    service_manager_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        method="filter_service_manager",
        label="Service manager UUID",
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
    backend_id = django_filters.CharFilter(label="Backend ID")
    # A column: no row can repeat, and a DISTINCT over the resource list
    # only costs.
    state = core_filters.MappedMultipleChoiceFilter(
        ResourceStates.choices, label="Resource state", distinct=False
    )
    runtime_state = django_filters.CharFilter(
        field_name="backend_metadata__runtime_state", label="Runtime state"
    )
    flavor_name = django_filters.CharFilter(
        field_name="backend_metadata__flavor_name",
        lookup_expr="icontains",
        label="Flavor name",
    )
    image_name = django_filters.CharFilter(
        field_name="backend_metadata__image_name",
        lookup_expr="icontains",
        label="Image name",
    )
    downscaled = django_filters.BooleanFilter(
        field_name="downscaled", label="Downscaled"
    )
    restrict_member_access = django_filters.BooleanFilter(
        field_name="restrict_member_access", label="Restrict member access"
    )
    paused = django_filters.BooleanFilter(field_name="paused", label="Paused")
    is_in_grace_period = django_filters.BooleanFilter(
        method="filter_is_in_grace_period",
        label="In the offering-resolved grace period",
    )
    effective_end_date_before = django_filters.DateFilter(
        method="filter_effective_end_date_before",
        label="Scheduled to terminate on or before",
        help_text=(
            "Resources whose resource_effective_end_date is on or before this "
            "date. A resource without an end date never matches."
        ),
    )
    order_state = core_filters.MappedMultipleChoiceFilter(
        choices=OrderStates.choices,
        field_name="order__state",
        label="Order state",
    )
    visible_to_providers = django_filters.BooleanFilter(
        method="filter_visible_to_providers",
        label="Include only resources visible to service providers",
    )
    lexis_links_supported = django_filters.BooleanFilter(
        method="filter_lexis_links_supported", label="LEXIS links supported"
    )
    visible_to_username = django_filters.CharFilter(
        method="filter_visible_to_username", label="Visible to username"
    )
    offering_shared = django_filters.BooleanFilter(
        field_name="offering__shared", label="Offering shared"
    )
    has_terminate_date = django_filters.BooleanFilter(
        method="filter_has_termination_date", label="Has termination date"
    )
    usage_based = django_filters.BooleanFilter(
        method="filter_usage_based", label="Filter by usage-based offerings"
    )
    limit_based = django_filters.BooleanFilter(
        method="filter_limit_based", label="Filter by limit-based offerings"
    )
    only_limit_based = django_filters.BooleanFilter(
        method="filter_only_limit_based",
        label="Filter resources with only limit-based components",
    )
    only_usage_based = django_filters.BooleanFilter(
        method="filter_only_usage_based",
        label="Filter resources with only usage-based components",
    )
    component_count = django_filters.NumberFilter(
        method="filter_component_count",
        label="Filter by exact number of components",
    )
    limit_component_count = django_filters.NumberFilter(
        method="filter_limit_component_count",
        label="Filter by exact number of limit-based components",
    )
    is_attached = django_filters.BooleanFilter(
        method="filter_is_attached",
        label="Filter by attached state",
    )
    resource_attributes = django_filters.CharFilter(
        method="filter_resource_attributes",
        label="Resource attributes (JSON)",
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("created", "created"),
            ("project__name", "project_name"),
            ("project__customer__name", "customer_name"),
            ("offering__name", "offering_name"),
            ("plan__name", "plan_name"),
            ("backend_id", "backend_id"),
            ("state", "state"),
            ("end_date", "end_date"),
        )
    )

    class Meta:
        model = resources_models.Resource
        fields = []

    def filter_has_termination_date(self, queryset: ResourceQuerySet, name, value):
        return queryset.exclude(end_date__isnull=value)

    def filter_is_in_grace_period(self, queryset, name, value):
        # Same rules as Resource.is_in_grace_period, evaluated in the database.
        today = timezone.localdate()
        annotated = _with_effective_end(queryset)
        project_open = Q(
            project__end_date__lt=today,
            _project_grace_end__gte=today,
            _project_grace_days__gt=0,
        )
        resource_open = Q(
            end_date__lt=today,
            _resource_grace_end__gte=today,
            _resource_grace_days__gt=0,
        )
        matching = annotated.filter(
            (project_open | resource_open) & Q(_grace_effective_end__gte=today)
        )
        if value:
            return matching
        return queryset.exclude(pk__in=matching.values("pk"))

    def filter_effective_end_date_before(self, queryset, name, value):
        return _with_effective_end(queryset).filter(_grace_effective_end__lte=value)

    def filter_resource_attributes(self, queryset, name, value):
        try:
            value = json.loads(value)
        except ValueError:
            raise rf_exceptions.ValidationError(
                _("Filter attribute is not valid json.")
            )

        if not isinstance(value, dict):
            raise rf_exceptions.ValidationError(
                _("Filter attribute should be an dict.")
            )

        for k, v in value.items():
            if k.startswith(ATTRIBUTION_KEY):
                # A match would confirm a policy's limit to a reader the
                # resource itself does not tell it to.
                raise rf_exceptions.ValidationError(
                    _("Resources cannot be filtered by %s.") % ATTRIBUTION_KEY
                )
            if isinstance(v, list):
                queryset = queryset.filter(**{f"attributes__{k}__in": v})
            else:
                queryset = queryset.filter(attributes__contains={k: v})
        return queryset

    def filter_query(self, queryset: ResourceQuerySet, name, value):
        if is_uuid_like(value):
            if queryset.filter(uuid=value).exists():
                return queryset.filter(uuid=value)

        query = queryset.filter(
            Q(name__icontains=value)
            | Q(slug__icontains=value)
            | Q(backend_id__iexact=value)
            | Q(effective_id__iexact=value)
            | Q(backend_metadata__external_ips__icontains=value)
            | Q(backend_metadata__internal_ips__icontains=value)
            | Q(backend_metadata__hypervisor_hostname__icontains=value)
            | Q(backend_metadata__router_fixed_ips__icontains=value)
            | Q(backend_metadata__external_address__icontains=value)
            | Q(backend_metadata__ip_addresses__icontains=value)
        )

        # TODO: Drop union once plugin UUID is deprecated
        if is_uuid_like(value):
            plugin_resources_qs = self.filter_scope_uuid(queryset, name, value)
            if plugin_resources_qs.exists():
                return plugin_resources_qs
            else:
                return query
        else:
            return query

    def filter_scope_uuid(self, queryset: ResourceQuerySet, name, value):
        for offering_type in plugins.manager.get_offering_types():
            resource_model = plugins.manager.get_resource_model(offering_type)

            if not resource_model:
                continue

            try:
                obj = resource_model.objects.get(uuid=value)
                ct = ContentType.objects.get_for_model(resource_model)

                if queryset.filter(content_type=ct, object_id=obj.id).exists():
                    return queryset.filter(content_type=ct, object_id=obj.id)

            except resource_model.DoesNotExist:
                continue

        return queryset.none()

    def filter_lexis_links_supported(self, queryset: ResourceQuerySet, name, value):
        if value:
            return queryset.filter(offering__plugin_options__has_key="heappe_url")
        else:
            return queryset.exclude(offering__plugin_options__has_key="heappe_url")

    def filter_visible_to_username(self, queryset: ResourceQuerySet, name, value):
        if value:
            user = User.objects.filter(username=value).first()

            if not user:
                return queryset.none()

            return queryset.filter_for_service_consumer(user)
        else:
            return queryset

    def filter_usage_based(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset
        if value:
            return queryset.filter(billing_mode.usage_resource_q()).distinct()
        else:
            return queryset.exclude(billing_mode.usage_resource_q()).distinct()

    def filter_limit_based(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset
        if value:
            return queryset.filter(billing_mode.limit_resource_q()).distinct()
        else:
            return queryset.exclude(billing_mode.limit_resource_q()).distinct()

    def filter_only_limit_based(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset

        # Get offering IDs that have only limit-based components
        offering_ids = (
            catalog_models.Offering.objects.annotate(
                total_components=Count("components"),
                limit_components=Count(
                    "components", filter=Q(components__billing_type=BillingTypes.LIMIT)
                ),
            )
            .filter(total_components__gt=0, total_components=F("limit_components"))
            .values_list("id", flat=True)
        )

        if value:
            # Include only resources that have ONLY limit-based components
            return queryset.filter(offering__id__in=offering_ids)
        else:
            # Filter out resources that have ONLY limit-based components
            return queryset.exclude(offering__id__in=offering_ids)

    def filter_only_usage_based(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset

        # Get offering IDs that have only usage-based components
        offering_ids = (
            catalog_models.Offering.objects.annotate(
                total_components=Count("components"),
                usage_components=Count(
                    "components", filter=Q(components__billing_type=BillingTypes.USAGE)
                ),
            )
            .filter(total_components__gt=0, total_components=F("usage_components"))
            .values_list("id", flat=True)
        )

        if value:
            # Include only resources that have ONLY usage-based components
            return queryset.filter(offering__id__in=offering_ids)
        else:
            # Filter out resources that have ONLY usage-based components
            return queryset.exclude(offering__id__in=offering_ids)

    def filter_component_count(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset

        # Get offering IDs that have exactly 'value' number of components
        offering_ids = (
            catalog_models.Offering.objects.annotate(
                component_count=Count("components")
            )
            .filter(component_count=value)
            .values_list("id", flat=True)
        )

        return queryset.filter(offering__id__in=offering_ids)

    def filter_limit_component_count(self, queryset: ResourceQuerySet, name, value):
        if value is None:
            return queryset

        # Get offering IDs that have exactly 'value' number of limit-based components
        offering_ids = (
            catalog_models.Offering.objects.annotate(
                limit_component_count=Count(
                    "components", filter=Q(components__billing_type=BillingTypes.LIMIT)
                )
            )
            .filter(limit_component_count=value)
            .values_list("id", flat=True)
        )

        return queryset.filter(offering__id__in=offering_ids)

    def filter_is_attached(self, queryset: ResourceQuerySet, name, value):
        if value:
            return queryset.filter(backend_metadata__has_key="instance_name")
        return queryset.exclude(backend_metadata__has_key="instance_name")

    def filter_visible_to_providers(self, queryset, name, value):
        if value:
            return queryset.exclude(
                Q(state=ResourceStates.CREATING)
                & Q(
                    order__state__in=[
                        OrderStates.PENDING_CONSUMER,
                        OrderStates.PENDING_PROJECT,
                        OrderStates.PENDING_START_DATE,
                    ]
                )
            )
        return queryset


class ResourceScopeFilterBackend(core_filters.GenericKeyFilterBackend):
    def get_related_models(self):
        return []

    def get_field_name(self):
        return "scope"


def _filter_customers_has_resources(queryset, name, value):
    has_resource = Exists(
        resources_models.Resource.objects.filter(project__customer_id=OuterRef("pk"))
    )
    return queryset.filter(has_resource) if value else queryset.exclude(has_resource)


def _filter_customers_by_service_provider(queryset, name, value):
    return queryset.filter(
        Exists(
            resources_models.Resource.objects.filter(
                project__customer_id=OuterRef("pk"),
                offering__customer__uuid=value,
            )
        )
    )


CUSTOMER_HAS_RESOURCES = filter_contributions.FilterContribution(
    key="resources.customer_has_resources",
    filters={
        "has_resources": django_filters.BooleanFilter(
            widget=BooleanWidget,
            method=_filter_customers_has_resources,
            label="Filter by customers with resources.",
        ),
        "service_provider_uuid": core_filters.RelatedUUIDFilter(
            view_name="marketplace-service-provider-detail",
            method=_filter_customers_by_service_provider,
            label="Filter by service provider UUID.",
        ),
    },
)


def _live_resources():
    return resources_models.Resource.objects.exclude(state=ResourceStates.TERMINATED)


def _filter_offerings_consumer_customer_uuid(queryset, name, value):
    """Offerings the given customer actually consumes.

    Note this is the consumer side: ``customer_uuid`` on ``OfferingFilter``
    matches the *provider* that publishes an offering, and
    ``allowed_customer_uuid`` matches who is permitted to order one. Neither
    answers "which offerings does this organization already hold resources of".

    Terminated resources are excluded, and the offering must have opted into
    access subnets. Both conditions are deliberately the same ones the
    access-subnet serializer enforces on write: without the plugin-option
    check the picker offered offerings whose creation then failed with
    "Access subnets are not enabled for this offering".
    """
    return queryset.filter(
        plugin_options__has_key="enable_resource_access_subnets",
        plugin_options__enable_resource_access_subnets=True,
    ).filter(
        Exists(
            _live_resources().filter(
                offering_id=OuterRef("pk"),
                project__customer__uuid=value,
            )
        )
    )


def _filter_offerings_resource_customer_uuid(queryset, name, value):
    return queryset.filter(
        Exists(
            _live_resources().filter(
                offering_id=OuterRef("pk"),
                project__customer__uuid=value,
            )
        )
    )


def _filter_offerings_resource_project_uuid(queryset, name, value):
    return queryset.filter(
        Exists(
            _live_resources().filter(
                offering_id=OuterRef("pk"),
                project__uuid=value,
            )
        )
    )


OFFERING_RESOURCE_FILTERS = filter_contributions.FilterContribution(
    key="resources.offering_resources",
    filters={
        "consumer_customer_uuid": core_filters.RelatedUUIDFilter(
            view_name="customer-detail",
            method=_filter_offerings_consumer_customer_uuid,
            label="Consumer customer UUID",
        ),
        "resource_customer_uuid": core_filters.RelatedUUIDFilter(
            view_name="customer-detail",
            method=_filter_offerings_resource_customer_uuid,
            label="Resource customer UUID",
        ),
        "resource_project_uuid": core_filters.RelatedUUIDFilter(
            view_name="project-detail",
            method=_filter_offerings_resource_project_uuid,
            label="Resource project UUID",
        ),
    },
)


def _filter_categories_resource_customer_uuid(queryset, name, value):
    return queryset.filter(
        Exists(
            _live_resources().filter(
                offering__category_id=OuterRef("pk"),
                project__customer__uuid=value,
            )
        )
    )


def _filter_categories_resource_project_uuid(queryset, name, value):
    return queryset.filter(
        Exists(
            _live_resources().filter(
                offering__category_id=OuterRef("pk"),
                project__uuid=value,
            )
        )
    )


CATEGORY_RESOURCE_FILTERS = filter_contributions.FilterContribution(
    key="resources.category_resources",
    filters={
        "resource_customer_uuid": core_filters.RelatedUUIDFilter(
            view_name="customer-detail",
            method=_filter_categories_resource_customer_uuid,
            label="Resource customer UUID",
        ),
        "resource_project_uuid": core_filters.RelatedUUIDFilter(
            view_name="project-detail",
            method=_filter_categories_resource_project_uuid,
            label="Resource project UUID",
        ),
    },
)


class ResourceLimitChangeRequestFilter(django_filters.FilterSet):
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="resource__project__customer__uuid",
        label="Customer UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="resource__project__uuid",
        label="Project UUID",
    )
    created_by_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="created_by__uuid",
        label="Created by UUID",
    )
    state = ReviewStateFilter(distinct=False)

    class Meta:
        model = resources_models.ResourceLimitChangeRequest
        fields = []


class ResourceEndDateChangeRequestFilter(django_filters.FilterSet):
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="resource__project__customer__uuid",
        label="Customer UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="resource__project__uuid",
        label="Project UUID",
    )
    # An external approval system watches the offerings it is configured for, so
    # it needs to ask for requests one offering at a time, the way it already
    # does for orders.
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="resource__offering__uuid",
        label="Offering UUID",
    )
    created_by_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="created_by__uuid",
        label="Created by UUID",
    )
    state = ReviewStateFilter(distinct=False)

    class Meta:
        model = resources_models.ResourceEndDateChangeRequest
        fields = []


RESOURCE_FACETS = (
    OFFERING_OF_ROW_FACET,
    PARENT_OFFERING_OF_ROW_FACET,
    PROVIDER_OF_ROW_FACET,
    CATEGORY_OF_ROW_FACET,
    OFFERING_TYPE_OF_ROW_FACET,
    PROJECT_CUSTOMER_FACET,
    PROJECT_FACET,
    Facet("plan", field="plan__uuid", label="plan__name", params=("plan_uuid",)),
    Facet("state", field="state", params=("state",), choices=ResourceStates.choices),
    Facet(
        "runtime_state",
        field="backend_metadata__runtime_state",
        params=("runtime_state",),
    ),
)
