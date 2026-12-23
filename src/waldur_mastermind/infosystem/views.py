import uuid
from typing import TYPE_CHECKING, Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch
from django.http import Http404, HttpResponse
from django.utils.translation import gettext as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import views as core_views
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission, permission_factory
from waldur_core.permissions.views import UserRoleMixin
from waldur_core.structure import permissions as structure_permissions

from . import (
    analysis,
    bindings,
    capacity,
    dependencies,
    discovery,
    enums,
    estimate,
    filters,
    gating,
    log,
    models,
    serializers,
    service_pricing,
    suggestions,
    template_library,
    template_quotes,
)
from . import cost_plan_pdf as cost_plan_document
from . import permissions as environment_permissions
from .drim import views as dr_views
from .permissions import on_environment, on_parent_environment


class FeatureGatedMixin:
    """Every route 404s until the infosystems are on for the caller, and an
    action of a module until that module is on for them too."""

    # The action's name, and the feature of the module it belongs to.
    module_features: dict[str, str] = {}

    if TYPE_CHECKING:
        action: str

    def initial(self, request, *args, **kwargs):
        key = self.module_features.get(self.action) or enums.FEATURE
        if not gating.is_on(key, request.user):
            raise Http404
        # Mixed into view sets, which define it.
        super().initial(request, *args, **kwargs)  # ty: ignore[missing-attribute]


@access.describes(
    access.custom(
        "Staff, support and anyone with a role in the organization itself. "
        "A user with a role only in its projects while it shows billing in "
        "its projects."
    ),
    needs_object=True,
)
def prices_shown(request, view, environment=None):
    if environment is None:
        return
    # 403 rather than 404: the caller sees the infosystem itself, so its
    # estimate route is not hidden, and the reason lets a client drop its
    # cost view instead of reporting the infosystem gone.
    reason = estimate.refusal(request.user, environment)
    if reason:
        raise exceptions.PermissionDenied(reason)


def _component_shown(details, component) -> bool:
    return details.shown(
        component,
        component.bindings.filter(models.live_bindings()).values_list(
            "resource__project_id", flat=True
        ),
    )


def _narrowing(user, environment, details):
    """The projects whose costs the user sees (None for all) and the
    components whose resources are not listed to them: the list would show
    what the components connect to. A component whose details the caller may
    not see is not priced either: its plan is one of those details."""
    projects = estimate.visible_projects(user, environment)
    hidden = frozenset()
    if projects is not None:
        hidden = frozenset(
            component.pk
            for component in environment.components.select_related("environment")
            if not _component_shown(details, component)
        )
    return projects, hidden


class InfosystemEnvironmentViewSet(
    FeatureGatedMixin,
    UserRoleMixin,
    dr_views.InfosystemEnvironmentDRMixin,
    core_views.ActionsViewSet,
):
    queryset = (
        models.InfosystemEnvironment.objects.all()
        .select_related("customer", "project", "infosystem")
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
                        queryset=models.Component.objects.select_related("environment"),
                    )
                ),
                to_attr="shared_components",
            )
        )
        # An aggregate drops Meta.ordering from the query, so restate it.
        .order_by("name", "pk")
    )
    serializer_class = serializers.InfosystemEnvironmentSerializer
    # Anyone with a role in the organization, or in one of its projects, sees
    # its infosystems, to tell whether a resource is part of one.
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.InfosystemEnvironmentFilter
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
    update_permissions = partial_update_permissions = on_environment(
        PermissionEnum.UPDATE_INFOSYSTEM
    )
    destroy_permissions = on_environment(PermissionEnum.DELETE_INFOSYSTEM)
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
        environment = serializer.instance
        changed = log.changes(environment, before)
        if changed:
            log.emit(
                environment,
                EventType.INFOSYSTEM_UPDATED,
                "Infosystem {infosystem_name} has been updated.",
                changes=changed,
                state=environment.state,
            )
        bindings.sync_environment(environment)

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
        result = bindings.sync_environment(self.get_object())
        return Response(
            serializers.ReevaluateResultSerializer(
                {"bound": len(result.bound), "ended": len(result.ended)}
            ).data
        )

    reevaluate_permissions = on_environment(PermissionEnum.UPDATE_INFOSYSTEM)

    @extend_schema(
        request=serializers.CloneEnvironmentRequestSerializer,
        responses={201: serializers.InfosystemEnvironmentSerializer},
    )
    @action(detail=True, methods=["post"])
    def clone(self, request, uuid=None):
        """A new environment of the same infosystem with this one's
        components and dependencies as planned ones, scaled to the kind of
        environment: what running a copy of it would cost."""
        source = self.get_object()
        serializer = serializers.CloneEnvironmentRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.validated_data.get("project")
        if project is not None and project.customer_id != source.customer_id:
            raise exceptions.ValidationError(
                {"project": _("The project must belong to the organization.")}
            )
        environment = template_quotes.clone(
            source,
            serializer.validated_data["kind"],
            project=project,
            name=serializer.validated_data.get("name", ""),
        )
        log.emit(
            environment,
            EventType.INFOSYSTEM_CREATED,
            "Infosystem {infosystem_name} has been created.",
        )
        return Response(
            serializers.InfosystemEnvironmentSerializer(
                environment, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_201_CREATED,
        )

    clone_permissions = on_environment(PermissionEnum.CREATE_INFOSYSTEM)

    @extend_schema(
        request=serializers.EstimateRequestSerializer,
        responses={200: serializers.EstimateSerializer},
        description=(
            "Price changes to the infosystem as the next invoice will bill "
            "them. Nothing is saved. Not found (404) for everyone, staff and "
            "support included, while prices are concealed. A user with no role in "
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
        environment = self.get_object()
        serializer = serializers.EstimateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        month = serializer.validated_data.get("month")
        details = filters.ComponentDetails(request.user)
        for index, change in enumerate(serializer.validated_data["changes"]):
            component = change.get("component")
            if component is not None and not _component_shown(details, component):
                detail: dict[str, Any] = {
                    "changes": [
                        _("Only a planned component of this infosystem can be added.")
                    ],
                    "change_index": index,
                }
                raise exceptions.ValidationError(detail)
        projects, hidden = _narrowing(request.user, environment, details)
        try:
            result = estimate.estimate(
                environment,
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
        environment = self.get_object()
        query = serializers.SuggestionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        projects, hidden = _narrowing(
            request.user, environment, filters.ComponentDetails(request.user)
        )
        try:
            result = suggestions.suggest(
                environment, query.validated_data.get("month"), projects, hidden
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
        environment = self.get_object()
        query = serializers.CopyTargetsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        projects = estimate.visible_projects(request.user, environment)
        bound = {
            resource.uuid.hex: resource
            for resource in estimate.bound_resources(environment).values()
        }
        resource = bound.get(query.validated_data["resource"].replace("-", ""))
        if resource is None or (
            projects is not None and resource.project_id not in projects
        ):
            raise exceptions.ValidationError(
                {"resource": [_("A resource bound to this infosystem is needed.")]}
            )
        targets = suggestions.copy_targets(environment, resource)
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
        environment = self.get_object()
        serializer = serializers.SelectorPreviewRequestSerializer(
            data=request.data,
            context={"request": request, "environment": environment},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return Response(
            serializers.SelectorPreviewSerializer(
                bindings.preview(
                    environment,
                    data["selector"],
                    component=data.get("component"),
                    user=request.user,
                )
            ).data
        )

    preview_selector_permissions = on_environment(PermissionEnum.UPDATE_INFOSYSTEM)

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
        environment = self.get_object()
        return Response(
            serializers.DiscoverySerializer(
                discovery.discover(
                    environment.customer,
                    environment.project,
                    user=request.user,
                    taken_names=environment.components.values_list("name", flat=True),
                    environment=environment,
                )
            ).data
        )

    discover_components_permissions = on_environment(PermissionEnum.UPDATE_INFOSYSTEM)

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
        created, detection = dependencies.detect_for_environment(self.get_object())
        return Response(
            serializers.DetectResultSerializer(
                {
                    "created": created,
                    **detection.report(lambda component: component.name),
                },
                context={"request": request},
            ).data
        )

    detect_dependencies_permissions = on_environment(PermissionEnum.UPDATE_INFOSYSTEM)

    @extend_schema(
        operation_id="infosystem_environments_detect_proposed_dependencies",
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


class InfosystemViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    """Infosystems as they are registered, each with its environments."""

    queryset = (
        models.Infosystem.objects.all()
        .select_related("customer", "template")
        .prefetch_related("environments__components", "environments__project")
    )
    serializer_class = serializers.InfosystemSerializer
    filter_backends = (DjangoFilterBackend, filters.InfosystemFilterBackend)
    filterset_class = filters.InfosystemFilter
    lookup_field = "uuid"
    access_declarations = {
        "create": [serializers.CREATES_INFOSYSTEM],
        "capacity": [
            access.custom(
                "Whoever may see the infosystem; it sums only the environments "
                "the caller may see."
            )
        ],
    }
    module_features = {"capacity": enums.COST_ESTIMATION}
    update_permissions = partial_update_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]
    destroy_permissions = [
        permission_factory(PermissionEnum.DELETE_INFOSYSTEM, ["customer"])
    ]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="category",
                type=uuid.UUID,
                location=OpenApiParameter.QUERY,
                required=True,
                description=(
                    "The category whose components the capacity is summed in."
                ),
                extensions={"x-waldur-operation-id": "marketplace_categories_list"},
            )
        ],
        responses={200: serializers.InfosystemCapacitySerializer},
    )
    @action(detail=True, methods=["get"])
    def capacity(self, request, uuid=None):
        """What the infosystem runs on today, to start a capacity forecast
        from: each environment the caller may see, with the limits of the
        live resources bound to its components in a category, summed by the
        category's component types."""
        infosystem = self.get_object()
        serializer = serializers.InfosystemCapacityRequestSerializer(
            data=request.query_params
        )
        serializer.is_valid(raise_exception=True)
        rows = capacity.current_capacity(
            infosystem, serializer.validated_data["category"], request.user
        )
        return Response(
            serializers.InfosystemCapacitySerializer({"environments": rows}).data
        )


def _check_may_price(request, customer):
    """Prices for an organization are for those who may create infosystems
    in it, and staff and support; list prices, for no organization, for any
    signed-in user."""
    if customer is None:
        return
    user = request.user
    if not (
        user.is_staff
        or user.is_support
        or has_permission(request, PermissionEnum.CREATE_INFOSYSTEM, customer)
    ):
        raise exceptions.PermissionDenied()


class InfosystemTemplateViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    """Typical infosystems, curated by staff, to price and start from."""

    queryset = models.InfosystemTemplate.objects.all().prefetch_related(
        "components__category__components",
        "dependencies__from_component",
        "dependencies__to_component",
    )
    serializer_class = serializers.InfosystemTemplateSerializer
    filter_backends = (filters.InfosystemTemplateFilterBackend,)
    lookup_field = "uuid"
    module_features = {
        "quote": enums.COST_ESTIMATION,
        "cost_plan_pdf": enums.COST_ESTIMATION,
        "draft_quote": enums.COST_ESTIMATION,
        "draft_cost_plan_pdf": enums.COST_ESTIMATION,
        "platforms": enums.COST_ESTIMATION,
        "service_offerings": enums.COST_ESTIMATION,
        "service_quote": enums.COST_ESTIMATION,
        # Plan prices, as the quotes are: hidden with the cost estimation.
        "capacity_quote": enums.COST_ESTIMATION,
    }
    create_permissions = update_permissions = partial_update_permissions = [
        structure_permissions.is_staff
    ]
    destroy_permissions = [structure_permissions.is_staff]
    access_declarations = {
        "quote": [
            access.custom(
                "Whoever may create infosystems in the organization named, "
                "and staff and support. It prices plans the organization may "
                "order only. Without an organization, any signed-in user: list "
                "prices of what every organization may order."
            )
        ],
        "apply": [serializers.CREATES_INFOSYSTEM],
        "extend": [
            access.custom(
                "Whoever may update the environment named: a role granting "
                "it on the environment or its organization."
            )
        ],
        "cost_plan_pdf": [
            access.custom(
                "Whoever may create infosystems in the organization named, "
                "and staff and support, as for quote; any signed-in user "
                "without an organization."
            )
        ],
        "capacity_quote": [
            access.custom(
                "Whoever may create infosystems in the organization named, "
                "and staff and support, as for quote. It prices plans the "
                "organization may order only."
            )
        ],
        "draft_quote": [
            access.custom(
                "As for quote: whoever may create infosystems in the "
                "organization named, and staff and support; any signed-in "
                "user without an organization."
            )
        ],
        "draft_cost_plan_pdf": [
            access.custom(
                "As for quote: whoever may create infosystems in the "
                "organization named, and staff and support; any signed-in "
                "user without an organization."
            )
        ],
        "draft_apply": [serializers.CREATES_INFOSYSTEM],
        "platforms": [
            access.custom(
                "Any signed-in user: the runtime platforms the calculator "
                "prices on, by category."
            )
        ],
        "service_offerings": [
            access.custom(
                "As for quote: whoever may create infosystems in the "
                "organization named, and staff and support, its service "
                "offerings; any signed-in user without an organization, those "
                "every organization may order."
            )
        ],
        "service_quote": [
            access.custom(
                "As for quote: whoever may create infosystems in the "
                "organization named, and staff and support; any signed-in "
                "user without an organization."
            )
        ],
    }

    @extend_schema(
        request=serializers.TemplateQuoteRequestSerializer,
        responses={200: serializers.QuoteSerializer},
    )
    @action(detail=True, methods=["post"])
    def quote(self, request, uuid=None):
        """Price the template for an organization: every function with the
        offerings that can provide it at the template's sizing, the one
        chosen (or the cheapest), and the total. Nothing is saved."""
        template = self.get_object()
        serializer = serializers.TemplateQuoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            result = template_quotes.quote(
                template,
                data["customer"],
                data["project"],
                data["tier"],
                data["kind"],
                data.get("choices"),
                scale=data.get("scale"),
                one_of_each=data.get("one_of_each"),
                platform=data.get("platform"),
            )
        except template_quotes.TemplateError as e:
            raise exceptions.ValidationError(str(e))
        return Response(serializers.serialize_quote(result))

    quote_permissions = []

    @extend_schema(responses={200: serializers.PlatformSerializer(many=True)})
    @action(detail=False, methods=["get"])
    def platforms(self, request):
        """The runtime platforms a template's compute functions can be
        priced on: Kubernetes, virtual machines, each with the category of
        this portal it is priced in."""
        return Response(
            serializers.PlatformSerializer(template_library.platforms(), many=True).data
        )

    platforms_permissions = []

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="customer",
                type=uuid.UUID,
                location=OpenApiParameter.QUERY,
                description=_(
                    "Its service offerings and plans; those every "
                    "organization may order if empty."
                ),
                extensions={"x-waldur-operation-id": "customers_list"},
            ),
            OpenApiParameter(
                name="project",
                type=uuid.UUID,
                location=OpenApiParameter.QUERY,
                description=_("The project the plans are offered in."),
                extensions={"x-waldur-operation-id": "projects_list"},
            ),
        ],
        responses={200: serializers.ServiceOfferingSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def service_offerings(self, request):
        """The offerings of service categories, support, consulting, key
        management and data exchange, with the plans the organization may
        order and how each of their components is billed."""
        serializer = serializers.ServiceQuoteRequestSerializer(
            data=request.query_params
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        return Response(
            serializers.ServiceOfferingSerializer(
                service_pricing.offerings(data["customer"]),
                many=True,
                context={"customer": data["customer"], "project": data["project"]},
            ).data
        )

    service_offerings_permissions = []

    @extend_schema(
        request=serializers.ServiceQuoteRequestSerializer,
        responses={200: serializers.ServiceQuoteSerializer},
    )
    @action(detail=False, methods=["post"])
    def service_quote(self, request):
        """Price services ordered with an infosystem: each a month and once,
        at the quantities given, and their totals. Nothing is saved."""
        serializer = serializers.ServiceQuoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            result = service_pricing.quote(
                data["customer"], data["project"], data.get("services") or []
            )
        except service_pricing.ServiceError as e:
            raise exceptions.ValidationError(str(e))
        return Response(serializers.ServiceQuoteSerializer(result).data)

    service_quote_permissions = []

    @extend_schema(
        request=serializers.CapacityQuoteRequestSerializer,
        responses={200: serializers.CapacityQuoteSerializer},
    )
    @action(detail=False, methods=["post"])
    def capacity_quote(self, request):
        """Price raw capacity for an organization: each sizing (an
        environment in a year of a forecast) on the offerings of a category,
        with the cheapest plan that covers it. By the plans' own estimates,
        or with ``exact`` by simulating the organization's month. Nothing is
        saved."""
        serializer = serializers.CapacityQuoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            result = template_quotes.capacity_quote(
                data["customer"],
                data["project"],
                data["category"],
                [(item["key"], item["sizing"]) for item in data["sizings"]],
                data.get("offering"),
                exact=data["exact"],
            )
        except template_quotes.TemplateError as e:
            raise exceptions.ValidationError(str(e))
        return Response(serializers.serialize_capacity_quote(result))

    capacity_quote_permissions = []

    @extend_schema(
        request=serializers.DraftQuoteRequestSerializer,
        responses={200: serializers.QuoteSerializer},
    )
    @action(detail=False, methods=["post"])
    def draft_quote(self, request):
        """Price functions put together in the calculator, as quote prices a
        template's: each with the offerings that can provide it, the one
        chosen (or the cheapest), and the total. Nothing is saved."""
        serializer = serializers.DraftQuoteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            result = template_quotes.quote(
                serializer.draft(data),
                data["customer"],
                data["project"],
                data["tier"],
                data["kind"],
                data.get("choices"),
                scale=data.get("scale"),
                one_of_each=data.get("one_of_each"),
                platform=data.get("platform"),
            )
        except template_quotes.TemplateError as e:
            raise exceptions.ValidationError(str(e))
        return Response(serializers.serialize_quote(result))

    draft_quote_permissions = []

    @extend_schema(
        request=serializers.DraftCostPlanRequestSerializer,
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
        description=(
            "The cost plan as PDF of functions put together in the calculator, "
            "as cost_plan_pdf makes it of a template."
        ),
    )
    @action(detail=False, methods=["post"])
    def draft_cost_plan_pdf(self, request):
        serializer = serializers.DraftCostPlanRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            plan = template_quotes.cost_plan(
                serializer.draft(data),
                data["customer"],
                data["project"],
                data["tier"],
                data.get("choices"),
                excluded=data.get("excluded"),
                environments=serializer.plan_environments(data),
                platform=data.get("platform"),
            )
            services = service_pricing.quote(
                data["customer"], data["project"], data.get("services") or []
            )
        except (template_quotes.TemplateError, service_pricing.ServiceError) as e:
            raise exceptions.ValidationError(str(e))
        content = cost_plan_document.create_cost_plan_pdf(
            plan, data["customer"], services
        )
        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="cost-plan.pdf"'
        return response

    draft_cost_plan_pdf_permissions = []

    @extend_schema(
        request=serializers.DraftApplyRequestSerializer,
        responses={201: serializers.InfosystemEnvironmentSerializer},
    )
    @action(detail=False, methods=["post"])
    def draft_apply(self, request):
        """Start an environment from functions put together in the
        calculator, as apply starts one from a template: planned components
        on the offerings chosen (or the cheapest), in a new infosystem or the
        one named."""
        serializer = serializers.DraftApplyRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return self._apply(serializer.draft(data), data, template=None)

    draft_apply_permissions = []

    @extend_schema(
        request=serializers.CostPlanRequestSerializer,
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
        description=(
            "The template's cost plan as PDF: each function on the offering "
            "chosen for it, priced a month in test, staging and production. "
            "Every figure is priced again from the "
            "request, as quote prices it."
        ),
    )
    @action(detail=True, methods=["post"])
    def cost_plan_pdf(self, request, uuid=None):
        template = self.get_object()
        serializer = serializers.CostPlanRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _check_may_price(request, data["customer"])
        try:
            plan = template_quotes.cost_plan(
                template,
                data["customer"],
                data["project"],
                data["tier"],
                data.get("choices"),
                excluded=data.get("excluded"),
                environments=serializer.plan_environments(data),
                platform=data.get("platform"),
            )
            services = service_pricing.quote(
                data["customer"], data["project"], data.get("services") or []
            )
        except (template_quotes.TemplateError, service_pricing.ServiceError) as e:
            raise exceptions.ValidationError(str(e))
        content = cost_plan_document.create_cost_plan_pdf(
            plan, data["customer"], services
        )
        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="cost-plan-{template.uuid.hex}.pdf"'
        )
        return response

    cost_plan_pdf_permissions = []

    @extend_schema(
        request=serializers.TemplateApplyRequestSerializer,
        responses={201: serializers.InfosystemEnvironmentSerializer},
    )
    @action(detail=True, methods=["post"])
    def apply(self, request, uuid=None):
        """Start an environment from the template: planned components on the
        offerings chosen (or the cheapest), with the template's
        dependencies, in a new infosystem or the one named."""
        template = self.get_object()
        serializer = serializers.TemplateApplyRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        return self._apply(template, serializer.validated_data, template=template)

    apply_permissions = []

    def _apply(self, source, data, template):
        """The environment ``source`` starts, in a new infosystem made from
        ``template`` (none for a draft) or the one named."""
        with transaction.atomic():
            infosystem = data.get("infosystem") or models.Infosystem.objects.create(
                customer=data["customer"], name=data["name"], template=template
            )
            try:
                environment = template_quotes.apply(
                    source,
                    infosystem,
                    data["project"],
                    kind=data["kind"],
                    tier=data["tier"],
                    choices=data.get("choices"),
                    name=data.get("environment_name", ""),
                    scale=data.get("scale"),
                    one_of_each=data.get("one_of_each"),
                    platform=data.get("platform"),
                )
            except template_quotes.TemplateError as e:
                raise exceptions.ValidationError(str(e))
        log.emit(
            environment,
            EventType.INFOSYSTEM_CREATED,
            "Infosystem {infosystem_name} has been created.",
        )
        return Response(
            serializers.InfosystemEnvironmentSerializer(
                environment, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=serializers.TemplateExtendRequestSerializer,
        responses={200: serializers.TemplateExtendResultSerializer},
    )
    @action(detail=True, methods=["post"])
    def extend(self, request, uuid=None):
        """Add the template's functions to an environment that exists, as
        planned components sized for its kind, on the offerings chosen (or
        the cheapest), with the template's connections between them."""
        template = self.get_object()
        serializer = serializers.TemplateExtendRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        environment = data["environment"]
        if not environment_permissions.can(
            request, PermissionEnum.UPDATE_INFOSYSTEM, environment
        ):
            raise exceptions.PermissionDenied()
        if environment.state == enums.InfosystemStates.RETIRED:
            raise exceptions.ValidationError(
                {"environment": _("A retired infosystem takes no new components.")}
            )
        try:
            result = template_quotes.extend(
                template,
                environment,
                data["tier"],
                data.get("choices"),
                set(data["components"]) if data.get("components") else None,
            )
        except template_quotes.TemplateError as e:
            raise exceptions.ValidationError(str(e))
        for component in result["added"]:
            log.emit(
                environment,
                EventType.INFOSYSTEM_COMPONENT_CREATED,
                "Component {component_name} has been added to infosystem "
                "{infosystem_name}.",
                **log.component_context(component),
            )
        return Response(
            serializers.TemplateExtendResultSerializer(
                {
                    "added": [c.name for c in result["added"]],
                    "kept": result["kept"],
                    "dependencies": result["dependencies"],
                }
            ).data
        )

    extend_permissions = []


class ComponentViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    environment_path = "environment"

    def perform_create(self, serializer):
        super().perform_create(serializer)
        component = serializer.instance
        log.emit(
            component.environment,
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
                component.environment,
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
                instance.environment,
                EventType.INFOSYSTEM_COMPONENT_DELETED,
                "Component {component_name} has been removed from infosystem "
                "{infosystem_name}.",
                **log.component_context(instance),
            )
            super().perform_destroy(instance)

    queryset = (
        models.Component.objects.all()
        .select_related(
            "environment",
            "environment__customer",
            "intended_plan",
            "referenced",
            "referenced__environment",
        )
        .prefetch_related(
            Prefetch(
                "references",
                queryset=models.Component.objects.select_related("environment"),
            )
        )
        .annotate(
            # Distinct: the owner's bindings of a reference join in too.
            live_bindings_count=Count(
                "bindings",
                filter=models.live_bindings("bindings__"),
                distinct=True,
            ),
            # Whose resources the component (or the owner of a reference)
            # connects to, to tell whether a project-level user may see its
            # details.
            **filters.live_binding_project_annotations(),
        )
        .order_by("environment", "name", "pk")
    )
    serializer_class = serializers.ComponentSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = filters.ComponentFilter
    lookup_field = "uuid"
    access_declarations = {
        "create": [serializers.CREATES_COMPONENT, serializers.CREATES_REFERENCE]
    }
    update_permissions = partial_update_permissions = destroy_permissions = (
        on_parent_environment(PermissionEnum.UPDATE_INFOSYSTEM)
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

    bind_permissions = unbind_permissions = on_parent_environment(
        PermissionEnum.UPDATE_INFOSYSTEM
    )


class BindingViewSet(FeatureGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.Binding.objects.all().select_related(
        "component", "component__environment"
    )
    serializer_class = serializers.BindingSerializer
    # A project-level user sees the bindings of their projects' resources only.
    filter_backends = (DjangoFilterBackend, filters.BindingFilterBackend)
    filterset_class = filters.BindingFilter
    lookup_field = "uuid"


class DependencyViewSet(FeatureGatedMixin, core_views.ActionsViewSet):
    environment_path = "environment"
    queryset = models.Dependency.objects.all().select_related(
        "environment", "environment__customer", "from_component", "to_component"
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
        on_parent_environment(PermissionEnum.UPDATE_INFOSYSTEM)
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
                models.InfosystemEnvironment.objects.select_for_update().get(
                    pk=locked_id
                )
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
            dependency.environment,
            event_type,
            message,
            **log.dependency_context(dependency),
            **context,
        )

    def perform_create(self, serializer):
        environment_id = serializer.validated_data["from_component"].environment_id
        self._save(
            serializer,
            environment_id,
            environment_id=environment_id,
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
        self._save(serializer, serializer.instance.environment_id)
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
