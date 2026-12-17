import calendar
import datetime
import re

import django_filters
from django import forms
from django.conf import settings as django_settings
from django.contrib.contenttypes.models import ContentType
from django.core import exceptions
from django.db.models import (
    Case,
    DateField,
    Exists,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Length
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.widgets import BooleanWidget
from drf_spectacular.plumbing import build_parameter_type
from drf_spectacular.utils import OpenApiParameter, extend_schema_field
from rest_framework import filters as rf_filters
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import filters as core_filters
from waldur_core.core import models as core_models
from waldur_core.core import template_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.filters import (
    ExternalFilterBackend,
    get_generic_field_filter,
)
from waldur_core.core.utils import get_ordering, is_uuid_like, order_with_nulls
from waldur_core.permissions.enums import (
    SYSTEM_CUSTOMER_ROLES,
    SYSTEM_PROJECT_ROLES,
    TYPE_MAP,
    PermissionEnum,
    RoleEnum,
)
from waldur_core.permissions.models import Role, UserRole
from waldur_core.structure import hooks as structure_hooks
from waldur_core.structure import models
from waldur_core.structure.managers import (
    filter_queryset_by_user_ip,
    filter_queryset_for_user,
    get_connected_customers,
    get_connected_projects,
    get_customer_users,
    get_nested_customer_users,
    get_project_users,
    get_read_only_only_project_ids,
    get_read_only_resource_q,
    get_service_provider_manager_only_customer_ids,
    get_visible_users,
)
from waldur_core.structure.registry import SupportedServices


class NameFilterSet(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains", label="Name")
    name_exact = django_filters.CharFilter(
        field_name="name", lookup_expr="exact", label="Name (exact)"
    )


class PeriodField(forms.CharField):
    """A year (``2025``) or a month (``2025-03``), cleaned to the period's first
    and last day."""

    default_error_messages = {
        "invalid": "Enter a year (YYYY) or a month (YYYY-MM).",
    }
    period_re = re.compile(r"^(\d{4})(?:-(\d{2}))?$")

    def to_python(self, value):
        value = super().to_python(value)
        if value in self.empty_values:
            return None
        match = self.period_re.match(value)
        try:
            if not match:
                raise ValueError(value)
            year = int(match[1])
            if match[2] is None:
                return datetime.date(year, 1, 1), datetime.date(year, 12, 31)
            month = int(match[2])
            first_day = datetime.date(year, month, 1)
        except ValueError:
            raise exceptions.ValidationError(
                self.error_messages["invalid"], code="invalid"
            )
        last_day = first_day.replace(day=calendar.monthrange(year, month)[1])
        return first_day, last_day


class PeriodFilter(django_filters.CharFilter):
    field_class = PeriodField


def is_read_only_project_action(view) -> bool:
    """Whether ``view`` is serving one of the actions it opened to read-only
    project grants (``read_only_project_actions``)."""
    return getattr(view, "action", None) in getattr(
        view, "read_only_project_actions", ()
    )


class ExternalResourceVisibilityBackend(ExternalFilterBackend):
    """Rules from other apps that hide objects the caller's roles reach.

    GenericRoleFilter runs them after the role and network filters, so every
    view that filters with it applies them. A registered filter receives every
    model GenericRoleFilter is used on and must leave the ones it has no rule
    for unchanged. Marketplace registers its subnet concealment here, which
    structure cannot apply itself without depending on marketplace.
    """


class GenericRoleFilter(BaseFilterBackend):
    # Read by waldur_core.core.access: lists and retrieves show only what the
    # caller's roles reach.
    access_visibility = "role"

    def filter_queryset(self, request, queryset, view):
        # Use optimized customer filtering for customer queries when needed
        if (
            hasattr(queryset, "model")
            and queryset.model.__name__ == "Customer"
            and request.user.is_authenticated
            and not request.user.is_staff
            and not request.user.is_support
        ):
            queryset = self._filter_customers_optimized(queryset, request.user)
        else:
            queryset = filter_queryset_for_user(
                queryset, request.user, read_only=is_read_only_project_action(view)
            )
        queryset = filter_queryset_by_user_ip(queryset, request)
        return ExternalResourceVisibilityBackend().filter_queryset(
            request, queryset, view
        )

    def _filter_customers_optimized(self, queryset, user):
        """Optimized customer filtering to avoid complex permission queries."""
        # Use a single query to get all customer IDs this user has access to
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q

        accessible_customer_ids = set()

        # Get all content types we need
        customer_ct = ContentType.objects.get_for_model(queryset.model)
        project_ct = ContentType.objects.get_for_model(models.Project)

        # Single query to get all user roles for this user across all relevant content types
        content_type_conditions = Q(content_type=customer_ct) | Q(
            content_type=project_ct
        )

        # Include registered higher-layer scope models (e.g. Call, Resource)
        extra_sources: dict[int, structure_hooks.CustomerRoleScopeSource] = {}
        for source in structure_hooks.get_customer_role_scope_sources():
            source_ct = ContentType.objects.get_for_model(source.model)
            content_type_conditions |= Q(content_type=source_ct)
            extra_sources[source_ct.id] = source

        # Single query to get all relevant user roles
        user_roles = (
            UserRole.objects.filter(user=user, is_active=True)
            .filter(content_type_conditions)
            .values("content_type_id", "object_id")
        )

        # Process results to get customer IDs
        project_ids = []
        extra_ids: dict[int, list[int]] = {}

        for role in user_roles:
            ct_id = role["content_type_id"]
            object_id = role["object_id"]

            if ct_id == customer_ct.id:
                accessible_customer_ids.add(object_id)
            elif ct_id == project_ct.id:
                project_ids.append(object_id)
            elif ct_id in extra_sources:
                extra_ids.setdefault(ct_id, []).append(object_id)

        # Handle project-level access (customers via projects)
        if project_ids:
            project_customer_ids = models.Project.available_objects.filter(
                id__in=project_ids
            ).values_list("customer_id", flat=True)
            accessible_customer_ids.update(project_customer_ids)

        # Handle registered higher-layer scope permissions
        for ct_id, object_ids in extra_ids.items():
            accessible_customer_ids.update(
                extra_sources[ct_id].resolve_customer_ids(object_ids)
            )

        if accessible_customer_ids:
            return queryset.filter(id__in=accessible_customer_ids)
        else:
            return queryset.none()


def _with_service_provider_organizations(queryset, visible, user):
    """``visible`` plus the organizations ``user`` reaches only through a
    service provider role: the rows CustomerSerializer narrows to identity
    fields.

    An organization the user also holds a role on is not added back. Whatever
    left it out of ``visible``, such as its portal network restriction, stands
    as on every other route; adding it would serve it with every field.
    """
    manager_only_ids = get_service_provider_manager_only_customer_ids(user)
    if not manager_only_ids:
        return visible
    return queryset.filter(Q(id__in=visible.values("id")) | Q(id__in=manager_only_ids))


class CustomerRoleFilter(GenericRoleFilter):
    """GenericRoleFilter plus the organizations the user reaches only through
    a role on their service provider.

    Wired only to CustomerViewSet, whose serializer narrows those rows to
    public identity fields. An organization the user has another role on is
    left as GenericRoleFilter leaves it, so its portal network restriction
    applies. Other Customer-queryset views (e.g. financial-reports) keep
    using GenericRoleFilter and must not see them.
    """

    def filter_queryset(self, request, queryset, view):
        visible = super().filter_queryset(request, queryset, view)
        user = request.user
        if not user.is_authenticated or user.is_staff or user.is_support:
            return visible
        return _with_service_provider_organizations(queryset, visible, user)


class GenericUserFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        user_uuid = request.query_params.get("user_uuid")
        if not user_uuid:
            return queryset

        if not is_uuid_like(user_uuid):
            return queryset.none()

        try:
            user = core_models.User.objects.get(uuid=user_uuid)
        except core_models.User.DoesNotExist:
            return queryset.none()

        return self.filter_for_user(queryset, user)

    def filter_for_user(self, queryset, user):
        return filter_queryset_for_user(queryset, user)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="user_uuid",
                schema={"type": "string", "format": "uuid"},
                location=OpenApiParameter.QUERY,
                description="Filter by user UUID.",
                extensions={"x-waldur-operation-id": "users_retrieve"},
            )
        ]


class CustomerFilter(NameFilterSet):
    query = django_filters.CharFilter(
        method="filter_query",
        label="Filter by name, native name, abbreviation, domain, UUID, registration code or agreement number",
    )
    native_name = django_filters.CharFilter(
        lookup_expr="icontains", label="Native name"
    )
    abbreviation = django_filters.CharFilter(
        lookup_expr="icontains", label="Abbreviation"
    )
    contact_details = django_filters.CharFilter(
        lookup_expr="icontains", label="Contact details"
    )
    organization_group_uuid = core_filters.ModelMultipleChoiceFilter(
        field_name="organization_groups__uuid",
        label="Organization group UUID",
        to_field_name="uuid",
        queryset=models.OrganizationGroup.objects.all(),
        view_name="organization-group-detail",
    )
    organization_group_name = django_filters.CharFilter(
        field_name="organization_groups__name",
        lookup_expr="icontains",
        label="Organization group name",
        distinct=True,
    )
    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    owned_by_current_user = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_owned_by_current_user",
        label="Return a list of customers where current user is owner.",
    )
    current_user_has_project_create_permission = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_current_user_has_project_create_permission",
        label="Return a list of customers where current user has project create permission.",
    )
    current_user_has_role = core_filters.CharInFilter(
        method="filter_current_user_has_role",
        label="Filter organizations where the current user holds one of the given "
        "roles (on the organization or any of its projects).",
    )

    class Meta:
        model = models.Customer
        fields = [
            "name",
            "abbreviation",
            "contact_details",
            "native_name",
            "registration_code",
            "agreement_number",
            "backend_id",
            "archived",
        ]

    def filter_query(self, queryset, name, value):
        if value:
            return queryset.filter(
                Q(name__icontains=value)
                | Q(native_name__icontains=value)
                | Q(abbreviation__icontains=value)
                | Q(domain__icontains=value)
                | Q(uuid=value)
                | Q(registration_code__icontains=value)
                | Q(agreement_number__contains=value)
            ).distinct()
        return queryset

    def filter_owned_by_current_user(self, queryset, name, value):
        if value:
            ids = get_connected_customers(self.request.user, RoleEnum.CUSTOMER_OWNER)
            return queryset.filter(id__in=ids)
        return queryset

    def filter_current_user_has_project_create_permission(self, queryset, name, value):
        user = self.request.user

        if user.is_staff:
            return queryset

        customer_ids_with_permission = (
            UserRole.objects.filter(
                user=user,
                is_active=True,
            )
            .filter(
                role__permissions__permission=PermissionEnum.CREATE_PROJECT,
                content_type=ContentType.objects.get_for_model(models.Customer),
                object_id__in=queryset.values_list("id", flat=True),
            )
            .values_list("object_id", flat=True)
            .distinct()
        )

        if value:
            return queryset.filter(id__in=customer_ids_with_permission)

        return queryset

    def filter_current_user_has_role(self, queryset, name, value):
        user = self.request.user
        if user.is_anonymous or not value:
            return queryset
        connected_customers = get_connected_customers(user, value)
        project_customers = models.Project.objects.filter(
            id__in=get_connected_projects(user, value)
        ).values_list("customer_id", flat=True)
        return queryset.filter(
            Q(id__in=connected_customers) | Q(id__in=project_customers)
        ).distinct()


class ExternalCustomerFilterBackend(ExternalFilterBackend):
    pass


class AccountingStartDateFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        query = Q(accounting_start_date__gt=timezone.now())
        return filter_by_accounting_is_running(request, queryset, query)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="accounting_is_running",
                schema={"type": "boolean"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by whether accounting is running.",
            )
        ]


class CustomerAccountingStartDateFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        if queryset.model == models.Customer:
            query = Q(accounting_start_date__gt=timezone.now())
        else:
            query = Q(customer__accounting_start_date__gt=timezone.now())
        return filter_by_accounting_is_running(request, queryset, query)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="accounting_is_running",
                schema={"type": "boolean"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by whether accounting is running.",
            )
        ]


def filter_by_accounting_is_running(request, queryset, query):
    if not django_settings.WALDUR_CORE["ENABLE_ACCOUNTING_START_DATE"]:
        return queryset

    value = request.query_params.get("accounting_is_running")
    boolean_field = forms.NullBooleanField()

    try:
        value = boolean_field.to_python(value)
    except exceptions.ValidationError:
        value = None

    if value is None:
        return queryset

    if value:
        return queryset.exclude(query)
    else:
        return queryset.filter(query)


class ProjectTypeFilter(NameFilterSet):
    class Meta:
        model = models.ProjectType
        fields = ["name"]


class ProjectFilter(core_filters.CreatedModifiedFilter, NameFilterSet):
    customer = core_filters.RelatedUUIDInFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        distinct=True,
        label="Customer UUID",
    )

    customer_name = django_filters.CharFilter(
        field_name="customer__name",
        distinct=True,
        lookup_expr="icontains",
        label="Customer name",
    )

    customer_native_name = django_filters.CharFilter(
        field_name="customer__native_name",
        distinct=True,
        lookup_expr="icontains",
        label="Customer native name",
    )

    customer_abbreviation = django_filters.CharFilter(
        field_name="customer__abbreviation",
        distinct=True,
        lookup_expr="icontains",
        label="Customer abbreviation",
    )

    description = django_filters.CharFilter(
        lookup_expr="icontains", label="Description"
    )
    conceal_finished_projects = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_conceal_finished_projects",
        label="Conceal finished projects",
    )

    query = django_filters.CharFilter(
        method="filter_query",
        label="Filter by name, slug, UUID, backend ID or resource effective ID",
    )

    can_manage = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_can_manage",
        label="Return a list of projects where current user is manager or a customer owner.",
    )

    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )

    can_admin = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_can_admin",
        label="Return a list of projects where current user is admin.",
    )

    is_removed = django_filters.BooleanFilter(widget=BooleanWidget, label="Is removed")

    user_uuid_with_active_role = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        method="filter_by_user_uuid_with_active_role",
        label="Filter projects where the given user has a role.",
    )

    user_role = django_filters.CharFilter(
        method="filter_by_user_role",
        label="Role name or UUID; narrows user_uuid_with_active_role to that role "
        "and its organization copies.",
    )

    current_user_has_role = core_filters.CharInFilter(
        method="filter_current_user_has_role",
        label="Filter projects where the current user holds one of the given roles "
        "(on the project or its organization).",
    )

    affiliation_uuid = core_filters.ModelMultipleChoiceFilter(
        field_name="affiliation__uuid",
        label="Affiliation UUID",
        to_field_name="uuid",
        queryset=models.AffiliatedOrganization.objects.all(),
        view_name="affiliated-organization-detail",
        distinct=False,
    )

    affiliation_name = django_filters.CharFilter(
        field_name="affiliation__name",
        lookup_expr="icontains",
        label="Affiliation name",
    )

    has_affiliation = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_has_affiliation",
        label="Filter projects that have an affiliation.",
    )

    science_domain_uuid = core_filters.RelatedUUIDFilter(
        view_name="science-domain-detail",
        field_name="science_sub_domain__domain__uuid",
        label="Science domain UUID",
    )

    science_sub_domain_uuid = core_filters.RelatedUUIDFilter(
        view_name="science-sub-domain-detail",
        field_name="science_sub_domain__uuid",
        label="Science sub-domain UUID",
    )

    # Project dates are calendar dates in the deployment's TIME_ZONE, so "today"
    # is timezone.localdate(). An end date is exclusive, as in
    # Project.is_expired: on its end date a project has already ended.
    start_date_after = django_filters.DateFilter(
        field_name="start_date",
        lookup_expr="gte",
        label="Return projects whose start date is on or after the given date.",
    )
    start_date_before = django_filters.DateFilter(
        field_name="start_date",
        lookup_expr="lte",
        label="Return projects whose start date is on or before the given date.",
    )
    end_date_after = django_filters.DateFilter(
        field_name="end_date",
        lookup_expr="gte",
        label="Return projects whose end date is on or after the given date.",
    )
    end_date_before = django_filters.DateFilter(
        field_name="end_date",
        lookup_expr="lte",
        label="Return projects whose end date is on or before the given date.",
    )

    active_during = PeriodFilter(
        method="filter_active_during",
        label=(
            "Return projects active during a year (YYYY) or a month (YYYY-MM): "
            "started on or before the period's last day (start date, or creation "
            "date when there is none) and with no end date or one after the "
            "period's first day."
        ),
    )

    started = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_started",
        label=(
            "true: projects with no start date or one not after today. "
            "false: projects whose start date is after today."
        ),
    )

    ended = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_ended",
        label=(
            "true: projects whose end date is today or earlier. "
            "false: projects with no end date or one after today."
        ),
    )

    in_grace = django_filters.BooleanFilter(
        widget=BooleanWidget,
        method="filter_in_grace",
        label=(
            "true: projects that have ended but whose end date plus grace period "
            "(the project's, else the organization's, else none) is after today. "
            "false: all other projects."
        ),
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("created", "created"),
            ("customer__name", "customer_name"),
            ("customer__native_name", "customer_native_name"),
            ("customer__abbreviation", "customer_abbreviation"),
            ("estimated_cost", "estimated_cost"),
            ("end_date", "end_date"),
            ("start_date", "start_date"),
        ),
        label="Ordering",
    )

    class Meta:
        model = models.Project
        fields = [
            "name",
            "customer",
            "customer_name",
            "customer_native_name",
            "customer_abbreviation",
            "description",
            "created",
            "modified",
            "query",
            "backend_id",
            "user_uuid_with_active_role",
        ]

    def filter_can_manage(self, queryset, name, value):
        user = self.request.user

        if value is not None:
            connected_customers = get_connected_customers(user, RoleEnum.CUSTOMER_OWNER)
            connected_projects = get_connected_projects(user, RoleEnum.PROJECT_MANAGER)
            queryset = queryset.filter(
                Q(customer__in=connected_customers) | Q(id__in=connected_projects)
            ).distinct()
        return queryset

    def filter_current_user_has_role(self, queryset, name, value):
        user = self.request.user
        if user.is_anonymous or not value:
            return queryset
        connected_projects = get_connected_projects(user, value)
        connected_customers = get_connected_customers(user, value)
        return queryset.filter(
            Q(id__in=connected_projects) | Q(customer__in=connected_customers)
        ).distinct()

    def filter_can_admin(self, queryset, name, value):
        user = self.request.user

        if value is not None:
            connected_projects = get_connected_projects(user, RoleEnum.PROJECT_ADMIN)
            queryset = queryset.filter(id__in=connected_projects)
        return queryset

    def filter_by_user_uuid_with_active_role(self, queryset, name, value):
        try:
            user = core_models.User.objects.get(uuid=value)
        except core_models.User.DoesNotExist:
            return queryset.none()
        project_ct = ContentType.objects.get_for_model(models.Project)
        user_roles = UserRole.objects.filter(
            user=user,
            is_active=True,
            content_type=project_ct,
        )
        role = self.form.cleaned_data.get("user_role")
        if role:
            user_roles = user_roles.filter(
                Q(role__uuid=role) | Q(role__template__uuid=role)
                if is_uuid_like(role)
                else Q(role__name=role) | Q(role__template__name=role)
            )
        project_ids = user_roles.values_list("object_id", flat=True)
        return queryset.filter(id__in=project_ids)

    def filter_by_user_role(self, queryset, name, value):
        # Applied in filter_by_user_uuid_with_active_role.
        return queryset

    def filter_query(self, queryset, name, value):
        if is_uuid_like(value):
            own_match = Q(uuid=value)
            resource_match = Q(resource__backend_id=value) | Q(
                resource__effective_id=value
            )
        else:
            own_match = Q(name__icontains=value) | Q(slug__icontains=value)
            resource_match = (
                Q(resource__name=value)
                | Q(resource__backend_id__iexact=value)
                | Q(resource__effective_id__iexact=value)
            )
        # A project read solely through a read-only grant shows only the
        # resources granted with it, so only those may match: anything else
        # would confirm a resource the reader cannot see.
        user = getattr(self.request, "user", None)
        hidden = get_read_only_only_project_ids(user)
        if hidden:
            resource_match &= ~Q(id__in=hidden) | get_read_only_resource_q(
                user, "resource"
            )
        return queryset.filter(own_match | resource_match).distinct()

    def filter_conceal_finished_projects(self, queryset, name, value):
        if value:
            return queryset.exclude(end_date__lt=timezone.now())
        return queryset

    def filter_has_affiliation(self, queryset, name, value):
        if value:
            return queryset.filter(affiliation__isnull=False)
        return queryset.filter(affiliation__isnull=True)

    def filter_active_during(self, queryset, name, value):
        period_start, period_end = value
        started = Q(start_date__lte=period_end) | Q(
            start_date__isnull=True, created__date__lte=period_end
        )
        not_ended = Q(end_date__isnull=True) | Q(end_date__gt=period_start)
        return queryset.filter(started & not_ended)

    def filter_started(self, queryset, name, value):
        today = timezone.localdate()
        if value:
            return queryset.filter(
                Q(start_date__isnull=True) | Q(start_date__lte=today)
            )
        return queryset.filter(start_date__gt=today)

    def filter_ended(self, queryset, name, value):
        today = timezone.localdate()
        if value:
            return queryset.filter(end_date__lte=today)
        return queryset.filter(Q(end_date__isnull=True) | Q(end_date__gt=today))

    def filter_in_grace(self, queryset, name, value):
        # The grace period is resolved per row in the database, as
        # Project.get_grace_period_days() does in Python: the project's own
        # value, else the organization's, else zero.
        today = timezone.localdate()
        grace_period_days = Coalesce(
            "grace_period_days",
            "customer__grace_period_days",
            Value(0),
            output_field=IntegerField(),
        )
        queryset = queryset.alias(
            effective_end_date=Cast(
                F("end_date") + grace_period_days * Value(datetime.timedelta(days=1)),
                output_field=DateField(),
            )
        )
        if value:
            return queryset.filter(end_date__lte=today, effective_end_date__gt=today)
        return queryset.filter(
            Q(end_date__isnull=True)
            | Q(end_date__gt=today)
            | Q(effective_end_date__lte=today)
        )


def filter_visible_users(queryset, user, extra=None):
    if user is None or not user.is_authenticated or user.is_staff or user.is_support:
        return queryset
    # The user always sees themselves. That matters for a staff user whose
    # personal access token lacks the staff scope and so reads as not staff
    # (#987): other staff stay hidden from it, its own account must not.
    return queryset.filter(
        Q(is_staff=False) & (Q(id__in=get_visible_users(user)) | (extra or Q()))
        | Q(id=user.id)
    ).distinct()


class UserFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        user = request.user

        queryset = filter_visible_users(queryset, user, self.get_extra_q(user))
        return queryset.order_by("username")

    _extra_query = []

    @classmethod
    def register_extra_query(cls, func_get_query):
        """
        Add extra Q for user list queryset
        :param func_get_query: a function that takes User object and returns Q object
        :return: None
        """
        cls._extra_query.append(func_get_query)

    @classmethod
    def get_extra_q(cls, user):
        result = Q()
        for q in cls._extra_query:
            result = result | q(user)
        return result


class BaseUserFilter(django_filters.FilterSet):
    full_name = django_filters.CharFilter(
        method="filter_by_full_name", label="Full name"
    )
    user_keyword = django_filters.CharFilter(
        method="filter_by_user_keyword", label="User keyword"
    )
    username = django_filters.CharFilter(label="Username")
    native_name = django_filters.CharFilter(
        lookup_expr="icontains", label="Native name"
    )
    organization = django_filters.CharFilter(
        lookup_expr="icontains", label="Organization"
    )
    job_title = django_filters.CharFilter(lookup_expr="icontains", label="Job title")
    email = django_filters.CharFilter(lookup_expr="icontains", label="Email")
    is_active = django_filters.BooleanFilter(widget=BooleanWidget, label="Is active")
    modified = django_filters.DateTimeFilter(
        lookup_expr="gte", label="Date modified after"
    )
    date_joined = django_filters.DateTimeFilter(
        lookup_expr="gte", label="Date joined after"
    )
    agreement_date = django_filters.DateTimeFilter(
        lookup_expr="gte", label="Agreement date after"
    )

    def filter_by_full_name(self, queryset, name, value):
        return core_filters.filter_by_full_name(queryset, value)

    def filter_by_user_keyword(self, queryset, name, value):
        return core_filters.filter_by_user_keyword(queryset, value)

    class Meta:
        model = core_models.User
        fields = [
            "full_name",
            "user_keyword",
            "native_name",
            "organization",
            "email",
            "phone_number",
            "description",
            "job_title",
            "username",
            "civil_number",
            "is_active",
            "registration_method",
        ]


def _scope_q(scope_uuid, content_type_ids=None):
    """Grants on the entity with this UUID, whatever its scope type.

    A UUID does not say which table it belongs to, so the grant's
    (content_type, object_id) is matched against every role scope type, each a
    subquery of the same SQL statement. ``content_type_ids`` narrows that to
    the scope types of the roles being filtered by.
    """
    q = Q(pk__in=[])
    for app_label, model_name in TYPE_MAP.values():
        try:
            content_type = ContentType.objects.get_by_natural_key(app_label, model_name)
        except ContentType.DoesNotExist:
            continue
        if content_type_ids is not None and content_type.id not in content_type_ids:
            continue
        model_class = content_type.model_class()
        if model_class is None or not hasattr(model_class, "uuid"):
            continue
        q |= Q(
            content_type_id=content_type.id,
            object_id__in=model_class.objects.filter(uuid=scope_uuid).values("id"),
        )
    return q


def active_grants(roles=None, scope_uuid=None):
    """Active, unexpired grants of the user in the outer query.

    Role and scope constrain the same row, so "reviewer on call A" does not
    match a user who reviews call B and manages call A.
    """
    grants = UserRole.objects.filter(user=OuterRef("pk"), is_active=True).filter(
        Q(expiration_time__isnull=True) | Q(expiration_time__gt=timezone.now())
    )
    content_type_ids = None
    if roles:
        roles = list(roles)
        grants = grants.filter(role__in=roles)
        content_type_ids = {role.content_type_id for role in roles}
    if scope_uuid:
        grants = grants.filter(_scope_q(scope_uuid, content_type_ids))
    return grants


class UserFilter(BaseUserFilter):
    is_staff = django_filters.BooleanFilter(
        widget=BooleanWidget, method="filter_is_staff", label="Is staff"
    )
    is_support = django_filters.BooleanFilter(
        widget=BooleanWidget, method="filter_is_support", label="Is support"
    )
    username = django_filters.CharFilter(
        field_name="username", lookup_expr="exact", label="Username (exact)"
    )
    organization_roles = django_filters.CharFilter(
        method="filter_organization_roles", label="Organization roles"
    )
    project_roles = django_filters.CharFilter(
        method="filter_project_roles", label="Project roles"
    )
    # Applied together in filter_queryset, so that both match the same grant.
    role = core_filters.ModelMultipleChoiceFilter(
        method="filter_role",
        label="Role UUID",
        to_field_name="uuid",
        queryset=Role.objects.all(),
        view_name="role-detail",
    )
    role_scope_uuid = django_filters.UUIDFilter(
        method="filter_noop",
        label=(
            "Holds an active, unexpired grant on this scope: a call, organization, "
            "project, proposal, offering or other role scope. With role, the same "
            "grant must be of one of those roles."
        ),
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Filter by first name, last name, civil number, username or email",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_by_customer", label="Customer UUID"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", method="filter_by_project", label="Project UUID"
    )
    username_list = django_filters.CharFilter(
        method="filter_username_list", label="Comma-separated usernames"
    )

    o = core_filters.ExtendedOrderingFilter(
        fields=(
            (("first_name", "last_name"), "full_name"),
            "native_name",
            "email",
            "phone_number",
            "description",
            "organization",
            "job_title",
            "username",
            "is_active",
            "registration_method",
            "is_staff",
            "is_support",
        ),
        label="Ordering",
    )

    @extend_schema_field(
        {
            "type": "string",
            "format": "uuid",
            "description": "Holds an active, unexpired grant of any of these roles. "
            "With role_scope_uuid, on that scope.",
        }
    )
    def filter_role(self, queryset, name, value):
        # Applied in filter_queryset, together with role_scope_uuid.
        return queryset

    def filter_noop(self, queryset, name, value):
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        roles = self.form.cleaned_data.get("role")
        scope_uuid = self.form.cleaned_data.get("role_scope_uuid")
        if not roles and not scope_uuid:
            return queryset
        return queryset.filter(Exists(active_grants(roles, scope_uuid)))

    def filter_is_staff(self, queryset, name, value):
        if self.request.user.is_staff or self.request.user.is_support:
            return queryset.filter(is_staff=value)
        return queryset.none()

    def filter_is_support(self, queryset, name, value):
        if self.request.user.is_staff or self.request.user.is_support:
            return queryset.filter(is_support=value)
        return queryset.none()

    def filter_by_customer(self, queryset, name, value):
        try:
            customer = models.Customer.objects.get(uuid=value)
        except models.Customer.DoesNotExist:
            return queryset.none()

        return queryset.filter(id__in=get_nested_customer_users(customer)).distinct()

    def filter_by_project(self, queryset, name, value):
        try:
            project = models.Project.objects.get(uuid=value)
        except models.Project.DoesNotExist:
            return queryset.none()

        project_users = get_project_users(project.id)
        return queryset.filter(id__in=project_users).distinct()

    def filter_organization_roles(self, queryset, name, value):
        roles = self.request.GET.getlist("organization_roles")
        return queryset.filter(
            userrole__role__name__in=roles, userrole__is_active=True
        ).distinct()

    def filter_project_roles(self, queryset, name, value):
        roles = self.request.GET.getlist("project_roles")
        return queryset.filter(
            userrole__role__name__in=roles, userrole__is_active=True
        ).distinct()

    def filter_query(self, queryset, name, value):
        q = (
            Q(first_name__icontains=value)
            | Q(last_name__icontains=value)
            | Q(civil_number__icontains=value)
            | Q(username__icontains=value)
            | Q(email__icontains=value)
        )

        if len(value.split()) > 1:
            q |= Q(first_name__icontains=value.split()[0])
            q |= Q(last_name__icontains=value.split()[1])

        query = queryset.filter(q)
        return query

    def filter_username_list(self, queryset, name, value):
        if not value:
            return queryset.none()

        usernames = {
            username.strip() for username in value.split(",") if username.strip()
        }
        if not usernames:
            return queryset.none()

        return queryset.filter(username__in=usernames).distinct()


class ConcatenatedNameOrderingBackend(BaseFilterBackend):
    """
    Provides ordering by a concatenated field of first_name, last_name, and username.
    Use the query parameter `o=concatenated_name` or `o=-concatenated_name`.
    """

    def filter_queryset(self, request, queryset, view):
        order_param = request.query_params.get("o")

        if order_param in ("concatenated_name", "-concatenated_name"):
            return queryset.annotate(
                concatenated_name=Concat("first_name", "last_name", "username")
            ).order_by(order_param)

        return queryset

    def get_schema_operation_parameters(self, view):
        """Declare the 'o' parameter for OpenAPI schema."""
        return [
            build_parameter_type(
                name="o",
                schema={
                    "type": "string",
                    "enum": ["concatenated_name", "-concatenated_name"],
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Ordering. Sort by a combination of first name, last name, and username.",
            )
        ]


class PermissionReviewFilter(django_filters.FilterSet):
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="reviewer__uuid", label="Reviewer UUID"
    )
    is_pending = django_filters.BooleanFilter(
        field_name="is_pending", label="Is pending"
    )
    o = django_filters.OrderingFilter(fields=("created", "closed"), label="Ordering")

    class Meta:
        fields = [
            "reviewer_uuid",
            "is_pending",
            "closed",
        ]


class CustomerPermissionReviewFilter(PermissionReviewFilter):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )

    class Meta:
        model = models.CustomerPermissionReview
        fields = PermissionReviewFilter.Meta.fields + [
            "customer_uuid",
        ]


class ProjectPermissionReviewFilter(PermissionReviewFilter):
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )

    class Meta:
        model = models.ProjectPermissionReview
        fields = PermissionReviewFilter.Meta.fields + [
            "project_uuid",
        ]


class ProjectEndDateChangeRequestFilter(django_filters.FilterSet):
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    created_by_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="created_by__uuid",
        label="Created by UUID",
    )
    state = core_filters.ReviewStateFilter(distinct=False)

    class Meta:
        model = models.ProjectEndDateChangeRequest
        fields = []


class SshKeyFilter(core_filters.CreatedModifiedFilter, NameFilterSet):
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="User UUID"
    )

    o = django_filters.OrderingFilter(fields=("name",), label="Ordering")

    class Meta:
        model = core_models.SshPublicKey
        fields = [
            "name",
            "fingerprint_md5",
            "fingerprint_sha256",
            "fingerprint_sha512",
            "user_uuid",
            "is_shared",
        ]


class ServiceTypeFilter(django_filters.Filter):
    def filter(self, qs, value):
        value = SupportedServices.get_filter_mapping().get(value)
        return super().filter(qs, value)


class ServiceSettingsFilter(NameFilterSet):
    type = ServiceTypeFilter(label="Type")
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices,
        label="State",
        distinct=False,
    )
    customer = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )
    scope_uuid = core_filters.RelatedUUIDFilter(
        method=get_generic_field_filter(
            models_to_search=models.BaseResource.get_all_models()
        ),
        label="Scope UUID",
    )

    class Meta:
        model = models.ServiceSettings
        fields = ("name", "type", "state", "shared", "scope_uuid")


class ServiceSettingsScopeFilterBackend(core_filters.GenericKeyFilterBackend):
    def get_related_models(self):
        return models.BaseResource.get_all_models()

    def get_field_name(self):
        return "scope"


class BaseResourceFilter(NameFilterSet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["o"] = django_filters.OrderingFilter(
            fields=self.ORDERING_FIELDS, label="Ordering"
        )

    # customer
    customer = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="Customer UUID",
    )
    customer_name = django_filters.CharFilter(
        field_name="project__customer__name",
        lookup_expr="icontains",
        label="Customer name",
    )
    customer_native_name = django_filters.CharFilter(
        field_name="project__customer__native_name",
        lookup_expr="icontains",
        label="Customer native name",
    )
    customer_abbreviation = django_filters.CharFilter(
        field_name="project__customer__abbreviation",
        lookup_expr="icontains",
        label="Customer abbreviation",
    )
    # project
    project = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    project_name = django_filters.CharFilter(
        field_name="project__name", lookup_expr="icontains", label="Project name"
    )
    # service settings
    service_settings_uuid = core_filters.RelatedUUIDFilter(
        view_name="servicesettings-detail",
        field_name="service_settings__uuid",
        label="Service settings UUID",
    )
    service_settings_name = django_filters.CharFilter(
        field_name="service_settings__name",
        lookup_expr="icontains",
        label="Service settings name",
    )
    # resource
    description = django_filters.CharFilter(
        lookup_expr="icontains", label="Description"
    )
    # distinct=False on every choice filter of a column: the default wraps
    # the whole list query in SELECT DISTINCT, which removes no row and only
    # costs. core's test_filter_distinct
    # guards it.
    state = core_filters.MappedMultipleChoiceFilter(
        CoreStates.choices, label="State", distinct=False
    )
    backend_id = django_filters.CharFilter(
        field_name="backend_id", lookup_expr="exact", label="Backend ID"
    )
    external_ip = core_filters.EmptyFilter(label="External IP")
    can_manage = django_filters.BooleanFilter(
        label="Can manage", method="filter_can_manage"
    )

    def filter_can_manage(self, queryset, name, value):
        user = self.request.user

        if user.is_staff:
            return queryset

        # Get projects where user is admin or manager
        managed_projects = get_connected_projects(
            user, [RoleEnum.PROJECT_ADMIN, RoleEnum.PROJECT_MANAGER]
        )

        # Get customers where user is owner
        owned_customers = get_connected_customers(user, RoleEnum.CUSTOMER_OWNER)

        # Filter resources by project or customer
        return queryset.filter(
            Q(project__in=managed_projects) | Q(project__customer__in=owned_customers)
        ).distinct()

    ORDERING_FIELDS = (
        ("name", "name"),
        ("state", "state"),
        ("project__customer__name", "customer_name"),
        (
            "project__customer__native_name",
            "customer_native_name",
        ),
        (
            "project__customer__abbreviation",
            "customer_abbreviation",
        ),
        ("project__name", "project_name"),
        ("service_settings__name", "service_name"),
        ("created", "created"),
    )

    class Meta:
        model = models.BaseResource
        fields = (
            # customer
            "customer",
            "customer_uuid",
            "customer_name",
            "customer_native_name",
            "customer_abbreviation",
            # project
            "project",
            "project_uuid",
            "project_name",
            # service settings
            "service_settings_name",
            "service_settings_uuid",
            # resource
            "name",
            "name_exact",
            "description",
            "state",
            "backend_id",
        )


class StartTimeFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        order_by = get_ordering(request)
        if order_by not in ("start_time", "-start_time"):
            return queryset
        return order_with_nulls(queryset, order_by)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="o",
                schema={
                    "type": "string",
                    "enum": ["start_time", "-start_time"],
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Ordering. Sort by start time.",
            )
        ]


class BaseServicePropertyFilter(NameFilterSet):
    class Meta:
        fields = ("name",)


class ServicePropertySettingsFilter(BaseServicePropertyFilter):
    settings_uuid = core_filters.RelatedUUIDFilter(
        view_name="servicesettings-detail",
        field_name="settings__uuid",
        label="Settings UUID",
    )
    settings = core_filters.URLFilter(
        view_name="servicesettings-detail",
        field_name="settings__uuid",
        distinct=True,
        label="Settings URL",
    )

    class Meta(BaseServicePropertyFilter.Meta):
        fields = BaseServicePropertyFilter.Meta.fields + ("settings",)


class OrganizationGroupFilter(NameFilterSet):
    parent = core_filters.RelatedUUIDFilter(
        view_name="organization-group-detail",
        field_name="parent__uuid",
        label="Parent UUID",
    )

    class Meta:
        model = models.OrganizationGroup
        fields = [
            "name",
            "backend_id",
        ]


class AffiliatedOrganizationFilter(NameFilterSet):
    query = django_filters.CharFilter(method="filter_query", label="Search")
    code = django_filters.CharFilter(lookup_expr="iexact", label="Code")
    abbreviation = django_filters.CharFilter(
        lookup_expr="icontains", label="Abbreviation"
    )
    country = django_filters.CharFilter(lookup_expr="exact", label="Country")
    default_for_customer = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="default_for_customers__uuid",
        label="Limit to a customer's default affiliation list",
    )

    class Meta:
        model = models.AffiliatedOrganization
        fields = [
            "query",
            "name",
            "code",
            "abbreviation",
            "country",
            "default_for_customer",
        ]

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(name__icontains=value)
            | Q(code__icontains=value)
            | Q(abbreviation__icontains=value)
        )


class NaturalCodeOrderingFilter(django_filters.OrderingFilter):
    """OrderingFilter that sorts 'code' field naturally (1, 2, 10 not 1, 10, 2)."""

    def filter(self, qs, value):
        if not value:
            return qs
        ordering = []
        for field in value:
            bare = field.lstrip("-")
            desc = field.startswith("-")
            if bare == "code":
                length_expr = Length("code")
                if desc:
                    ordering.extend([length_expr.desc(), "-code"])
                else:
                    ordering.extend([length_expr.asc(), "code"])
            else:
                # The parameter is the public name; order by the field it maps to.
                ordering.append(self.get_ordering_value(field))
        return qs.order_by(*ordering)


class ScienceDomainFilter(NameFilterSet):
    o = NaturalCodeOrderingFilter(
        fields=(
            ("name", "name"),
            ("code", "code"),
        ),
    )

    class Meta:
        model = models.ScienceDomain
        fields = ["name"]


class ScienceSubDomainFilter(NameFilterSet):
    query = django_filters.CharFilter(
        method="filter_query",
        label=(
            "Sub-domains matching every word, each in the code or name of the "
            "sub-domain or the code, name or description of its domain"
        ),
    )
    domain_uuid = core_filters.RelatedUUIDFilter(
        view_name="science-domain-detail",
        field_name="domain__uuid",
        label="Domain UUID",
    )
    domain_name = django_filters.CharFilter(
        field_name="domain__name",
        lookup_expr="icontains",
        label="Domain name",
    )
    o = NaturalCodeOrderingFilter(
        fields=(
            ("name", "name"),
            ("code", "code"),
            ("domain__name", "domain_name"),
            ("projects_count", "projects_count"),
        ),
    )

    class Meta:
        model = models.ScienceSubDomain
        fields = ["name", "domain_uuid", "domain_name"]

    def filter_query(self, queryset, name, value):
        for word in value.split():
            queryset = queryset.filter(
                Q(code__icontains=word)
                | Q(name__icontains=word)
                | Q(domain__code__icontains=word)
                | Q(domain__name__icontains=word)
                | Q(domain__description__icontains=word)
            )
        return queryset


class UserAgreementsFilter(django_filters.FilterSet):
    # Note: language filtering is handled in the viewset with fallback logic
    class Meta:
        model = models.UserAgreement
        fields = [
            "agreement_type",
        ]


class UserRolesFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        customer_uuid = view.kwargs.get("customer_uuid")
        if not customer_uuid:
            return queryset

        customer = get_object_or_404(models.Customer, uuid=customer_uuid)

        project_roles = request.query_params.getlist("project_role")
        organization_roles = request.query_params.getlist("organization_role")

        query = Q()

        if project_roles:
            # Filter project permissions by current customer
            projects = models.Project.available_objects.filter(
                customer=customer
            ).values_list("id", flat=True)
            project_users = get_project_users(projects, project_roles)
            query = query | Q(id__in=project_users)

        if organization_roles:
            # Filter customer permissions by current customer
            customer_users = get_customer_users(customer.id, organization_roles)
            query = query | Q(id__in=customer_users)

        return queryset.filter(query)

    def get_schema_operation_parameters(self, view):
        """
        Declare role parameters for OpenAPI schema.
        """
        return [
            build_parameter_type(
                name="project_role",
                schema={
                    "type": "array",
                    "items": {
                        # Use anyOf to allow enum OR a generic string
                        "anyOf": [
                            {
                                "type": "string",
                                "enum": [role.value for role in SYSTEM_PROJECT_ROLES],
                            },
                            {
                                # This second schema allows any other string value
                                "type": "string"
                            },
                        ],
                    },
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by one or more project roles. "
                "Select a standard role or provide a custom role string. "
                "Can be specified multiple times.",
            ),
            build_parameter_type(
                name="organization_role",
                schema={
                    "type": "array",
                    "items": {
                        # Use anyOf to allow enum OR a generic string
                        "anyOf": [
                            {
                                "type": "string",
                                "enum": [role.value for role in SYSTEM_CUSTOMER_ROLES],
                            },
                            {
                                # This second schema allows any other string value
                                "type": "string"
                            },
                        ],
                    },
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by one or more organization roles. "
                "Select a standard role or provide a custom role string. "
                "Can be specified multiple times.",
            ),
        ]


class ProjectEstimatedCostFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        order_by = get_ordering(request)
        if order_by not in ("estimated_cost", "-estimated_cost"):
            return queryset

        estimated_cost = structure_hooks.get_project_estimated_cost_subquery()
        if estimated_cost is None:
            return queryset
        # Projects read through a read-only grant hide their cost, so they
        # sort as if they had none rather than revealing how they rank.
        hidden = (
            get_read_only_only_project_ids(request.user)
            if is_read_only_project_action(view)
            else set()
        )
        if hidden:
            estimated_cost = Case(
                When(pk__in=hidden, then=Value(None)),
                default=estimated_cost,
                output_field=FloatField(),
            )
        queryset = queryset.annotate(estimated_cost=estimated_cost)
        return order_with_nulls(queryset, order_by)

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="o",
                schema={
                    "type": "string",
                    "enum": ["estimated_cost", "-estimated_cost"],
                },
                location=OpenApiParameter.QUERY,
                required=False,
                description="Ordering. Sort by estimated cost.",
            )
        ]


class NotificationTemplateFilter(NameFilterSet):
    path = django_filters.CharFilter(lookup_expr="icontains", label="Path")
    path_exact = django_filters.CharFilter(
        field_name="path", lookup_expr="exact", label="Path (exact)"
    )
    is_overridden = django_filters.BooleanFilter(
        method="filter_is_overridden", label="Is overridden"
    )

    class Meta:
        model = core_models.NotificationTemplate
        fields = [
            "name",
            "path",
            "is_overridden",
        ]

    def filter_is_overridden(self, queryset, name, value):
        overridden_uuids = [
            obj.uuid for obj in queryset if template_utils.is_template_overridden(obj)
        ]
        if value:
            return queryset.filter(uuid__in=overridden_uuids)
        return queryset.exclude(uuid__in=overridden_uuids)


class NotificationFilter(django_filters.FilterSet):
    # A notification has a key and a description, no name: search them with query.
    query = django_filters.CharFilter(
        method="filter_query", label="Filter by key or description"
    )
    is_overridden = django_filters.BooleanFilter(
        method="filter_is_overridden", label="Is overridden"
    )

    class Meta:
        model = core_models.Notification
        fields = ["key", "description", "is_overridden"]

    def filter_query(self, queryset, name, value):
        query = queryset.filter(
            Q(key__icontains=value) | Q(description__icontains=value)
        )
        return query

    def filter_is_overridden(self, queryset, name, value):
        overridden_notifications = [
            notification.uuid
            for notification in queryset
            if any(
                template_utils.is_template_overridden(t)
                for t in notification.templates.all()
            )
            == value
        ]
        return queryset.filter(uuid__in=overridden_notifications)


class AccessSubnetFilter(django_filters.FilterSet):
    customer = core_filters.URLFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer URL",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )
    inet = django_filters.CharFilter(lookup_expr="icontains", label="Inet")
    description = django_filters.CharFilter(
        lookup_expr="icontains", label="Description"
    )
    applies_to_portal = django_filters.BooleanFilter(label="Applies to portal")
    is_staff_managed = django_filters.BooleanFilter(label="Is staff managed")
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering",
        label="Offering UUID",
    )

    def filter_offering(self, queryset, name, value):
        """Entries scoped to the given offering.

        The scope table lives in the marketplace, and AccessSubnet deliberately
        exposes no reverse accessor to it, so this delegates through the
        structure hooks registry.
        """
        return structure_hooks.filter_access_subnets_by_offering(queryset, value)

    class Meta:
        model = models.AccessSubnet
        fields = [
            "customer",
            "customer_uuid",
            "inet",
            "description",
            "applies_to_portal",
            "is_staff_managed",
            "offering_uuid",
        ]


class AccessSubnetOrderingFilter(rf_filters.OrderingFilter):
    """Ordering that also understands the per-offering columns.

    Most columns map to a field and sort natively. An offering column does not:
    "sorted by whether this entry applies to offering X" carries the offering
    identity in the sort key itself, which ``ordering_fields`` cannot express
    because the set of offerings is data, not a fixed list.

    Such a term is spelled ``o=offering:<uuid>`` and is resolved into an
    annotated ``Exists`` for that offering. Anything else is validated against
    the view's ``ordering_fields`` exactly as the parent would, so this does not
    become a way to order by arbitrary columns.
    """

    OFFERING_PREFIX = "offering:"

    def filter_queryset(self, request, queryset, view):
        terms = [
            term.strip()
            for value in request.query_params.getlist(self.ordering_param)
            for term in value.split(",")
            if term.strip()
        ]
        offering_terms = [
            term for term in terms if term.lstrip("-").startswith(self.OFFERING_PREFIX)
        ]
        if not offering_terms:
            return super().filter_queryset(request, queryset, view)

        allowed = set(getattr(view, "ordering_fields", ()) or ())
        annotations = {}
        ordering = []
        for term in terms:
            descending = term.startswith("-")
            key = term[1:] if descending else term
            if not key.startswith(self.OFFERING_PREFIX):
                # Same validation the parent applies: an unknown field is
                # dropped rather than passed through to order_by.
                if key in allowed:
                    ordering.append(term)
                continue
            offering_uuid = key[len(self.OFFERING_PREFIX) :]
            if not is_uuid_like(offering_uuid):
                continue
            exists_subquery = (
                structure_hooks.get_access_subnet_offering_exists_subquery(
                    offering_uuid
                )
            )
            if exists_subquery is None:
                continue
            alias = f"scope_{offering_uuid.replace('-', '')}"
            annotations[alias] = exists_subquery
            ordering.append(f"-{alias}" if descending else alias)

        if not ordering:
            return queryset
        return queryset.annotate(**annotations).order_by(*ordering)


class ExternalLinkFilter(django_filters.FilterSet):
    query = django_filters.CharFilter(
        method="filter_query", label="Filter by name, link or description"
    )

    class Meta:
        model = models.ExternalLink
        fields = ()

    def filter_query(self, queryset, name, value):
        if value:
            return queryset.filter(
                Q(name__icontains=value)
                | Q(link__icontains=value)
                | Q(description__icontains=value)
            ).distinct()
        return queryset


class CustomerUserFilter(GenericUserFilter):
    """``user_uuid`` filter kept in step with CustomerRoleFilter."""

    def filter_for_user(self, queryset, user):
        visible = super().filter_for_user(queryset, user)
        return _with_service_provider_organizations(queryset, visible, user)
