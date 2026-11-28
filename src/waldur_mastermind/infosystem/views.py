from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404
from django.utils.translation import gettext as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions, status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access, features
from waldur_core.core import views as core_views
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.permissions.views import UserRoleMixin

from . import (
    analysis,
    bindings,
    dependencies,
    discovery,
    enums,
    estimate,
    filters,
    log,
    models,
    serializers,
    suggestions,
)
from .drim import views as dr_views
from .permissions import on_infosystem, on_parent_infosystem

FEATURE = enums.FEATURE


def is_module_enabled(key: str) -> bool:
    """A module of the infosystems, such as the cost estimation, works only
    while the infosystems themselves are enabled too. A portal that conceals
    prices has no cost estimation."""
    if key == enums.COST_ESTIMATION and features.is_enabled(enums.CONCEAL_PRICES):
        return False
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


@access.describes(
    access.custom(
        "Staff, support and anyone with a role in the organization itself. "
        "A user with a role only in its projects while it shows billing in "
        "its projects."
    ),
    needs_object=True,
)
def prices_shown(request, view, infosystem=None):
    if infosystem is None:
        return
    # 403 rather than 404: the caller sees the infosystem itself, so its
    # estimate route is not hidden, and the reason lets a client drop its
    # cost view instead of reporting the infosystem gone.
    reason = estimate.refusal(request.user, infosystem)
    if reason:
        raise exceptions.PermissionDenied(reason)


def _component_shown(details, component) -> bool:
    return details.shown(
        component,
        component.bindings.filter(unbound_at__isnull=True).values_list(
            "resource__project_id", flat=True
        ),
    )


def _narrowing(user, infosystem, details):
    """The projects whose costs the user sees (None for all) and the
    components whose resources are not listed to them: the list would show
    what the components connect to. A component whose details the caller may
    not see is not priced either: its plan is one of those details."""
    projects = estimate.visible_projects(user, infosystem)
    hidden = frozenset()
    if projects is not None:
        hidden = frozenset(
            component.pk
            for component in infosystem.components.select_related("infosystem")
            if not _component_shown(details, component)
        )
    return projects, hidden


class InfosystemViewSet(
    FeatureGatedMixin,
    UserRoleMixin,
    dr_views.InfosystemDRMixin,
    core_views.ActionsViewSet,
):
    queryset = (
        models.Infosystem.objects.all()
        .select_related("customer", "project")
        .annotate(components_count=Count("components"))
        .prefetch_related(
            # The components other infosystems refer to, with the references,
            # for referenced_by.
            Prefetch(
                "components",
                queryset=models.Component.objects.filter(references__isnull=False)
                .distinct()
                .prefetch_related(
                    Prefetch(
                        "references",
                        queryset=models.Component.objects.select_related("infosystem"),
                    )
                ),
                to_attr="shared_components",
            )
        )
        # An aggregate drops Meta.ordering from the query, so restate it.
        .order_by("name", "pk")
    )
    serializer_class = serializers.InfosystemSerializer
    # Anyone with a role in the organization, or in one of its projects, sees
    # its infosystems, to tell whether a resource is part of one.
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.InfosystemFilter
    lookup_field = "uuid"
    module_features = {
        "analysis": enums.RESILIENCE,
        "estimate": enums.COST_ESTIMATION,
        "suggestions": enums.COST_ESTIMATION,
        "copy_targets": enums.DISASTER_RECOVERY,
        **{name: enums.DISASTER_RECOVERY for name in dr_views.DR_ACTIONS},
    }
    access_declarations = {
        "create": [serializers.CREATES_INFOSYSTEM],
        # DiscoveryRequestSerializer checks the permission on the organization
        # the request names.
        "discover": [serializers.CREATES_INFOSYSTEM],
        # So does DetectRequestSerializer.
        "detect_proposed_dependencies": [serializers.CREATES_INFOSYSTEM],
        # A simulation that saves nothing, so reading the infosystem is enough.
        "estimate": [
            access.custom(
                "Whoever sees the infosystem, as retrieve shows it. It prices "
                "plans the organization may order only, and shows a user with "
                "no role in the organization itself the costs of their "
                "projects only."
            )
        ],
        "suggestions": [
            access.custom(
                "Whoever sees the infosystem, as retrieve shows it. A user "
                "with no role in the organization itself is suggested changes "
                "to the resources of their projects only."
            )
        ],
        "copy_targets": [
            access.custom(
                "Whoever sees the infosystem, as retrieve shows it. A user "
                "with no role in the organization itself may ask about the "
                "resources of their projects only."
            )
        ],
    }
    update_permissions = partial_update_permissions = on_infosystem(
        PermissionEnum.UPDATE_INFOSYSTEM
    )
    destroy_permissions = on_infosystem(PermissionEnum.DELETE_INFOSYSTEM)
    # The team: list_users, add_user, update_user and delete_user, described
    # by UserRoleMixin. UserRoleMutateSerializer checks the INFOSYSTEM.*_
    # PERMISSION permissions on the infosystem or its organization, so an
    # infosystem manager runs its own team and an owner every team.
    add_user_permissions = update_user_permissions = delete_user_permissions = []
    # Read actions that look the infosystem up as retrieve does.
    access_filtered_actions = (
        "analysis",
        "dr_policy",
        "dr_manifest",
        "dr_preflight",
        "dr_recovery_plan",
        "dr_plan",
        "dr_validation_report",
    )

    def perform_create(self, serializer):
        super().perform_create(serializer)
        log.emit(
            serializer.instance,
            EventType.INFOSYSTEM_CREATED,
            "Infosystem {infosystem_name} has been created.",
        )

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        # Retiring ends the bindings, and a new project narrows them.
        super().perform_update(serializer)
        infosystem = serializer.instance
        changed = log.changes(infosystem, before)
        if changed:
            log.emit(
                infosystem,
                EventType.INFOSYSTEM_UPDATED,
                "Infosystem {infosystem_name} has been updated.",
                changes=changed,
                state=infosystem.state,
            )
        bindings.sync_infosystem(infosystem)

    def perform_destroy(self, instance):
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            log.emit(
                instance,
                EventType.INFOSYSTEM_DELETED,
                "Infosystem {infosystem_name} has been deleted.",
            )
            super().perform_destroy(instance)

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

    reevaluate_permissions = on_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)

    @extend_schema(
        request=serializers.EstimateRequestSerializer,
        responses={200: serializers.EstimateSerializer},
        description=(
            "Price changes to the infosystem as the next invoice will bill "
            "them. Nothing is saved. Refused with 403 while prices are "
            "concealed, except to staff and support. A user with no role in "
            "the organization itself is refused while the organization hides "
            "billing in its projects, and otherwise sees only the resources of "
            "their projects, without the organization's totals. A refused "
            "change answers 400 with the reason in changes and, when one "
            "change is to blame, its position in change_index."
        ),
    )
    @action(detail=True, methods=["post"])
    def estimate(self, request, uuid=None):
        """Price changes to the infosystem as the next invoice will bill them.
        Nothing is saved."""
        infosystem = self.get_object()
        serializer = serializers.EstimateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        month = serializer.validated_data.get("month")
        details = filters.ComponentDetails(request.user)
        for index, change in enumerate(serializer.validated_data["changes"]):
            component = change.get("component")
            if component is not None and not _component_shown(details, component):
                raise exceptions.ValidationError(
                    {
                        "changes": [
                            _(
                                "Only a planned component of this infosystem can be added."
                            )
                        ],
                        "change_index": index,
                    }
                )
        projects, hidden = _narrowing(request.user, infosystem, details)
        try:
            result = estimate.estimate(
                infosystem,
                serializer.validated_data["changes"],
                month,
                projects,
                hidden,
                user=request.user,
            )
        except estimate.EstimateError as e:
            error = {"changes": [str(e)]}
            if e.index is not None:
                error["change_index"] = e.index
            raise exceptions.ValidationError(error)
        return Response(serializers.EstimateSerializer(result).data)

    estimate_permissions = [prices_shown]

    @extend_schema(
        parameters=[serializers.SuggestionQuerySerializer],
        filters=False,
        responses={200: serializers.SuggestionSerializer(many=True)},
        description=(
            "What could change in the infosystem: copies of components that "
            "rest on one resource or have fewer than expected, planned "
            "components to order, cheaper plans in the same offering, "
            "scheduled price changes and resources on plans with no price. "
            "Each change is priced as the estimate prices it; at most ten, "
            "the most valuable first. Refused with 403 as the estimate is. A "
            "user with no role in the organization itself is suggested "
            "changes to the resources of their projects only."
        ),
    )
    @action(detail=True, methods=["get"])
    def suggestions(self, request, uuid=None):
        """What could change in the infosystem, each change priced."""
        infosystem = self.get_object()
        query = serializers.SuggestionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        projects, hidden = _narrowing(
            request.user, infosystem, filters.ComponentDetails(request.user)
        )
        try:
            result = suggestions.suggest(
                infosystem, query.validated_data.get("month"), projects, hidden
            )
        except estimate.EstimateError as e:
            raise exceptions.ValidationError({"month": [str(e)]})
        return Response(serializers.SuggestionSerializer(result, many=True).data)

    suggestions_permissions = [prices_shown]

    @extend_schema(
        parameters=[serializers.CopyTargetsQuerySerializer],
        filters=False,
        responses={200: serializers.CopyTargetSerializer(many=True)},
        description=(
            "Where a copy of a resource bound to the infosystem could go: "
            "offerings of its provider and category that the organization may "
            "order from, other sites first, each with the plan a copy would "
            "take. Refused with 403 as the estimate is."
        ),
    )
    @action(detail=True, methods=["get"])
    def copy_targets(self, request, uuid=None):
        """Where a copy of a resource of the infosystem could go."""
        infosystem = self.get_object()
        query = serializers.CopyTargetsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        projects = estimate.visible_projects(request.user, infosystem)
        bound = {
            resource.uuid.hex: resource
            for resource in estimate.bound_resources(infosystem).values()
        }
        resource = bound.get(query.validated_data["resource"].replace("-", ""))
        if resource is None or (
            projects is not None and resource.project_id not in projects
        ):
            raise exceptions.ValidationError(
                {"resource": [_("A resource bound to this infosystem is needed.")]}
            )
        targets = suggestions.copy_targets(infosystem, resource)
        return Response(
            serializers.CopyTargetSerializer(
                [suggestions.serialize_copy_target(t) for t in targets], many=True
            ).data
        )

    copy_targets_permissions = [prices_shown]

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

    preview_selector_permissions = on_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)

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
                    data["customer"],
                    data.get("project"),
                    user=request.user,
                    resource_uuids=data.get("resources"),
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
                    infosystem=infosystem,
                )
            ).data
        )

    discover_components_permissions = on_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)

    @extend_schema(
        request=None,
        responses={200: serializers.DetectResultSerializer},
        description=(
            "Suggest dependencies between the infosystem's components from the "
            "security-group rules of the OpenStack instances bound to them, "
            "and store them unconfirmed. A dependency already stored, a "
            "dismissed one too, is not suggested again."
        ),
    )
    @action(detail=True, methods=["post"])
    def detect_dependencies(self, request, uuid=None):
        created, detection = dependencies.detect_for_infosystem(self.get_object())
        return Response(
            serializers.DetectResultSerializer(
                {
                    "created": created,
                    **detection.report(lambda component: component.name),
                },
                context={"request": request},
            ).data
        )

    detect_dependencies_permissions = on_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)

    @extend_schema(
        operation_id="infosystems_detect_proposed_dependencies",
        request=serializers.DetectRequestSerializer,
        responses={200: serializers.DetectProposedResultSerializer},
        description=(
            "Suggest dependencies between proposed components, each a name and "
            "the resources it would hold, before the infosystem exists. Read "
            "from the security-group rules of the OpenStack instances among "
            "the resources. Nothing is saved."
        ),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="detect_dependencies",
        url_name="detect-proposed-dependencies",
    )
    def detect_proposed_dependencies(self, request):
        serializer = serializers.DetectRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        detection = dependencies.detect(serializer.validated_data["groups"])
        return Response(
            serializers.DetectProposedResultSerializer(
                {
                    "dependencies": [
                        {
                            "from_component": edge.from_key,
                            "to_component": edge.to_key,
                            "type": enums.DependencyTypes.DEPENDS_ON,
                            "criticality": enums.DependencyCriticalities.HARD,
                            "port": edge.port,
                            "protocol": edge.protocol,
                            "confidence": edge.confidence,
                            "detail": dependencies.detail_text(edge.detail),
                        }
                        for edge in detection.edges
                    ],
                    **detection.report(),
                }
            ).data
        )

    @extend_schema(responses={200: serializers.AnalysisSerializer})
    @action(detail=True, methods=["get"])
    def analysis(self, request, uuid=None):
        """Bindings, count drift and sites of each component, and the
        availability of the service calculated from the promises of the
        offerings along its service path, with the single points of failure
        on that path."""
        return Response(
            serializers.AnalysisSerializer(
                analysis.analyse(self.get_object(), request.user)
            ).data
        )


class ComponentViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    infosystem_path = "infosystem"

    def perform_create(self, serializer):
        super().perform_create(serializer)
        component = serializer.instance
        log.emit(
            component.infosystem,
            EventType.INFOSYSTEM_COMPONENT_CREATED,
            "Component {component_name} has been added to infosystem "
            "{infosystem_name}.",
            **log.component_context(component),
        )
        bindings.sync_component(component)

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        super().perform_update(serializer)
        component = serializer.instance
        changed = log.changes(component, before)
        if changed:
            log.emit(
                component.infosystem,
                EventType.INFOSYSTEM_COMPONENT_UPDATED,
                "Component {component_name} of infosystem {infosystem_name} "
                "has been updated.",
                changes=changed,
                **log.component_context(component),
            )
        bindings.sync_component(component)

    def perform_destroy(self, instance):
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            log.emit(
                instance.infosystem,
                EventType.INFOSYSTEM_COMPONENT_DELETED,
                "Component {component_name} has been removed from infosystem "
                "{infosystem_name}.",
                **log.component_context(instance),
            )
            super().perform_destroy(instance)

    queryset = (
        models.Component.objects.all()
        .select_related(
            "infosystem",
            "infosystem__customer",
            "intended_plan",
            "referenced",
            "referenced__infosystem",
        )
        .prefetch_related(
            Prefetch(
                "references",
                queryset=models.Component.objects.select_related("infosystem"),
            )
        )
        .annotate(
            # Distinct: the owner's bindings of a reference join in too.
            live_bindings_count=Count(
                "bindings",
                filter=Q(bindings__unbound_at__isnull=True),
                distinct=True,
            ),
            # Whose resources the component (or the owner of a reference)
            # connects to, to tell whether a project-level user may see its
            # details.
            **filters.live_binding_project_annotations(),
        )
        .order_by("infosystem", "name", "pk")
    )
    serializer_class = serializers.ComponentSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.ComponentFilter
    lookup_field = "uuid"
    access_declarations = {
        "create": [serializers.CREATES_COMPONENT, serializers.CREATES_REFERENCE]
    }
    update_permissions = partial_update_permissions = destroy_permissions = (
        on_parent_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)
    )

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
                {"resource": [_("Already bound to another component.")]},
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

    bind_permissions = unbind_permissions = on_parent_infosystem(
        PermissionEnum.UPDATE_INFOSYSTEM
    )


class BindingViewSet(FeatureGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.Binding.objects.all().select_related(
        "component", "component__infosystem"
    )
    serializer_class = serializers.BindingSerializer
    # A project-level user sees the bindings of their projects' resources only.
    filter_backends = (DjangoFilterBackend, filters.BindingFilterBackend)
    filterset_class = filters.BindingFilter
    lookup_field = "uuid"


class DependencyViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    infosystem_path = "infosystem"
    queryset = models.Dependency.objects.all().select_related(
        "infosystem", "infosystem__customer", "from_component", "to_component"
    )
    serializer_class = serializers.DependencySerializer
    # A project-level user sees an edge only when they see the details of
    # both its components.
    filter_backends = (DjangoFilterBackend, filters.DependencyFilterBackend)
    filterset_class = filters.DependencyFilter
    lookup_field = "uuid"
    # DependencySerializer.validate checks the permission on the
    # organization of the components the request names.
    access_declarations = {"create": [serializers.CREATES_COMPONENT]}
    update_permissions = partial_update_permissions = destroy_permissions = (
        on_parent_infosystem(PermissionEnum.UPDATE_INFOSYSTEM)
    )

    def _save(self, serializer, locked_id, **kwargs):
        # The serializer checked for a cycle already; checked again with the
        # infosystem locked, so that two edges confirmed at once cannot
        # close one between them.
        data = serializer.validated_data
        instance = serializer.instance

        def value(name, default=None):
            if name in data:
                return data[name]
            return getattr(instance, name) if instance else default

        try:
            with transaction.atomic():
                models.Infosystem.objects.select_for_update().get(pk=locked_id)
                dependencies.assert_acyclic(
                    locked_id,
                    value("from_component"),
                    value("to_component"),
                    value("type", enums.DependencyTypes.DEPENDS_ON),
                    value("confirmed", True),
                    value("dismissed", False),
                    instance.pk if instance else None,
                )
                serializer.save(**kwargs)
        except IntegrityError:
            raise exceptions.ValidationError(
                {"port": [_("This dependency already exists.")]}
            )

    def _emit(self, dependency, event_type, message, **context):
        log.emit(
            dependency.infosystem,
            event_type,
            message,
            **log.dependency_context(dependency),
            **context,
        )

    def perform_create(self, serializer):
        infosystem_id = serializer.validated_data["from_component"].infosystem_id
        self._save(
            serializer,
            infosystem_id,
            infosystem_id=infosystem_id,
            origin=enums.DependencyOrigins.USER,
        )
        self._emit(
            serializer.instance,
            EventType.INFOSYSTEM_DEPENDENCY_CREATED,
            "Dependency {from_component_name} → {to_component_name} has been "
            "added to infosystem {infosystem_name}.",
        )

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        was_confirmed = serializer.instance.confirmed
        was_dismissed = serializer.instance.dismissed
        self._save(serializer, serializer.instance.infosystem_id)
        dependency = serializer.instance
        changed = log.changes(dependency, before)
        if not changed:
            return
        if dependency.confirmed and not was_confirmed:
            event_type = EventType.INFOSYSTEM_DEPENDENCY_CONFIRMED
            message = (
                "Dependency {from_component_name} → {to_component_name} of "
                "infosystem {infosystem_name} has been confirmed."
            )
        elif dependency.dismissed and not was_dismissed:
            event_type = EventType.INFOSYSTEM_DEPENDENCY_DISMISSED
            message = (
                "Dependency {from_component_name} → {to_component_name} of "
                "infosystem {infosystem_name} has been dismissed."
            )
        else:
            event_type = EventType.INFOSYSTEM_DEPENDENCY_UPDATED
            message = (
                "Dependency {from_component_name} → {to_component_name} of "
                "infosystem {infosystem_name} has been updated."
            )
        self._emit(dependency, event_type, message, changes=changed)

    def perform_destroy(self, instance):
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            self._emit(
                instance,
                EventType.INFOSYSTEM_DEPENDENCY_DELETED,
                "Dependency {from_component_name} → {to_component_name} has been "
                "removed from infosystem {infosystem_name}.",
            )
            super().perform_destroy(instance)


class OfferingPromiseViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    """The availability each offering promises, which the resilience analysis
    of infosystems calculates from. Stated by the offering's provider: for a
    per-tenant child offering, the provider of its parent."""

    queryset = models.OfferingPromise.objects.all().select_related(
        "offering",
        "offering__customer",
        "offering__parent__customer",
        "modified_by",
    )
    serializer_class = serializers.OfferingPromiseSerializer
    filter_backends = (DjangoFilterBackend, filters.OfferingPromiseFilterBackend)
    filterset_class = filters.OfferingPromiseFilter
    lookup_field = "uuid"
    module_features = {
        name: enums.RESILIENCE
        for name in (
            "list",
            "retrieve",
            "create",
            "update",
            "partial_update",
            "destroy",
        )
    }
    access_declarations = {"create": [serializers.STATES_PROMISE]}
    # The provider of a per-tenant child offering is its parent's, not the
    # consumer organization the child belongs to.
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_OFFERING, ["provider"])
    ]

    def _emit(self, promise, verb: str):
        log.emit_for_offering(
            promise.offering,
            EventType.INFOSYSTEM_OFFERING_PROMISE_UPDATED,
            f"Availability promise of offering {{offering_name}} has been {verb}.",
            **log.promise_context(promise, deleted=verb == "deleted"),
        )

    def perform_create(self, serializer):
        serializer.save(modified_by=self.request.user)
        self._emit(serializer.instance, "set")

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        serializer.save(modified_by=self.request.user)
        changed = log.changes(serializer.instance, before)
        if changed:
            self._emit(serializer.instance, "updated")

    def perform_destroy(self, instance):
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            self._emit(instance, "deleted")
            super().perform_destroy(instance)
