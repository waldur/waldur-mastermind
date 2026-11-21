from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend

from waldur_core.core import features
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.structure import filters as structure_filters

from . import filters, models, serializers

FEATURE = "infosystem.enabled"


class FeatureGatedMixin:
    """Every route 404s until the feature is enabled."""

    def initial(self, request, *args, **kwargs):
        if not features.is_enabled(FEATURE):
            raise Http404
        super().initial(request, *args, **kwargs)


class InfosystemViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    queryset = models.Infosystem.objects.all().select_related("customer", "project")
    serializer_class = serializers.InfosystemSerializer
    filter_backends = (DjangoFilterBackend, structure_filters.GenericRoleFilter)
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
    queryset = models.Component.objects.all().select_related(
        "infosystem", "infosystem__customer", "intended_plan"
    )
    serializer_class = serializers.ComponentSerializer
    filter_backends = (DjangoFilterBackend, structure_filters.GenericRoleFilter)
    filterset_class = filters.ComponentFilter
    lookup_field = "uuid"
    access_declarations = {"create": [serializers.CREATES_COMPONENT]}
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["infosystem.customer"])
    ]


class BindingViewSet(FeatureGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.Binding.objects.all().select_related(
        "component", "component__infosystem"
    )
    serializer_class = serializers.BindingSerializer
    filter_backends = (DjangoFilterBackend, structure_filters.GenericRoleFilter)
    filterset_class = filters.BindingFilter
    lookup_field = "uuid"
