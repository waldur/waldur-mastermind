from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Count, Q
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import features
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory

from . import analysis, bindings, discovery, enums, filters, models, serializers

FEATURE = enums.FEATURE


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
    module_features = {"analysis": enums.RESILIENCE}
    access_declarations = {
        "create": [serializers.CREATES_INFOSYSTEM],
        # DiscoveryRequestSerializer checks the permission on the organization
        # the request names.
        "discover": [serializers.CREATES_INFOSYSTEM],
    }
    update_permissions = partial_update_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]
    destroy_permissions = [
        permission_factory(PermissionEnum.DELETE_INFOSYSTEM, ["customer"])
    ]
    # Read actions that look the infosystem up as retrieve does.
    access_filtered_actions = ("analysis",)

    def perform_update(self, serializer):
        # Retiring ends the bindings, and a new project narrows them.
        super().perform_update(serializer)
        bindings.sync_infosystem(serializer.instance)

    @extend_schema(
        request=None, responses={200: serializers.ReevaluateResultSerializer}
    )
    @action(detail=True, methods=["post"])
    def reevaluate(self, request, uuid=None):
        """Bind the resources the components select now, and end bindings
        that no longer fit."""
        result = bindings.sync_infosystem(self.get_object())
        return Response(
            serializers.ReevaluateResultSerializer(
                {"bound": len(result.bound), "ended": len(result.ended)}
            ).data
        )

    reevaluate_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]

    @extend_schema(
        request=serializers.SelectorPreviewRequestSerializer,
        responses={200: serializers.SelectorPreviewSerializer},
    )
    @action(detail=True, methods=["post"])
    def preview_selector(self, request, uuid=None):
        """What a selector would bind now, without saving it. Given one of the
        infosystem's components, also what it would unbind of that
        component's selected resources."""
        infosystem = self.get_object()
        serializer = serializers.SelectorPreviewRequestSerializer(
            data=request.data,
            context={"request": request, "infosystem": infosystem},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return Response(
            serializers.SelectorPreviewSerializer(
                bindings.preview(
                    infosystem,
                    data["selector"],
                    component=data.get("component"),
                    user=request.user,
                )
            ).data
        )

    preview_selector_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]

    @extend_schema(
        request=serializers.DiscoveryRequestSerializer,
        responses={200: serializers.DiscoverySerializer},
    )
    @action(detail=False, methods=["post"])
    def discover(self, request):
        """Suggest components for a new infosystem from the resources of an
        organization (or one of its projects) that no infosystem holds yet."""
        serializer = serializers.DiscoveryRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return Response(
            serializers.DiscoverySerializer(
                discovery.discover(
                    data["customer"], data.get("project"), user=request.user
                )
            ).data
        )

    @extend_schema(request=None, responses={200: serializers.DiscoverySerializer})
    @action(detail=True, methods=["post"])
    def discover_components(self, request, uuid=None):
        """Suggest more components for this infosystem from the resources of
        its organization (or its project) that no infosystem holds yet."""
        infosystem = self.get_object()
        return Response(
            serializers.DiscoverySerializer(
                discovery.discover(
                    infosystem.customer,
                    infosystem.project,
                    user=request.user,
                    taken_names=infosystem.components.values_list("name", flat=True),
                )
            ).data
        )

    discover_components_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]

    @extend_schema(responses={200: serializers.AnalysisSerializer})
    @action(detail=True, methods=["get"])
    def analysis(self, request, uuid=None):
        """Bindings, count drift, single points of failure and sites of each
        component. Availability is unknown while offerings state no promise."""
        return Response(
            serializers.AnalysisSerializer(
                analysis.analyse(self.get_object(), request.user)
            ).data
        )


class ComponentViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    infosystem_path = "infosystem"

    def perform_create(self, serializer):
        super().perform_create(serializer)
        bindings.sync_component(serializer.instance)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        bindings.sync_component(serializer.instance)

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

    @extend_schema(
        request=serializers.BindRequestSerializer,
        responses={201: serializers.BindingSerializer},
    )
    @action(detail=True, methods=["post"])
    def bind(self, request, uuid=None):
        """Bind a resource, or an object inside it, to the component by hand.
        Manual bindings survive re-evaluation."""
        component = self.get_object()
        serializer = serializers.BindRequestSerializer(
            data=request.data, context={"component": component, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        binding = bindings.bind(
            component,
            data["resource"],
            enums.BindingOrigins.MANUAL,
            data["scope_kind"],
            data["scope_name"],
        )
        if binding is None:
            return Response(
                {"resource": ["Already bound to another component."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            serializers.BindingSerializer(binding, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=serializers.UnbindRequestSerializer,
        responses={200: serializers.BindingSerializer},
    )
    @action(detail=True, methods=["post"])
    def unbind(self, request, uuid=None):
        """End a binding of the component."""
        component = self.get_object()
        serializer = serializers.UnbindRequestSerializer(
            data=request.data, context={"component": component, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        binding = serializer.validated_data["binding"]
        bindings.end(binding, bindings.UNBOUND_BY_USER)
        return Response(
            serializers.BindingSerializer(binding, context={"request": request}).data
        )

    bind_permissions = unbind_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["infosystem.customer"])
    ]


class BindingViewSet(FeatureGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.Binding.objects.all().select_related(
        "component", "component__infosystem"
    )
    serializer_class = serializers.BindingSerializer
    # A project-level user sees the bindings of their projects' resources only.
    filter_backends = (DjangoFilterBackend, filters.BindingFilterBackend)
    filterset_class = filters.BindingFilter
    lookup_field = "uuid"
