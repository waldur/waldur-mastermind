import django_filters
from django.db.models import Q
from rest_framework.filters import BaseFilterBackend

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)

from . import enums, models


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


def visible_to(queryset, user, infosystem_path=""):
    """The rows of ``queryset`` whose infosystem (at ``infosystem_path``) the
    user may see: those of the organizations they hold a role in, on the
    organization or on one of its projects. Staff and support see all; no
    user sees none."""
    if user is None or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    prefix = f"{infosystem_path}__" if infosystem_path else ""
    return queryset.filter(**{f"{prefix}customer__in": member_customer_ids(user)})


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


class OrganizationMemberFilterBackend(BaseFilterBackend):
    """Infosystems, and their components, of the organizations in which the
    caller holds a role, on the organization itself or on one of its
    projects; staff and support see all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        return visible_to(queryset, request.user, getattr(view, "infosystem_path", ""))


class InfosystemFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid"
    )
    state = django_filters.MultipleChoiceFilter(choices=enums.InfosystemStates.CHOICES)
    o = django_filters.OrderingFilter(fields=("name", "created", "modified"))

    class Meta:
        model = models.Infosystem
        fields = []


class ComponentFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )
    kind = django_filters.MultipleChoiceFilter(choices=enums.ComponentKinds.CHOICES)
    role = django_filters.MultipleChoiceFilter(choices=enums.ComponentRoles.CHOICES)

    class Meta:
        model = models.Component
        fields = []


class BindingFilter(django_filters.FilterSet):
    component_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-component-detail", field_name="component__uuid"
    )
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="component__infosystem__uuid"
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail", field_name="resource__uuid"
    )
    is_live = django_filters.BooleanFilter(
        field_name="unbound_at", lookup_expr="isnull"
    )

    class Meta:
        model = models.Binding
        fields = []


class BindingFilterBackend(BaseFilterBackend):
    """Bindings of the infosystems of organizations in which the caller holds
    a role: all of them with a role on the organization itself, otherwise
    those of resources in projects where they hold a role; staff and support
    see all.
    """

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        queryset = visible_to(queryset, user, "component__infosystem")
        if user.is_staff or user.is_support:
            return queryset
        return queryset.filter(
            Q(component__infosystem__customer__in=get_connected_customers(user))
            | Q(resource__project__in=get_connected_projects(user))
        )
