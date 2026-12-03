import datetime
import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import (
    ExpressionWrapper,
    F,
    OuterRef,
    PositiveSmallIntegerField,
)
from django.db.models.aggregates import Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import (
    mixins,
    status,
)
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import utils as core_utils
from waldur_core.core import views as core_views
from waldur_core.core.serializers import (
    EmptySerializer,
)
from waldur_core.core.utils import (
    SubqueryCount,
    order_with_nulls,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.managers import (
    filter_queryset_for_user,
)
from waldur_mastermind.marketplace.catalog import filters as catalog_filters
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    ResourceStates,
)
from waldur_mastermind.marketplace.managers import (
    OfferingQuerySet,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.shared.public_access import (  # noqa: F401
    PUBLIC_CATALOG_ACCESS,
    PublicViewsetMixin,
)
from waldur_mastermind.marketplace.usage import filters as usage_filters
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import serializers as usage_serializers
from waldur_mastermind.marketplace.usage.utils import (
    get_components_usage_data_per_offering,
    get_offering_usage_by_project,
    get_offering_usage_timeseries,
    narrow_terminated_to_usage_window,
)

logger = logging.getLogger(__name__)

OFFERING_PROVIDER_SOURCES = ["customer", "customer.serviceprovider"]
USAGE_REPORTER_SOURCES = ["*", *OFFERING_PROVIDER_SOURCES]
USER_USAGE_REPORTER_SOURCES = [
    "resource.offering",
    *(f"resource.offering.{source}" for source in OFFERING_PROVIDER_SOURCES),
]


class PlanUsageReporter:
    """
    This class provides aggregate counts of how many plans of a
    certain type for each offering is used.
    """

    def __init__(self, view, request):
        self.view = view
        self.request = request

    def get_report(self):
        plans = self.view.filter_queryset(self.view.get_queryset()).exclude(
            offering__billable=False
        )

        query = self.parse_query()
        if query:
            plans = self.apply_filters(query, plans)

        resources = resources_models.Resource.objects.filter(
            plan_id=OuterRef("pk")
        ).exclude(state=ResourceStates.TERMINATED)
        remaining = ExpressionWrapper(
            F("limit") - F("usage"), output_field=PositiveSmallIntegerField()
        )
        plans = plans.annotate(
            usage=SubqueryCount(resources), limit=F("max_amount")
        ).annotate(remaining=remaining)
        plans = self.apply_ordering(plans)

        return self.serialize(plans)

    def parse_query(self):
        if self.request.query_params:
            serializer = usage_serializers.PlanUsageRequestSerializer(
                data=self.request.query_params
            )
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data
        return None

    def apply_filters(self, query, plans):
        if query.get("offering_uuid"):
            plans = plans.filter(offering__uuid=query.get("offering_uuid"))

        if query.get("customer_provider_uuid"):
            plans = plans.filter(
                offering__customer__uuid=query.get("customer_provider_uuid")
            )

        return plans

    def apply_ordering(self, plans):
        param = (
            self.request.query_params and self.request.query_params.get("o") or "-usage"
        )
        return order_with_nulls(plans, param)

    def serialize(self, plans):
        page = self.view.paginate_queryset(plans)
        serializer = usage_serializers.PlanUsageResponseSerializer(page, many=True)
        return self.view.get_paginated_response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        summary="List aggregated category component usages",
        description="""
        Returns a paginated list of aggregated component usages for marketplace categories.
        This data is scoped to either a customer or a project and represents the total usage
        of a component type (e.g., total 'CPU hours' used across all resources of a certain category
        within a project).

        The list **must** be filtered by a `scope` parameter (either a customer or project URL).
        """,
    ),
    retrieve=extend_schema(
        summary="Retrieve an aggregated category component usage record",
        description="Returns the details of a single aggregated usage record for a category component, identified by its database ID.",
    ),
)
class CategoryComponentUsageViewSet(core_views.ReadOnlyActionsViewSet):
    """
    Provides read-only access to aggregated component usage data for marketplace categories.

    This endpoint shows the total usage of a component type (like 'CPU hours') across all resources
    of a particular category within a specific scope (either a customer or a project).
    It is useful for high-level reporting and analytics. Callers see the usage of
    organizations and projects their roles reach; staff and support see all.
    """

    queryset = usage_models.CategoryComponentUsage.objects.all().order_by(
        "-date", "component__type"
    )
    filter_backends = (
        DjangoFilterBackend,
        usage_filters.CategoryComponentUsageVisibilityFilterBackend,
        usage_filters.CategoryComponentUsageScopeFilterBackend,
    )
    filterset_class = usage_filters.CategoryComponentUsageFilter
    serializer_class = usage_serializers.CategoryComponentUsageSerializer


@extend_schema(
    summary="List monthly component usage summaries globally",
    description=(
        "Returns paginated monthly component usage across all offerings and service providers. "
        "Results are automatically filtered by the user's permissions. "
        "Defaults to the current month if no time filters ('billing_period', 'start', 'end') are provided."
    ),
)
class ComponentUsageMonthlyViewSet(mixins.ListModelMixin, rf_viewsets.GenericViewSet):
    queryset = usage_models.ComponentUsageMonthly.objects.all()
    serializer_class = usage_serializers.ComponentUsageMonthlySerializer
    filter_backends = (DjangoFilterBackend, OrderingFilter)
    filterset_class = usage_filters.ComponentUsageMonthlyFilter
    ordering_fields = (
        "usage_percent",
        "billing_period",
        "total_consumed",
        "total_allocated",
    )

    @access.shows(
        f"Monthly usage of components of offerings: {OfferingQuerySet.USER_VISIBILITY}"
    )
    def get_queryset(self):
        qs = super().get_queryset()

        if getattr(self, "swagger_fake_view", False):
            return qs

        # Filter offerings by user permissions
        offerings = catalog_models.Offering.objects.all().filter_for_user(
            self.request.user
        )
        qs = qs.filter(component__offering__in=offerings)

        # Optimize DB queries by pre-fetching related relations used by the Serializer
        qs = qs.select_related(
            "component",
            "component__offering",
            "component__offering__customer",
            "component__offering__category",
        )

        # Safeguard: If no date filters are provided, default to the current month
        # This prevents querying years of data for all offerings if a user hits the endpoint blindly
        params = self.request.query_params
        if not any(k in params for k in ("billing_period", "start", "end")):
            now = timezone.now()
            qs = qs.filter(billing_period=datetime.date(now.year, now.month, 1))

        return qs.order_by(
            "-billing_period", "component__offering__name", "component__name"
        )


@extend_schema_view(
    list=extend_schema(
        summary="List component usage records",
        description="Returns a paginated list of component usage records for resources. This data is used for billing and usage tracking.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a component usage record",
        description="Returns the details of a specific component usage record.",
    ),
)
class ComponentUsageViewSet(core_views.ReadOnlyActionsViewSet):
    queryset = (
        usage_models.ComponentUsage.objects.all()
        .select_related(
            "component",
            "resource__offering__customer",
            "resource__project__customer",
            "plan_period__plan__offering",
        )
        .order_by("-date", "component__type")
    )
    lookup_field = "uuid"
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    # Usage reported for resources of projects an app grants read-only access
    # to (a call manager following what the call allocated) is readable too.
    read_only_project_actions = ("list", "retrieve")
    filterset_class = usage_filters.ComponentUsageFilter
    serializer_class = usage_serializers.ComponentUsageSerializer

    @staticmethod
    def _sync_component_usage_total(
        component_usage: usage_models.ComponentUsage,
    ) -> None:
        """If total usage is zero but linked user usages are non-zero, set total to their sum.

        Guards against the case where set_user_usages creates a ComponentUsage container
        with usage=0 before set_usage has run (or when set_usage is skipped), leaving the
        "Total usages" display at 0 while individual user records show correct values.
        """
        if component_usage.usage != 0:
            return
        total = usage_models.ComponentUserUsage.objects.filter(
            component_usage=component_usage
        ).aggregate(total=Sum("usage"))["total"]
        if total and total > 0:
            component_usage.usage = total
            component_usage.save(update_fields=["usage"])

    # What set_usage checks on the resource the request names, directly or
    # through its plan period. Change the two together.
    access_declarations = {
        "set_usage": [
            access.permission(
                PermissionEnum.SET_RESOURCE_USAGE, USER_USAGE_REPORTER_SOURCES
            )
        ],
    }

    @extend_schema(
        summary="Set component usage for a resource",
        description="""
        Allows a service provider to report usage for one or more components of a specific resource.
        This endpoint is typically used by backend systems or agents to submit periodic usage data.

        - If a `plan_period` is provided, the usage is associated with that period.
        - If only a `resource` is provided, the system will determine the correct plan period based on the current date.
        - If a usage record for the same resource, component, and billing period already exists, it will be updated. Otherwise, a new record is created.
        - Usage-based components may be reported per UTC date in `daily_usages`. Each date replaces its previous amount, and the month's usage becomes the sum of its days. A month total for a month that has daily amounts is rejected. Day and week spending limits need daily amounts.
        """,
        request=usage_serializers.ComponentUsageCreateSerializer,
        responses={status.HTTP_201_CREATED: None},
        examples=[
            OpenApiExample(
                "Report usage per day",
                summary="Example of reporting two days of a usage-based component.",
                value={
                    "resource": "a1b2c3d4e5f678901234567890abcdef",
                    "usages": [],
                    "daily_usages": [
                        {"type": "token_cost", "date": "2026-10-19", "amount": 18},
                        {"type": "token_cost", "date": "2026-10-20", "amount": 20},
                    ],
                },
            ),
            OpenApiExample(
                "Report usage for multiple components",
                summary="Example of reporting usage for 'cpu' and 'ram' components.",
                value={
                    "plan_period": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "usages": [
                        {
                            "type": "cpu",
                            "amount": 120.50,
                            "description": "CPU usage for the last period",
                        },
                        {
                            "type": "ram",
                            "amount": 240.00,
                            "description": "RAM usage for the last period",
                            "missing_usage_policy": "reuse",
                        },
                    ],
                },
            ),
        ],
    )
    @extend_schema(responses={status.HTTP_201_CREATED: None})
    @transaction.atomic
    @action(detail=False, methods=["post"])
    def set_usage(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resource = (
            "plan_period" in serializer.validated_data
            and serializer.validated_data["plan_period"].resource
            or serializer.validated_data["resource"]
        )
        if not has_permission_on_any_source(
            request,
            PermissionEnum.SET_RESOURCE_USAGE,
            resource.offering,
            USAGE_REPORTER_SOURCES,
            binding_on_path=True,
        ):
            raise PermissionDenied()
        serializer.save()
        return Response(status=status.HTTP_201_CREATED)

    set_usage_serializer_class = usage_serializers.ComponentUsageCreateSerializer

    @extend_schema(
        summary="Set user-specific component usage",
        description="""
        Allows a service provider to report usage for a specific user associated with a resource's component.
        This is used for detailed, per-user usage tracking within a single resource.

        - If a user-specific usage record already exists for the given component usage, it will be updated.
        - Otherwise, a new record is created.
        """,
        request=usage_serializers.ComponentUserUsageCreateSerializer,
        responses={status.HTTP_201_CREATED: None},
        examples=[
            OpenApiExample(
                "Report usage for a specific user",
                summary="Example of reporting usage for a user identified by their OfferingUser link.",
                value={
                    "user": "http://testserver/api/marketplace-offering-users/a1b2c3d4e5f678901234567890abcdef/",
                    "username": "johndoe",
                    "usage": 50.75,
                },
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def set_user_usage(self, request, *args, **kwargs):
        component_usage: usage_models.ComponentUsage = self.get_object()
        serializer = self.get_serializer(
            data=request.data,
        )
        serializer.is_valid(raise_exception=True)

        validated_data = serializer.validated_data

        # If date is provided, check if we need to use a different ComponentUsage record
        if validated_data.get("date"):
            date_to_use = validated_data["date"]
            local_date = timezone.localtime(date_to_use)
            billing_period = core_utils.month_start(local_date)
            resource = component_usage.resource
            component = component_usage.component

            # Find existing ComponentUsage for the billing period, or create one.
            # Use filter().first() because multiple records may exist when
            # set_usage was called with different plan_periods.
            component_usage = usage_models.ComponentUsage.objects.filter(
                resource=resource,
                component=component,
                billing_period=billing_period,
            ).first()
            if component_usage is None:
                component_usage = usage_models.ComponentUsage.objects.create(
                    resource=resource,
                    component=component,
                    billing_period=billing_period,
                    usage=0,
                    date=date_to_use,
                    description="Created for user usage backfill",
                    modified_by=request.user,
                )

        existing_user_usage = usage_models.ComponentUserUsage.objects.filter(
            component_usage=component_usage, username=validated_data["username"]
        ).first()

        if existing_user_usage is None:
            validated_data_copy = validated_data.copy()
            validated_data_copy.pop(
                "date", None
            )  # Remove date as it's not a field in ComponentUserUsage
            validated_data_copy["component_usage"] = component_usage
            usage_models.ComponentUserUsage.objects.create(**validated_data_copy)
        else:
            existing_user_usage.usage = validated_data["usage"]
            existing_user_usage.save()

        self._sync_component_usage_total(component_usage)
        return Response(status=status.HTTP_201_CREATED)

    set_user_usage_serializer_class = (
        usage_serializers.ComponentUserUsageCreateSerializer
    )

    set_user_usage_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_USAGE,
            USER_USAGE_REPORTER_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Bulk set user-specific component usages",
        description="""
        Allows a service provider to report usage for multiple users associated with a resource's component
        in a single request. This avoids the need for one API call per user.

        - All usages are processed atomically: if any item fails validation, none are persisted.
        - If a user-specific usage record already exists for the given component usage, it will be updated.
        - Otherwise, a new record is created.
        """,
        request=usage_serializers.ComponentUserUsageBulkCreateSerializer,
        responses={status.HTTP_201_CREATED: None},
        examples=[
            OpenApiExample(
                "Report usage for multiple users",
                summary="Example of reporting usage for multiple users in a single request.",
                value={
                    "usages": [
                        {
                            "username": "user1",
                            "usage": 50.0,
                        },
                        {
                            "username": "user2",
                            "usage": 75.5,
                        },
                    ]
                },
            )
        ],
    )
    @transaction.atomic
    @action(detail=True, methods=["post"])
    def set_user_usages(self, request, *args, **kwargs):
        component_usage: usage_models.ComponentUsage = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        affected_component_usages: set[usage_models.ComponentUsage] = set()

        for item in serializer.validated_data["usages"]:
            target_component_usage = component_usage

            # If date is provided, find or create ComponentUsage for that billing period
            if item.get("date"):
                date_to_use = item["date"]
                local_date = timezone.localtime(date_to_use)
                billing_period = core_utils.month_start(local_date)
                resource = component_usage.resource
                component = component_usage.component

                target_component_usage = usage_models.ComponentUsage.objects.filter(
                    resource=resource,
                    component=component,
                    billing_period=billing_period,
                ).first()
                if target_component_usage is None:
                    target_component_usage = usage_models.ComponentUsage.objects.create(
                        resource=resource,
                        component=component,
                        billing_period=billing_period,
                        usage=0,
                        date=date_to_use,
                        description="Created for user usage backfill",
                        modified_by=request.user,
                    )

            existing_user_usage = usage_models.ComponentUserUsage.objects.filter(
                component_usage=target_component_usage, username=item["username"]
            ).first()

            if existing_user_usage is None:
                item_copy = item.copy()
                item_copy.pop("date", None)
                item_copy["component_usage"] = target_component_usage
                usage_models.ComponentUserUsage.objects.create(**item_copy)
            else:
                existing_user_usage.usage = item["usage"]
                existing_user_usage.save()

            affected_component_usages.add(target_component_usage)

        for cu in affected_component_usages:
            self._sync_component_usage_total(cu)

        return Response(status=status.HTTP_201_CREATED)

    set_user_usages_serializer_class = (
        usage_serializers.ComponentUserUsageBulkCreateSerializer
    )

    set_user_usages_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_USAGE,
            USER_USAGE_REPORTER_SOURCES,
            binding_on_path=True,
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List user-specific component usages",
        description="""
        Returns a paginated list of component usage records attributed to specific users.
        This provides a granular view of resource consumption, breaking down the total usage of a component
        by individual users.
        """,
    ),
    retrieve=extend_schema(
        summary="Retrieve a user-specific component usage record",
        description="Returns the details of a single user-specific component usage record.",
    ),
)
class ComponentUserUsageViewSet(core_views.ReadOnlyActionsViewSet):
    """
    Provides read-only access to user-specific component usage data.

    This endpoint allows service providers and resource consumers to view detailed
    usage information for each user associated with a resource's components.
    It is useful for detailed billing reports, usage analysis, and per-user
    consumption monitoring.
    """

    lookup_field = "uuid"
    queryset = usage_models.ComponentUserUsage.objects.all().order_by(
        "-component_usage__date", "component_usage__component__type"
    )
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = usage_filters.ComponentUserUsageFilter
    serializer_class = usage_serializers.ComponentUserUsageSerializer


@extend_schema_view(
    list=extend_schema(
        summary="List component usage limits for users",
        description="Returns a paginated list of usage limits set for specific users on resource components.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a component usage limit",
        description="Returns the details of a specific user's usage limit for a component.",
    ),
    create=extend_schema(
        summary="Create a component usage limit for a user",
        description="Sets a usage limit for a specific user on a resource's component. This is only applicable for offerings that support per-user consumption limitation.",
        examples=[
            OpenApiExample(
                "Set a CPU usage limit for a user",
                value={
                    "resource": "http://testserver/api/marketplace-resources/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
                    "component": "b2c3d4e5-f678-9012-3456-7890abcdef12",
                    "user": "http://testserver/api/marketplace-offering-users/c3d4e5f6-7890-1234-5678-90abcdef1234/",
                    "limit": 100,
                },
            )
        ],
    ),
    update=extend_schema(
        summary="Update a component usage limit",
        description="Updates an existing usage limit for a user on a component.",
    ),
    partial_update=extend_schema(
        summary="Partially update a component usage limit",
        description="Partially updates an existing usage limit for a user on a component.",
    ),
    destroy=extend_schema(
        summary="Delete a component usage limit",
        description="Removes a usage limit for a user on a component.",
    ),
)
class ComponentUserUsageLimitViewSet(core_views.ActionsViewSet):
    """
    Manage per-user usage limits for resource components.

    This viewset allows project and customer administrators to set, update, and delete
    consumption limits for individual users on specific components of a resource. This is
    useful for controlling and budgeting resource usage within a team.
    """

    lookup_field = "uuid"
    queryset = usage_models.ComponentUserUsageLimit.objects.all().order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = usage_filters.ComponentUserUsageLimitFilter
    serializer_class = usage_serializers.ComponentUserUsageLimitSerializer

    access_declarations = {
        "create": [usage_serializers.CREATES_COMPONENT_USER_USAGE_LIMIT]
    }
    destroy_permissions = update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
            ["resource.project.customer", "resource.project"],
        )
    ]


_OFFERING_UUID_PARAM = OpenApiParameter(
    "offering_uuid",
    OpenApiTypes.UUID,
    location=OpenApiParameter.QUERY,
    required=True,
    extensions={"x-waldur-operation-id": "marketplace_provider_offerings_retrieve"},
)
_COMPONENT_TYPE_PARAM = OpenApiParameter(
    "component_type",
    OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    required=False,
)
_PERIOD_OFFSET_PARAM = OpenApiParameter(
    "period_offset",
    OpenApiTypes.INT,
    location=OpenApiParameter.QUERY,
    required=False,
)
_INCLUDE_TERMINATED_PARAM = OpenApiParameter(
    "include_terminated",
    OpenApiTypes.BOOL,
    location=OpenApiParameter.QUERY,
    required=False,
    description=(
        "If true, also counts terminated resources. Their share of usage is "
        "returned as usage_terminated (and limit_usage_terminated); limit "
        "never includes them. Ignored unless the "
        "dashboard.usage_include_terminated feature is enabled."
    ),
)


def _resolve_offering(request):
    offering_uuid = request.query_params.get("offering_uuid")
    if not offering_uuid:
        raise rf_exceptions.ValidationError(
            {"offering_uuid": _("This query parameter is required.")}
        )
    try:
        return catalog_models.Offering.objects.get(uuid=offering_uuid)
    except (catalog_models.Offering.DoesNotExist, ValueError, DjangoValidationError):
        raise rf_exceptions.NotFound(_("Offering not found."))


def _resolve_period_offset(request) -> int:
    try:
        return int(request.query_params.get("period_offset") or 0)
    except (TypeError, ValueError):
        raise rf_exceptions.ValidationError({"period_offset": _("Must be an integer.")})


class OfferingUsageMixin:
    """Shared logic for customer/project per-offering usage ViewSets.

    Subclasses provide:
    - `queryset` — Customer or Project queryset (the route lookup target)
    - `_scope_resources(scope, offering=None)` — returns the resources at this
      scope (non-terminated unless `include_terminated` is set), optionally
      filtered to one offering
    """

    lookup_field = "uuid"
    filter_backends = (structure_filters.GenericRoleFilter,)
    serializer_class = EmptySerializer
    # They look the organization or project up as a retrieve would, and count
    # only the resources in it that filter_queryset_for_user leaves the caller.
    access_filtered_actions = ("components_usage", "components_usage_timeseries")

    def _scope_resources(self, scope, offering=None):
        raise NotImplementedError

    def _exclude_terminated(self, qs):
        if structure_utils.include_terminated_requested(self.request):
            return narrow_terminated_to_usage_window(
                qs, _resolve_period_offset(self.request)
            )
        return qs.exclude(state=ResourceStates.TERMINATED)

    @extend_schema(
        summary="Get resource usage statistics broken down per offering",
        description=(
            "Returns one row per (offering, component type, billing type) for "
            "all non-terminated resources within the scope (or all resources "
            "when `include_terminated` is true). Each row's "
            "`usage` and `limit_usage` are aggregated using the offering's "
            "own `limit_period`."
        ),
        parameters=[_INCLUDE_TERMINATED_PARAM],
        responses=usage_serializers.ComponentsUsageStatsPerOfferingSerializer,
    )
    @action(detail=True, url_path="components-usage")
    def components_usage(self, request, uuid=None):
        scope = self.get_object()
        resources = filter_queryset_for_user(self._scope_resources(scope), request.user)
        components = get_components_usage_data_per_offering(resources)
        return Response({"components": components}, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Get monthly usage buckets for a single offering",
        description=(
            "Returns a per-month timeseries of `ComponentUsage` for one "
            "offering, restricted to that offering's current `limit_period`. "
            "Buckets are keyed by `billing_period` (always month-start). "
            "`period_offset` shifts the window backward by N periods."
        ),
        parameters=[
            _OFFERING_UUID_PARAM,
            _COMPONENT_TYPE_PARAM,
            _PERIOD_OFFSET_PARAM,
            _INCLUDE_TERMINATED_PARAM,
        ],
        responses=usage_serializers.OfferingUsageTimeseriesSerializer,
    )
    @action(detail=True, url_path="components-usage-timeseries")
    def components_usage_timeseries(self, request, uuid=None):
        scope = self.get_object()
        offering = _resolve_offering(request)
        period_offset = _resolve_period_offset(request)
        resources = filter_queryset_for_user(
            self._scope_resources(scope, offering=offering), request.user
        )
        data = get_offering_usage_timeseries(
            resources,
            offering,
            request.query_params.get("component_type"),
            period_offset,
        )
        if data is None:
            raise rf_exceptions.NotFound(_("No matching component on this offering."))
        return Response(data, status=status.HTTP_200_OK)


class MarketplaceCustomerUsageViewSet(OfferingUsageMixin, rf_viewsets.GenericViewSet):
    """Customer-scoped usage stats. URL: /api/marketplace-customer-usage/<uuid>/..."""

    queryset = structure_models.Customer.objects.all()
    access_filtered_actions = (
        *OfferingUsageMixin.access_filtered_actions,
        "components_usage_by_project",
    )

    def _scope_resources(self, customer, offering=None):
        qs = self._exclude_terminated(
            resources_models.Resource.objects.filter(project__customer=customer)
        )
        if offering is not None:
            qs = qs.filter(offering=offering)
        return qs

    @extend_schema(
        summary="Get per-project usage breakdown for a single offering",
        description=(
            "Returns the customer's usage of one offering broken down by "
            "project. Each project entry includes an in-period total `usage` "
            "and a monthly `buckets` array. Projects are sorted by usage "
            "descending."
        ),
        parameters=[
            _OFFERING_UUID_PARAM,
            _COMPONENT_TYPE_PARAM,
            _PERIOD_OFFSET_PARAM,
            _INCLUDE_TERMINATED_PARAM,
        ],
        responses=usage_serializers.OfferingUsageByProjectSerializer,
    )
    @action(detail=True, url_path="components-usage-by-project")
    def components_usage_by_project(self, request, uuid=None):
        customer = self.get_object()
        offering = _resolve_offering(request)
        period_offset = _resolve_period_offset(request)
        resources = filter_queryset_for_user(
            self._scope_resources(customer, offering=offering).select_related(
                "project"
            ),
            request.user,
        )
        data = get_offering_usage_by_project(
            resources,
            offering,
            request.query_params.get("component_type"),
            period_offset,
        )
        if data is None:
            raise rf_exceptions.NotFound(_("No matching component on this offering."))
        return Response(data, status=status.HTTP_200_OK)


class MarketplaceProjectUsageViewSet(OfferingUsageMixin, rf_viewsets.GenericViewSet):
    """Project-scoped usage stats. URL: /api/marketplace-project-usage/<uuid>/..."""

    queryset = structure_models.Project.objects.all()

    def _scope_resources(self, project, offering=None):
        qs = self._exclude_terminated(
            resources_models.Resource.objects.filter(project=project)
        )
        if offering is not None:
            qs = qs.filter(offering=offering)
        return qs


@extend_schema_view(
    check_signature=extend_schema(
        summary="Check service provider signature",
        description="""
        Validates a signed payload from a service provider. The payload is a JWT token
        signed with the provider's API secret code. This endpoint is used to verify the
        authenticity of a request before processing it.

        The `data` field should contain the JWT token.
        """,
        request=catalog_serializers.ServiceProviderSignatureSerializer,
        responses={200: None},
        examples=[
            OpenApiExample(
                "Example signature check request",
                value={
                    "customer": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "data": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
                },
            )
        ],
    ),
    set_usage=extend_schema(
        summary="Set component usage with signature",
        description="""
        Allows a service provider to report usage for resource components using a signed JWT payload.
        This provides a secure way for external systems to submit billing data.

        The `data` field must contain a JWT token that, when decoded, matches the structure of the
        `ComponentUsageCreateSerializer`.
        """,
        request=catalog_serializers.ServiceProviderSignatureSerializer,
        responses={201: None},
    ),
)
class MarketplaceAPIViewSet(rf_viewsets.ViewSet):
    """
    Public API endpoints for marketplace interactions, typically used by service providers
    with signature-based authentication.

    Note: These endpoints are intended for backend integrations and are exempt from standard CSRF protection.
    """

    permission_classes = ()
    serializer_class = catalog_serializers.ServiceProviderSignatureSerializer

    access_declarations = {
        "check_signature": [
            access.custom(
                "Anyone; the request data must be signed with the API secret "
                "code of the service provider it names."
            )
        ],
        # Checked in get_validated_data. Change the two together.
        "set_usage": [
            access.custom(
                "Anyone; the request data must be signed with the API secret "
                "code of the service provider whose offering the reported "
                "resource belongs to."
            )
        ],
    }

    def get_validated_data(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data["data"]
        dry_run = serializer.validated_data["dry_run"]

        if self.action == "set_usage":
            customer = serializer.validated_data["customer"]
            data_serializer = usage_serializers.ComponentUsageCreateSerializer(
                data=data, context={"request": request}
            )
            # The signature proves who the provider is; it may report usage
            # only on resources of its own offerings, dry runs included. The
            # lookups are narrowed first, so that another provider's resource
            # reads as missing rather than being validated and described.
            data_serializer.fields[
                "resource"
            ].queryset = resources_models.Resource.objects.filter(
                offering__customer=customer
            )
            data_serializer.fields[
                "plan_period"
            ].queryset = resources_models.ResourcePlanPeriod.objects.filter(
                resource__offering__customer=customer
            )
            data_serializer.is_valid(raise_exception=True)
            validated = data_serializer.validated_data
            plan_period = validated.get("plan_period")
            resource = (
                plan_period.resource if plan_period else validated.get("resource")
            )
            if resource.offering.customer_id != customer.id:
                raise rf_exceptions.PermissionDenied(
                    _(
                        "The resource does not belong to an offering of this service provider."
                    )
                )
            if not dry_run:
                data_serializer.save()

        return serializer.validated_data, dry_run

    @extend_schema(responses={status.HTTP_200_OK: None})
    @action(detail=False, methods=["post"])
    @csrf_exempt
    def check_signature(self, request, *args, **kwargs):
        self.get_validated_data(request)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(responses={status.HTTP_201_CREATED: None})
    @action(detail=False, methods=["post"])
    @csrf_exempt
    def set_usage(self, request, *args, **kwargs):
        self.get_validated_data(request)
        return Response(status=status.HTTP_201_CREATED)


class ProviderPlanUsageMixin:
    """Usage reported against the provider's plans.

    Its action is served under /api/marketplace-plans/: the composition root,
    waldur_mastermind.marketplace.provider_plans, mixes it into
    ProviderPlanViewSet.
    """

    # usage_stats reports on filter_queryset(get_queryset()), with backends of
    # its own: those of the provider offerings its callers come from.
    access_filtered_actions = ("usage_stats",)

    @extend_schema(
        summary="Get plan usage statistics",
        description="Returns aggregated statistics on how many resources are currently using each plan. Can be filtered by offering or service provider.",
        parameters=[
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by offering UUID.",
            ),
            OpenApiParameter(
                name="customer_provider_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by offering customer provider UUID.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
            OpenApiParameter(
                name="o",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Ordering field. Available options: `usage`, `limit`, `remaining`, and their descending counterparts (e.g., `-usage`).",
            ),
        ],
        responses=usage_serializers.PlanUsageResponseSerializer(many=True),
    )
    @action(
        detail=False,
        filter_backends=(
            DjangoFilterBackend,
            catalog_filters.ProviderOfferingPlanFilterBackend,
        ),
    )
    def usage_stats(self, request):
        return PlanUsageReporter(self, request).get_report()
