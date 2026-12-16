import json

import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Exists,
    OuterRef,
    Q,
    QuerySet,
)
from django.utils.translation import gettext_lazy as _
from django_filters.widgets import BooleanWidget
from drf_spectacular.plumbing import build_parameter_type
from drf_spectacular.utils import OpenApiParameter
from rest_framework import exceptions as rf_exceptions
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
from waldur_core.core.filters import (
    LooseMultipleChoiceFilter,
    get_generic_field_filter,
)
from waldur_core.core.utils import (
    is_uuid_like,
)
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import TYPE_MAP, PermissionEnum, RoleEnum
from waldur_core.permissions.filters import UserPermissionFilter
from waldur_core.permissions.models import UserRole
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
    get_project_users,
)
from waldur_mastermind.marketplace import hooks, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources, provider_accounts
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    expand_offering_types,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.filter_mixins import (
    OfferingFilterMixin,
)
from waldur_mastermind.marketplace.managers import (
    OfferingQuerySet,
    get_connected_offerings,
    get_connected_provider_customers_by_permission,
    get_connected_serviceproviders,
)


class OfferingTypeMultipleChoiceFilter(LooseMultipleChoiceFilter):
    """Offering type filter that matches every name of the requested types.

    ``?type=Marketplace.Slurm`` keeps returning site-agent offerings after the
    type was renamed, instead of an empty list.
    """

    def filter(self, qs, value):
        if value:
            value = expand_offering_types(value)
        return super().filter(qs, value)


class ServiceProviderFilter(
    core_filters.CreatedModifiedFilter,
    django_filters.FilterSet,
):
    customer = core_filters.URLFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer URL",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )
    customer_keyword = django_filters.CharFilter(
        method="filter_customer_keyword",
        label="Customer keyword (name, abbreviation or native name)",
    )
    o = django_filters.OrderingFilter(fields=(("customer__name", "customer_name"),))

    class Meta:
        model = catalog_models.ServiceProvider
        fields = []

    def filter_customer_keyword(self, queryset, name, value):
        return queryset.filter(
            Q(customer__name__icontains=value)
            | Q(customer__abbreviation__icontains=value)
            | Q(customer__native_name__icontains=value)
        )


class TagFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    created_by = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="created_by__uuid"
    )

    class Meta:
        model = catalog_models.Tag
        fields = ["name"]


class OfferingFilter(
    core_filters.CreatedModifiedFilter,
    structure_filters.NameFilterSet,
    django_filters.FilterSet,
):
    class Meta:
        model = catalog_models.Offering
        fields = []

    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    customer = core_filters.URLFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer URL",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )
    allowed_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_allowed_customer",
        label="Allowed customer UUID",
    )
    consumer_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_consumer_customer",
        label="Consumer customer UUID",
    )
    service_manager_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        method="filter_service_manager",
        label="Service manager UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", method="filter_project", label="Project UUID"
    )
    parent_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="parent__uuid",
        label="Parent offering UUID",
    )
    attributes = django_filters.CharFilter(
        method="filter_attributes", label="Offering attributes (JSON)"
    )
    state = core_filters.MappedMultipleChoiceFilter(
        OfferingStates.CHOICES, label="Offering state", distinct=False
    )
    organization_group_uuid = core_filters.RelatedUUIDFilter(
        view_name="organization-group-detail",
        field_name="organization_groups__uuid",
        label="Organization group UUID",
    )
    tag = LooseMultipleChoiceFilter(
        field_name="tags__uuid",
        label="Tag UUID (OR logic)",
    )
    tags_and = django_filters.CharFilter(
        method="filter_tags_and",
        label="Tag UUIDs with AND logic (comma-separated)",
    )
    tag_name = LooseMultipleChoiceFilter(
        field_name="tags__name",
        label="Tag name (OR logic)",
    )
    tag_names_and = django_filters.CharFilter(
        method="filter_tag_names_and",
        label="Tag names with AND logic (comma-separated)",
    )
    category_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-detail",
        field_name="category__uuid",
        label="Category UUID",
    )
    category_group_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-group-detail",
        field_name="category__group__uuid",
        label="Category group UUID",
    )
    offering_group_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-offering-group-detail",
        field_name="offering_group__uuid",
        label="Offering group UUID",
    )
    billable = django_filters.BooleanFilter(widget=BooleanWidget, label="Billable")
    shared = django_filters.BooleanFilter(widget=BooleanWidget, label="Shared")
    description = django_filters.CharFilter(
        lookup_expr="icontains", label="Description contains"
    )
    keyword = django_filters.CharFilter(method="filter_keyword", label="Keyword")
    scope_uuid = core_filters.RelatedUUIDFilter(
        view_name="servicesettings-detail",
        method=get_generic_field_filter(
            models_to_search=[structure_models.ServiceSettings]
        ),
        label="Scope UUID",
    )
    accessible_via_calls = django_filters.BooleanFilter(
        label="Accessible via calls",
        method="filter_accessible_via_calls",
        help_text=(
            "Deprecated: offerings accepted on an active call, regardless of "
            "whether a proposal can actually be submitted for them. Use "
            "open_for_proposals instead."
        ),
    )
    open_for_proposals = django_filters.BooleanFilter(
        label="Open for proposals",
        method="filter_open_for_proposals",
        help_text=(
            "Offerings that can be requested through a call right now: accepted "
            "on an active call with a round that is open, and covered by a "
            "resource template when the call defines any."
        ),
    )
    accessible = django_filters.BooleanFilter(
        label="Only offerings the current user can order",
        method="filter_accessible",
    )
    collapse_child_offerings = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_collapse_child_offerings",
        label="List child offerings as their aggregate",
        help_text=(
            "An aggregate is a scopeless child offering that stands for its "
            "siblings of the same type in the catalog, for example one VM "
            "entry for every tenant of an OpenStack cloud. When true, a list "
            "shows the aggregate instead of the child offerings it stands "
            "for. Otherwise a list leaves the aggregates out and shows the "
            "child offerings, as before aggregates existed. Retrieving an "
            "offering by UUID is not affected."
        ),
    )
    resource_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_resource_customer_uuid",
        label="Resource customer UUID",
    )
    resource_project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        method="filter_resource_project_uuid",
        label="Resource project UUID",
    )
    uuid_list = django_filters.CharFilter(
        method="filter_uuid_list",
        label="Comma-separated offering UUIDs",
    )
    has_terms_of_service = django_filters.BooleanFilter(
        method="filter_has_terms_of_service",
        label="Has Terms of Service",
        widget=BooleanWidget,
    )
    has_active_terms_of_service = django_filters.BooleanFilter(
        method="filter_has_active_terms_of_service",
        label="Has Active Terms of Service",
        widget=BooleanWidget,
    )
    user_has_consent = django_filters.BooleanFilter(
        method="filter_user_has_consent",
        label="User Has Consent",
        widget=BooleanWidget,
    )
    user_has_offering_user = django_filters.BooleanFilter(
        method="filter_user_has_offering_user",
        label="User Has Offering User. Deprecated, use user_uses_offering.",
        widget=BooleanWidget,
    )
    user_uses_offering = django_filters.BooleanFilter(
        method="filter_user_uses_offering",
        label="User uses offering",
        widget=BooleanWidget,
    )
    can_create_offering_user = django_filters.BooleanFilter(
        field_name="plugin_options__service_provider_can_create_offering_user"
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by offering name, slug or description",
    )

    o = django_filters.OrderingFilter(
        fields=(
            "name",
            "created",
            "type",
            "total_customers",
            "total_cost",
            "total_cost_estimated",
            "state",
        )
    )
    type = OfferingTypeMultipleChoiceFilter(label="Offering type", distinct=False)

    def filter_allowed_customer(self, queryset, name, value):
        return queryset.filter_for_customer(value)

    def filter_service_manager(self, queryset, name, value):
        return queryset.filter_for_service_manager(value)

    def filter_consumer_customer(self, queryset, name, value):
        """Offerings the given customer actually consumes.

        Note this is the consumer side: ``customer_uuid`` above matches the
        *provider* that publishes an offering, and ``allowed_customer_uuid``
        matches who is permitted to order one. Neither answers "which offerings
        does this organization already hold resources of".

        Terminated resources are excluded, and the offering must have opted into
        access subnets. Both conditions are deliberately the same ones the
        access-subnet serializer enforces on write: without the plugin-option
        check the picker offered offerings whose creation then failed with
        "Access subnets are not enabled for this offering".
        """
        return queryset.filter(
            plugin_options__has_key="enable_resource_access_subnets",
            plugin_options__enable_resource_access_subnets=True,
            id__in=offering_resources.get().offering_ids_used_by(customer_uuid=value),
        ).distinct()

    def filter_project(self, queryset, name, value):
        return queryset.filter_for_project(value)

    def filter_attributes(self, queryset, name, value):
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
            if isinstance(v, list):
                # If a filter value is a list, use multiple choice.
                queryset = queryset.filter(**{f"attributes__{k}__has_any_keys": v})
            else:
                queryset = queryset.filter(attributes__contains={k: v})
        return queryset

    def filter_keyword(self, queryset, name, value):
        return queryset.filter(
            Q(name__icontains=value)
            | Q(description__icontains=value)
            | Q(customer__name__icontains=value)
            | Q(customer__abbreviation__icontains=value)
            | Q(customer__native_name__icontains=value)
        )

    def filter_collapse_child_offerings(self, queryset, name, value):
        # Applied by the list views (catalog_utils.list_child_offerings), which
        # also handle the parameter's absence; a retrieve must not depend on it.
        return queryset

    def filter_resource_customer_uuid(self, queryset, name, value):
        valid_ids = offering_resources.get().offering_ids_used_by(customer_uuid=value)
        return queryset.filter(id__in=valid_ids)

    def filter_resource_project_uuid(self, queryset, name, value):
        valid_ids = offering_resources.get().offering_ids_used_by(project_uuid=value)
        return queryset.filter(id__in=valid_ids)

    def filter_queryset(self, queryset):
        for name, value in self.form.cleaned_data.items():
            extra_fields = (
                "total_customers",
                "total_cost",
                "total_cost_estimated",
            )
            if name == "o" and value and self.request.user.is_anonymous:
                for f in extra_fields:
                    (f in value) and value.remove(f)
                    ("-" + f in value) and value.remove("-" + f)

            queryset = self.filters[name].filter(queryset, value)
        return queryset

    def filter_accessible(self, queryset, name, value):
        # When True, hide restricted offerings the current user cannot order
        # (e.g. plugin_options.restricted_to_roles the user does not hold), even
        # if their project already consumes a resource from one. The catalog
        # passes this so non-orderable offerings do not clutter the marketplace,
        # while detail/retrieve endpoints keep resolving them.
        if not value:
            return queryset
        return queryset.filter_accessible_for_user(self.request.user)

    def filter_accessible_via_calls(self, queryset, name, value):
        # Deliberately loose and frozen: this filter is published API surface, so
        # it keeps the meaning it shipped with. open_for_proposals is the one that
        # answers "can a proposal be submitted for this offering right now".
        if value is None:
            return queryset

        offerings_ids = hooks.offering_ids_in_active_calls()

        if value:
            return queryset.filter(id__in=offerings_ids)
        else:
            return queryset.exclude(id__in=offerings_ids)

    def filter_open_for_proposals(self, queryset, name, value):
        if value is None:
            return queryset

        offerings_ids = hooks.offering_ids_open_for_proposals()

        if value:
            return queryset.filter(id__in=offerings_ids)
        else:
            return queryset.exclude(id__in=offerings_ids)

    def filter_uuid_list(self, queryset, name, value):
        if not value:
            return queryset.none()

        uuids = {u.strip() for u in value.split(",") if u.strip()}

        if not uuids:
            return queryset.none()

        return queryset.filter(uuid__in=uuids).distinct()

    def filter_has_active_terms_of_service(self, queryset, name, value):
        if value is None:
            return queryset

        if value:
            return queryset.filter(terms_of_service_configs__is_active=True).distinct()
        else:
            return queryset.exclude(terms_of_service_configs__is_active=True).distinct()

    def filter_has_terms_of_service(self, queryset, name, value):
        if value is None:
            return queryset

        if value:
            return queryset.filter(terms_of_service_configs__isnull=False).distinct()
        else:
            return queryset.filter(terms_of_service_configs__isnull=True).distinct()

    def filter_user_has_consent(self, queryset, name, value):
        if value is None:
            return queryset

        request = self.request
        if not request or not request.user:
            return queryset.none() if value else queryset

        user = request.user
        active_consent = catalog_models.UserOfferingConsent.objects.filter(
            offering=OuterRef("pk"),
            user=user,
            revocation_date__isnull=True,
        )
        if value:
            return queryset.filter(Exists(active_consent)).distinct()
        else:
            return queryset.exclude(Exists(active_consent)).distinct()

    def filter_user_has_offering_user(self, queryset, name, value):
        if value is None:
            return queryset

        request = self.request
        if not request or not request.user:
            return queryset.none() if value else queryset

        held = provider_accounts.get().offering_ids_with_account_of(request.user)
        if value:
            return queryset.filter(id__in=held)
        else:
            return queryset.exclude(id__in=held)

    def filter_user_uses_offering(self, queryset, name, value):
        if value is None:
            return queryset

        request = self.request
        if not request or not request.user or request.user.is_anonymous:
            return queryset.none() if value else queryset

        used = catalog_utils.offerings_used_by_user_q(request.user)
        if value:
            return queryset.filter(used)
        else:
            return queryset.exclude(used)

    def filter_query(self, queryset, name, value):
        if is_uuid_like(value):
            if queryset.filter(uuid=value).exists():
                return queryset.filter(uuid=value)

        query = queryset.filter(
            Q(name__icontains=value)
            | Q(slug__icontains=value)
            | Q(description__icontains=value)
        )
        return query

    def filter_tags_and(self, queryset, name, value):
        """
        Filter offerings that have ALL specified tags (AND logic).
        Accepts comma-separated tag UUIDs.
        """
        if not value:
            return queryset

        uuids = [u.strip() for u in value.split(",") if u.strip()]

        if not uuids:
            return queryset

        # Filter offerings that have all specified tags
        for tag_uuid in uuids:
            queryset = queryset.filter(tags__uuid=tag_uuid)

        return queryset.distinct()

    def filter_tag_names_and(self, queryset, name, value):
        """
        Filter offerings that have ALL specified tag names (AND logic).
        Accepts comma-separated tag names (exact match).
        """
        if not value:
            return queryset

        names = [n.strip() for n in value.split(",") if n.strip()]

        if not names:
            return queryset

        # Filter offerings that have all specified tags by name
        for tag_name in names:
            queryset = queryset.filter(tags__name__iexact=tag_name)

        return queryset.distinct()


class PublicOfferingFilter(OfferingFilter):
    """OfferingFilter without the provider's totals as ordering keys.

    total_customers, total_cost and total_cost_estimated are annotations only
    the provider offering list adds, with a serializer that shows them. The
    public catalog shows an offering to anyone who may order it, who may not
    sort other providers' offerings by their revenue; a service provider's
    offering list does not show the totals, so it does not sort by them either.
    """

    o = django_filters.OrderingFilter(fields=("name", "created", "type", "state"))


# The values each catalogue filter can still take; see core.facets.
OFFERING_FACETS = (
    Facet(
        "customer",
        field="customer__uuid",
        label="customer__name",
        params=("customer_uuid", "customer"),
    ),
    Facet(
        "category",
        field="category__uuid",
        label="category__title",
        params=("category_uuid",),
    ),
    Facet(
        "tag",
        field="tags__uuid",
        label="tags__name",
        params=("tag", "tag_name", "tags_and", "tag_names_and"),
    ),
    # The legacy site-agent name is stored on old rows but filters as, and is
    # counted under, the current one.
    Facet("type", field="type", params=("type",), normalize=normalize_offering_type),
    Facet("state", field="state", params=("state",), choices=OfferingStates.CHOICES),
    Facet("shared", field="shared", params=("shared",)),
)


class OfferingCustomersFilterBackend(BaseFilterBackend):
    # Read by waldur_core.core.access: the docstring says what lists and
    # retrieves show, as filter_for_user's own description.
    __doc__ = OfferingQuerySet.USER_VISIBILITY
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        return queryset.filter_for_user(request.user)


class OfferingImportableFilterBackend(BaseFilterBackend):
    def filter_queryset(
        self, request, queryset: QuerySet[catalog_models.Offering], view
    ):
        if "importable" in request.query_params:
            queryset = queryset.filter(
                type__in=plugins.manager.get_importable_offering_types()
            )

            user = request.user

            if user.is_staff:
                return queryset

            # Import private offerings must be available for admins and managers
            projects_ids = set(
                get_connected_projects(
                    user, (RoleEnum.PROJECT_ADMIN, RoleEnum.PROJECT_MANAGER)
                )
            )

            return queryset.filter(shared=False).filter(
                Q(customer__in=get_connected_customers(user, RoleEnum.CUSTOMER_OWNER))
                | Q(project__in=projects_ids)
            )
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="importable",
                schema={"type": "string"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by importable offerings.",
            )
        ]


class OfferingRoleFilter(django_filters.FilterSet):
    offering_uuid = django_filters.CharFilter(method="filter_by_offering")
    content_type = django_filters.CharFilter(method="filter_by_content_type")
    name = django_filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = permission_models.Role
        fields = []

    def filter_by_offering(self, queryset, name, value):
        try:
            offering = catalog_models.Offering.objects.get(uuid=value)
        except catalog_models.Offering.DoesNotExist:
            return queryset.none()
        if offering.profile_id:
            # Profile-bound offerings own their catalog through the profile;
            # any direct RoleAvailability rows are ignored to avoid stale
            # bindings from leaking into the per-offering Roles tab.
            return queryset.filter(
                id__in=offering.profile.roles.values_list("id", flat=True)
            )
        offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
        return queryset.filter(
            availability__content_type=offering_ct,
            availability__object_id=offering.id,
        )

    def filter_by_content_type(self, queryset, name, value):
        if value in TYPE_MAP:
            app_label, model_name = TYPE_MAP[value]
            ct = ContentType.objects.get_by_natural_key(app_label, model_name)
            return queryset.filter(content_type=ct)
        return queryset.none()


class OfferingPermissionFilter(UserPermissionFilter):
    class Meta:
        fields = []
        model = UserRole

    offering = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail", method="filter_by_offering"
    )
    customer = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_by_customer"
    )

    def filter_by_offering(self, queryset, name, value):
        try:
            offering = catalog_models.Offering.objects.get(uuid=value)
        except catalog_models.Offering.DoesNotExist:
            return queryset.none()
        return queryset.filter(object_id=offering.id)

    def filter_by_customer(self, queryset, name, value):
        try:
            customer = structure_models.Customer.objects.get(uuid=value)
        except structure_models.Customer.DoesNotExist:
            return queryset.none()
        offerings = catalog_models.Offering.objects.filter(customer=customer)
        return queryset.filter(object_id__in=offerings.values_list("id", flat=True))


class ScreenshotFilter(OfferingFilterMixin, django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=("name", "created"))

    class Meta:
        model = catalog_models.Screenshot
        fields = []


class OfferingAccessSubnetFilter(django_filters.FilterSet):
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering URL",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    inet = django_filters.CharFilter(lookup_expr="icontains", label="Inet")
    description = django_filters.CharFilter(
        lookup_expr="icontains", label="Description"
    )

    class Meta:
        model = catalog_models.OfferingAccessSubnet
        fields = [
            "offering",
            "offering_uuid",
            "inet",
            "description",
        ]


class PlanFilter(OfferingFilterMixin, django_filters.FilterSet):
    class Meta:
        model = catalog_models.Plan
        fields = []

    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )


class OfferingFileFilter(OfferingFilterMixin, django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=("name", "created"))

    class Meta:
        model = catalog_models.OfferingFile
        fields = []


class ExternalOfferingFilterBackend(core_filters.ExternalFilterBackend):
    pass


class ServiceProviderOfferingFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        customer_uuid = request.query_params.get("service_provider_uuid")

        if customer_uuid and is_uuid_like(customer_uuid):
            customers = offering_resources.get().consumer_customer_ids(customer_uuid)
            queryset = queryset.filter(pk__in=customers)
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="service_provider_uuid",
                schema={"type": "string", "format": "uuid"},
                location=OpenApiParameter.QUERY,
                description="Filter by service provider UUID.",
                extensions={
                    "x-waldur-operation-id": "marketplace_service_providers_list"
                },
            )
        ]


class CustomerServiceProviderFilter(core_filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        is_service_provider = request.query_params.get("is_service_provider")
        if is_service_provider in ["true", "True"]:
            customers = catalog_models.ServiceProvider.objects.values_list(
                "customer_id", flat=True
            )
            return queryset.filter(pk__in=customers)
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="is_service_provider",
                schema={"type": "boolean"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by customers that are service providers.",
            )
        ]


class CategoryGroupFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.CategoryGroup
        fields = []

    title = django_filters.CharFilter(lookup_expr="icontains")


class OfferingGroupFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.OfferingGroup
        fields = []

    title = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer UUID",
    )


class CategoryFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.Category
        fields = []

    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_customer_uuid",
        label="Customer UUID",
    )

    group_uuid = core_filters.RelatedUUIDFilter(
        view_name="organization-group-detail",
        field_name="group__uuid",
        label="Category group UUID",
    )

    title = django_filters.CharFilter(lookup_expr="icontains", label="Title contains")

    customers_offerings_state = django_filters.MultipleChoiceFilter(
        choices=OfferingStates.CHOICES,
        label="Customers offerings state",
        method="filter_customers_offerings_state",
    )

    has_shared = django_filters.BooleanFilter(
        method="filter_has_shared", label="Has shared"
    )
    collapse_child_offerings = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_counting_option",
        label="Count child offerings as their aggregate",
        help_text=(
            "Does not filter categories. offering_count counts offerings as "
            "the offering list's parameter of the same name lists them."
        ),
    )

    offering_name = django_filters.CharFilter(
        field_name="offerings__name",
        lookup_expr="icontains",
        label="Offering name contains",
        distinct=True,
    )

    resource_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_resource_customer_uuid",
        label="Resource customer UUID",
    )
    resource_project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        method="filter_resource_project_uuid",
        label="Resource project UUID",
    )
    accessible = django_filters.BooleanFilter(
        method="filter_accessible",
        label="Only categories with offerings the current user can order",
    )

    def filter_customer_uuid(self, queryset, name, value):
        states = self.request.GET.getlist("customers_offerings_state")
        offerings = catalog_models.Offering.objects.filter(customer__uuid=value)

        if states:
            offerings = offerings.filter(state__in=states)

        category_ids = offerings.values_list("category_id", flat=True)

        return queryset.filter(id__in=category_ids)

    def filter_customers_offerings_state(self, queryset, name, value):
        return queryset

    def filter_counting_option(self, queryset, name, value):
        # Read by MarketplaceCategorySerializer.get_offering_count.
        return queryset

    def filter_has_shared(self, queryset, name, value):
        category_ids = catalog_models.Offering.objects.filter(shared=True).values_list(
            "category_id", flat=True
        )
        return queryset.filter(id__in=category_ids)

    def filter_resource_customer_uuid(self, queryset, name, value):
        valid_ids = catalog_models.Offering.objects.filter(
            id__in=offering_resources.get().offering_ids_used_by(customer_uuid=value)
        ).values("category_id")
        return queryset.filter(id__in=valid_ids)

    def filter_resource_project_uuid(self, queryset, name, value):
        valid_ids = catalog_models.Offering.objects.filter(
            id__in=offering_resources.get().offering_ids_used_by(project_uuid=value)
        ).values("category_id")
        return queryset.filter(id__in=valid_ids)

    def filter_accessible(self, queryset, name, value):
        # When True, drop categories that have no offering the current user can
        # order (e.g. only restricted offerings whose roles the user does not
        # hold, even if their project already consumes one). Mirrors the
        # `accessible` filter on offerings so the "Add resource" quick-add and
        # catalog agree. The per-category offering_count is filtered to match in
        # MarketplaceCategorySerializer.get_offering_count.
        if not value:
            return queryset
        accessible_offerings = (
            catalog_models.Offering.objects.all().filter_accessible_for_user(
                self.request.user
            )
        )
        return queryset.filter(offerings__in=accessible_offerings).distinct()


class SectionFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.Section
        fields = []

    category = core_filters.URLFilter(
        view_name="marketplace-category-detail",
        field_name="category__uuid",
        label="Category URL",
    )
    category_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-detail",
        field_name="category__uuid",
        label="Category UUID",
    )


class AttributeFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.Attribute
        fields = []

    section = core_filters.URLFilter(
        view_name="marketplace-section-detail",
        field_name="section__key",
        label="Section URL",
        lookup_field="key",
    )


class AttributeOptionFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.AttributeOption
        fields = []

    attribute = core_filters.URLFilter(
        view_name="marketplace-attribute-detail",
        field_name="attribute__uuid",
        label="Attribute URL",
    )


class CategoryColumnFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.CategoryColumn
        fields = []

    category_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-detail",
        field_name="category__uuid",
        label="Category UUID",
    )
    title = django_filters.CharFilter(lookup_expr="icontains", label="Title contains")


class PlanComponentFilter(django_filters.FilterSet):
    class Meta:
        model = catalog_models.PlanComponent
        fields = []

    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="plan__offering__uuid",
        label="Offering UUID",
    )

    plan_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-plan-detail", field_name="plan__uuid", label="Plan UUID"
    )

    shared = django_filters.BooleanFilter(
        widget=BooleanWidget, field_name="plan__offering__shared", label="Shared"
    )

    archived = django_filters.BooleanFilter(
        field_name="plan__archived", label="Archived"
    )


class ProviderPlanFilterBackend(BaseFilterBackend):
    """Plans of offerings of organizations where the caller holds a role, of
    service providers they hold a role on, and of offerings they hold a role
    on. Staff see all."""

    # Read by waldur_core.core.access: the first paragraph of the docstring
    # says what lists and retrieves show.
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user

        if user.is_staff:
            return queryset

        # As provider offering visibility, less the offering's own project:
        # its users order from the offering and do not manage its plans.
        return queryset.filter(
            Q(offering__customer_id__in=get_connected_customers(user))
            | Q(
                offering__customer__serviceprovider__in=get_connected_serviceproviders(
                    user
                )
            )
            | Q(offering_id__in=get_connected_offerings(user))
        ).distinct()


def user_extra_query(user):
    """Let a provider see the users of the projects consuming its offerings.

    Follows the permission of the provider's own user list
    (ServiceProviderUsersViewSet) rather than a fixed set of roles, so a custom
    provider role granting it sees the same users there and here.
    """
    customer_ids = get_connected_provider_customers_by_permission(
        user, PermissionEnum.LIST_SERVICE_PROVIDER_USERS
    )
    offering_ids = catalog_models.Offering.objects.filter(
        shared=True, customer_id__in=customer_ids
    ).values_list("id", flat=True)

    project_ids = offering_resources.get().live_consumer_project_ids(offering_ids)
    user_ids = get_project_users(project_ids)

    return Q(id__in=user_ids)


class UserOfferingConsentFilter(django_filters.FilterSet):
    user = core_filters.URLFilter(
        view_name="user-detail", field_name="user__uuid", label="User URL"
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="User UUID"
    )
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering URL",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    version = django_filters.CharFilter(field_name="version", label="Version")
    has_consent = django_filters.BooleanFilter(
        method="filter_has_consent", label="Has consent"
    )
    requires_reconsent = django_filters.BooleanFilter(
        method="filter_requires_reconsent", label="Requires reconsent"
    )

    def filter_has_consent(self, queryset, name, value):
        if value:
            return queryset.filter(revocation_date__isnull=True)
        else:
            return queryset.exclude(revocation_date__isnull=True)

    def filter_requires_reconsent(self, queryset, name, value):
        outdated_consent = catalog_models.OfferingTermsOfService.objects.filter(
            offering=OuterRef("offering"),
            is_active=True,
            requires_reconsent=True,
        ).exclude(version=OuterRef("version"))
        requires_reconsent_q = Q(revocation_date__isnull=True) & Q(
            Exists(outdated_consent)
        )

        if value:
            return queryset.filter(requires_reconsent_q)
        return queryset.exclude(requires_reconsent_q)

    o = django_filters.OrderingFilter(
        fields=(
            "agreement_date",
            "revocation_date",
            "created",
            "modified",
        )
    )

    class Meta:
        model = catalog_models.UserOfferingConsent
        fields = []


class OfferingTermsOfServiceFilter(django_filters.FilterSet):
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering URL",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    is_active = django_filters.BooleanFilter(field_name="is_active", label="Is active")
    version = django_filters.CharFilter(field_name="version", label="Version")
    requires_reconsent = django_filters.BooleanFilter(
        field_name="requires_reconsent", label="Requires reconsent"
    )

    o = django_filters.OrderingFilter(
        fields=(
            "created",
            "modified",
            "version",
        )
    )

    class Meta:
        model = catalog_models.OfferingTermsOfService
        fields = [
            "offering",
            "offering_uuid",
            "is_active",
            "version",
            "requires_reconsent",
        ]


class OfferingReleaseFilter(django_filters.FilterSet):
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering URL",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    status = django_filters.ChoiceFilter(
        choices=catalog_models.OfferingRelease.Statuses.CHOICES
    )
    version = django_filters.CharFilter(field_name="version", label="Version")

    class Meta:
        model = catalog_models.OfferingRelease
        fields = []
