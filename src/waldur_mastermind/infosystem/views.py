from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Count, F, Q
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend

from waldur_core.core import features
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.structure import filters as structure_filters
from waldur_core.structure.managers import get_connected_customers

from . import filters, models, serializers

FEATURE = "infosystem.enabled"


def is_module_enabled(key: str) -> bool:
    """A module of the infosystems, such as the cost estimation, works only
    while the infosystems themselves are enabled too."""
    return features.is_enabled(FEATURE) and features.is_enabled(key)


class FeatureGatedMixin:
    """Every route 404s until the feature is enabled, and an action of a
    module until that module is enabled too."""

    # The action's name, and the feature of the module it belongs to.
    module_features: dict[str, str] = {}

    def initial(self, request, *args, **kwargs):
        module = self.module_features.get(self.action)
        if not features.is_enabled(FEATURE) or (
            module and not is_module_enabled(module)
        ):
            raise Http404
        super().initial(request, *args, **kwargs)


class OwnOrganisationMixin:
    """A project that moved to another organisation still carries the old
    organisation's infosystems. Their project path would show them to the new
    organisation's project members, so such rows are visible only to staff,
    support and holders of a role in the infosystem's own organisation."""

    infosystem_path = ""

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return queryset
        prefix = f"{self.infosystem_path}__" if self.infosystem_path else ""
        return queryset.filter(
            Q(**{f"{prefix}project__isnull": True})
            | Q(**{f"{prefix}project__customer": F(f"{prefix}customer")})
            | Q(**{f"{prefix}customer__in": get_connected_customers(user)})
        )


class InfosystemViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    queryset = (
        models.Infosystem.objects.all()
        .select_related("customer", "project")
        .annotate(components_count=Count("components"))
        # An aggregate drops Meta.ordering from the query, so restate it.
        .order_by("name", "pk")
    )
    serializer_class = serializers.InfosystemSerializer
    # Anyone with a role in the organization, or in one of its projects, sees
    # its infosystems, to tell whether a resource is part of one.
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.InfosystemFilter
    lookup_field = "uuid"
    access_declarations = {"create": [serializers.CREATES_INFOSYSTEM]}
    update_permissions = partial_update_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]
    destroy_permissions = [
        permission_factory(PermissionEnum.DELETE_INFOSYSTEM, ["customer"])
    ]


class ComponentViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    infosystem_path = "infosystem"

    queryset = (
        models.Component.objects.all()
        .select_related("infosystem", "infosystem__customer", "intended_plan")
        .annotate(
            live_bindings_count=Count(
                "bindings", filter=Q(bindings__unbound_at__isnull=True)
            ),
            # Whose resources the component connects to, to tell whether a
            # project-level user may see its details.
            live_binding_project_ids=ArrayAgg(
                "bindings__resource__project_id",
                filter=Q(bindings__isnull=False, bindings__unbound_at__isnull=True),
                distinct=True,
            ),
        )
        .order_by("infosystem", "name", "pk")
    )
    serializer_class = serializers.ComponentSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.ComponentFilter
    lookup_field = "uuid"
    access_declarations = {"create": [serializers.CREATES_COMPONENT]}
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["infosystem.customer"])
    ]


class BindingViewSet(
    OwnOrganisationMixin, FeatureGatedMixin, core_views.ReadOnlyActionsViewSet
):
    infosystem_path = "component__infosystem"

    queryset = models.Binding.objects.all().select_related(
        "component", "component__infosystem"
    )
    serializer_class = serializers.BindingSerializer
    filter_backends = (DjangoFilterBackend, structure_filters.GenericRoleFilter)
    filterset_class = filters.BindingFilter
    lookup_field = "uuid"
