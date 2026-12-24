import uuid as uuid_lib

import django_filters
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Q
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.logging.enums import EventType
from waldur_core.permissions.utils import get_scope_ids
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import enums, models

# Binding events name a resource, dependency events what a component
# connects to (see event_rows).
BINDING_EVENT_TYPES = (
    EventType.INFOSYSTEM_RESOURCE_BOUND,
    EventType.INFOSYSTEM_RESOURCE_UNBOUND,
)
DEPENDENCY_EVENT_TYPES = (
    EventType.INFOSYSTEM_DEPENDENCY_CREATED,
    EventType.INFOSYSTEM_DEPENDENCY_DETECTED,
    EventType.INFOSYSTEM_DEPENDENCY_CONFIRMED,
    EventType.INFOSYSTEM_DEPENDENCY_DISMISSED,
    EventType.INFOSYSTEM_DEPENDENCY_UPDATED,
    EventType.INFOSYSTEM_DEPENDENCY_DELETED,
    EventType.INFOSYSTEM_DEPENDENCY_UNBACKED,
    EventType.INFOSYSTEM_DEPENDENCY_BACKED,
)


def member_customer_ids(user):
    """Ids of the organizations in which the user holds a role, on the
    organization itself or on one of its projects."""
    return structure_models.Customer.objects.filter(
        Q(id__in=get_connected_customers(user))
        | Q(
            id__in=structure_models.Project.available_objects.filter(
                id__in=get_connected_projects(user)
            ).values("customer_id")
        )
    ).values("id")


def team_environment_ids(user):
    """Ids of the infosystems the user holds a role on themselves."""
    return get_scope_ids(
        user, ContentType.objects.get_for_model(models.InfosystemEnvironment)
    )


def visible_to(queryset, user, environment_path="", teams=True):
    """The rows of ``queryset`` whose infosystem (at ``infosystem_path``) the
    user may see: those of the organizations they hold a role in, on the
    organization or on one of its projects, and those of the infosystems
    whose team they are in. Staff and support see all; no user sees none.

    ``teams=False`` leaves the teams out, for rows that belong to an
    organization rather than to an infosystem."""
    if user is None or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    prefix = f"{environment_path}__" if environment_path else ""
    condition = Q(**{f"{prefix}customer__in": member_customer_ids(user)})
    if teams:
        field = f"{environment_path}_id" if environment_path else "pk"
        condition |= Q(**{f"{field}__in": team_environment_ids(user)})
    return queryset.filter(condition)


def resource_project_ids(user, customer_id):
    """The projects of the organization whose resources the user may see
    named in its infosystems: None for all of them (no user, staff, support
    and holders of a role on the organization itself), otherwise the ids of
    the projects where they hold a role."""
    if user is None or user.is_staff or user.is_support:
        return None
    if structure_models.Customer.objects.filter(
        pk=customer_id, id__in=get_connected_customers(user)
    ).exists():
        return None
    return set(get_connected_projects(user))


def _hex(value) -> str:
    try:
        return uuid_lib.UUID(str(value)).hex
    except (TypeError, ValueError):
        return ""


def owner_binding_project_ids(reference) -> list:
    """The projects of the resources the owner of a reference is bound to:
    annotated by the component list, prefetched by the analysis, or read."""
    if hasattr(reference, "referenced_live_binding_project_ids"):
        return reference.referenced_live_binding_project_ids or []
    owner = reference.referenced
    live = getattr(owner, "live_bindings", None)
    if live is not None:
        return [
            binding.resource.project_id if binding.resource else None
            for binding in live
        ]
    return list(
        owner.bindings.filter(models.live_bindings()).values_list(
            "resource__project_id", flat=True
        )
    )


class InfosystemEnvironmentVisibility:
    """Whether the user may see an infosystem, as the infosystem list shows
    them (``visible_to``), with one query for any number of infosystems."""

    def __init__(self, user):
        self.user = user
        self._customer_ids = None
        self._team_ids = None

    def shown(self, environment) -> bool:
        user = self.user
        if user is None:
            return True
        if not user.is_authenticated:
            return False
        if user.is_staff or user.is_support:
            return True
        if self._customer_ids is None or self._team_ids is None:
            self._customer_ids = set(
                member_customer_ids(user).values_list("id", flat=True)
            )
            self._team_ids = set(team_environment_ids(user))
        return (
            environment.customer_id in self._customer_ids
            or environment.pk in self._team_ids
        )


class ComponentDetails:
    """Whether a user may see what a component connects to.

    A project-level user (no role on the organization itself, not staff or
    support) sees a component's connections only when they all lie in their
    projects: every live binding's resource is in one of them, and the
    selector cannot reach another project, being manual or limited to one of
    their projects (by its own project_uuid or by the infosystem's project).
    Any other component is limited to its name, kind and role, so that
    nothing is said about resources in projects they cannot see.
    """

    def __init__(self, user):
        self.user = user
        self._projects = {}
        self._project_uuids = None

    def projects(self, customer_id):
        if customer_id not in self._projects:
            self._projects[customer_id] = resource_project_ids(self.user, customer_id)
        return self._projects[customer_id]

    def _uuids(self, projects) -> set:
        if self._project_uuids is None:
            self._project_uuids = {
                uuid.hex
                for uuid in structure_models.Project.objects.filter(
                    id__in=projects
                ).values_list("uuid", flat=True)
            }
        return self._project_uuids

    def shown(self, component, binding_project_ids) -> bool:
        """``binding_project_ids`` are the projects of the resources of the
        component's live bindings; None stands for a resource that is gone.

        A reference connects to what its owner connects to, so it is shown
        when the owner is; the ids given for it are ignored."""
        if component.kind == enums.ComponentKinds.REFERENCE:
            owner = component.referenced
            if owner is None:
                return True
            return self.shown(owner, owner_binding_project_ids(component))
        environment = component.environment
        projects = self.projects(environment.customer_id)
        if projects is None:
            return True
        if any(project_id not in projects for project_id in binding_project_ids):
            return False
        selector = component.selector or {}
        if selector.get("type") != enums.SelectorTypes.RESOURCE:
            return True
        if environment.project_id in projects:
            return True
        return _hex(selector.get("project_uuid")) in self._uuids(projects)


class OrganizationMemberFilterBackend(BaseFilterBackend):
    """Infosystems, and their components, of the organizations in which the
    caller holds a role, on the organization itself or on one of its
    projects; staff and support see all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        return visible_to(queryset, request.user, getattr(view, "environment_path", ""))


class InfosystemEnvironmentFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid"
    )
    linked_project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        method="filter_linked_project",
        label="Linked project UUID",
        help_text=(
            "Infosystems of the project, and those of the organization with a "
            "resource of the project bound to one of their components now."
        ),
    )
    state = django_filters.MultipleChoiceFilter(
        choices=enums.InfosystemStates.choices, distinct=False
    )
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )
    kind = django_filters.MultipleChoiceFilter(
        choices=enums.EnvironmentKinds.choices, distinct=False
    )
    o = django_filters.OrderingFilter(
        fields=("name", "created", "modified", ("infosystem__name", "infosystem_name"))
    )

    class Meta:
        model = models.InfosystemEnvironment
        fields = []

    def filter_linked_project(self, queryset, name, value):
        # A subquery, not a join through the bindings: the list counts the
        # components of each row, and a join would multiply them.
        bound = models.Binding.objects.filter(
            resource__project__uuid=value, unbound_at__isnull=True
        ).values("component__environment_id")
        return queryset.filter(Q(project__uuid=value) | Q(id__in=bound))


class ComponentFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )
    kind = django_filters.MultipleChoiceFilter(
        choices=enums.ComponentKinds.choices, distinct=False
    )
    role = django_filters.MultipleChoiceFilter(
        choices=enums.ComponentRoles.choices, distinct=False
    )

    class Meta:
        model = models.Component
        fields = []


class BindingFilter(django_filters.FilterSet):
    component_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-component-detail", field_name="component__uuid"
    )
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail",
        field_name="component__environment__uuid",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail", field_name="resource__uuid"
    )
    resource_project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="resource__project__uuid"
    )
    is_live = django_filters.BooleanFilter(method="filter_is_live")

    class Meta:
        model = models.Binding
        fields = []

    def filter_is_live(self, queryset, name, value):
        live = models.live_bindings()
        return queryset.filter(live) if value else queryset.exclude(live)


class BindingFilterBackend(BaseFilterBackend):
    """Bindings of the infosystems of organizations in which the caller holds
    a role: all of them with a role on the organization itself, otherwise
    those of resources in projects where they hold a role; staff and support
    see all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        queryset = visible_to(queryset, user, "component__environment")
        if user.is_staff or user.is_support:
            return queryset
        return queryset.filter(
            Q(component__environment__customer__in=get_connected_customers(user))
            | Q(resource__project__in=get_connected_projects(user))
        )


def live_binding_project_annotations() -> dict:
    """The projects of the resources a component, and the owner of a
    reference, are bound to now: what ComponentDetails needs to know."""
    return {
        "live_binding_project_ids": ArrayAgg(
            "bindings__resource__project_id",
            filter=models.live_bindings("bindings__"),
            distinct=True,
        ),
        "referenced_live_binding_project_ids": ArrayAgg(
            "referenced__bindings__resource__project_id",
            filter=models.live_bindings("referenced__bindings__"),
            distinct=True,
        ),
    }


def hidden_component_ids(user) -> set:
    """Ids of the components whose connections the user may not see (see
    ComponentDetails), among the infosystems they see at all."""
    if user is None or not user.is_authenticated or user.is_staff or user.is_support:
        return set()
    # The infosystems they see without a role on the organization itself:
    # through a project of it, or as a member of the infosystem's team.
    components = (
        models.Component.objects.filter(
            environment__in=visible_to(models.InfosystemEnvironment.objects.all(), user)
        )
        .exclude(environment__customer__in=get_connected_customers(user))
        .select_related("environment", "referenced", "referenced__environment")
        .annotate(**live_binding_project_annotations())
    )
    details = ComponentDetails(user)
    return {
        component.pk
        for component in components
        if not details.shown(
            component,
            # Annotated above.
            component.live_binding_project_ids or [],  # ty: ignore[missing-attribute]
        )
    }


class DependencyFilterBackend(BaseFilterBackend):
    """Dependencies of the infosystems the caller sees. A user whose only
    roles in the organization are on its projects sees an edge only when
    they may see the details of both its components; staff and support see
    all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        queryset = visible_to(queryset, user, "environment")
        hidden = hidden_component_ids(user)
        if hidden:
            queryset = queryset.exclude(
                Q(from_component__in=hidden) | Q(to_component__in=hidden)
            )
        return queryset


class DependencyFilter(django_filters.FilterSet):
    environment_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-environment-detail", field_name="environment__uuid"
    )
    component_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-component-detail",
        method="filter_component",
        label="Component UUID, at either end",
    )
    confirmed = django_filters.BooleanFilter()
    dismissed = django_filters.BooleanFilter()

    class Meta:
        model = models.Dependency
        fields = []

    def filter_component(self, queryset, name, value):
        return queryset.filter(
            Q(from_component__uuid=value) | Q(to_component__uuid=value)
        )


class OfferingPromiseFilterBackend(BaseFilterBackend):
    """The promises of the offerings the caller may see: those of
    organizations, service providers, projects and offerings they hold a role
    in, and those they may order. Staff and support see all."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if not user.is_authenticated:
            return queryset.none()
        offerings = catalog_models.Offering.objects.all()
        return queryset.filter(
            Q(offering__in=offerings.filter_for_user(user).values("pk"))
            | Q(
                offering__in=offerings.filter_by_ordering_availability_for_user(
                    user
                ).values("pk")
            )
        )


class OfferingPromiseFilter(django_filters.FilterSet):
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
    )

    class Meta:
        model = models.OfferingPromise
        fields = []


def event_rows(user, environment) -> Q | None:
    """Of the infosystem's events, those the user reads: all of them with a
    role on the organization itself, or as staff or support; otherwise none
    of the bindings of resources outside their projects, and none of the
    dependencies of components whose details they may not see (see
    ComponentDetails), as the binding and dependency lists show them."""
    projects = resource_project_ids(user, environment.customer_id)
    if projects is None:
        return None
    project_uuids = [
        uuid.hex
        for uuid in structure_models.Project.objects.filter(
            id__in=projects
        ).values_list("uuid", flat=True)
    ]
    hidden = [
        uuid.hex
        for uuid in models.Component.objects.filter(
            pk__in=hidden_component_ids(user), environment=environment
        ).values_list("uuid", flat=True)
    ]
    rows = ~Q(event_type__in=BINDING_EVENT_TYPES) | Q(
        context__resource_project_uuid__in=project_uuids
    )
    if hidden:
        rows &= ~Q(event_type__in=DEPENDENCY_EVENT_TYPES) | ~(
            Q(context__from_component_uuid__in=hidden)
            | Q(context__to_component_uuid__in=hidden)
        )
    return rows


class InfosystemFilterBackend(BaseFilterBackend):
    """Infosystems of the organizations in which the caller holds a role,
    and those with an environment whose team they are in; staff and support
    see all."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if user is None or not user.is_authenticated:
            return queryset.none()
        if user.is_staff or user.is_support:
            return queryset
        return queryset.filter(
            Q(customer__in=member_customer_ids(user))
            | Q(environments__in=team_environment_ids(user))
        ).distinct()


class InfosystemFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )

    class Meta:
        model = models.Infosystem
        fields = []


class InfosystemTemplateFilterBackend(BaseFilterBackend):
    """Published templates for everyone signed in; drafts for staff."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if user is None or not user.is_authenticated:
            return queryset.none()
        if user.is_staff:
            return queryset
        return queryset.filter(state=enums.TemplateStates.PUBLISHED)
