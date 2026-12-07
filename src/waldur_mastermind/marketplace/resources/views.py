import logging
from decimal import Decimal
from typing import cast

import reversion
from cryptography.fernet import InvalidToken
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.http.response import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from django_fsm import TransitionNotAllowed
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import (
    generics,
    status,
    views,
)
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response

from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.core import models as core_models
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.enums import ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.mixins import EagerLoadMixin
from waldur_core.core.models import User
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.serializers import (
    ReviewCommentSerializer,
    StatusSerializer,
)
from waldur_core.core.utils import is_uuid_like, month_start
from waldur_core.logging.sentry import register_secret_value
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    check_pat_permission_on_objects,
    get_user_ids,
    has_permission_on_any_source,
    holds_global_permission,
    permission_factory,
)
from waldur_core.permissions.views import TEAM_VIEW_ACCESS, UserRoleMixin
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import utils as structure_utils
from waldur_core.structure import views as structure_views
from waldur_core.structure.managers import (
    filter_queryset_by_user_ip,
    filter_queryset_for_user,
    get_read_only_resource_q,
)
from waldur_core.structure.utils_data_access import bulk_log_user_data_access
from waldur_mastermind.marketplace import billing_mode, hooks, plugins
from waldur_mastermind.marketplace import signals as marketplace_signals
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.permissions import OFFERING_SEEN_ACCESS
from waldur_mastermind.marketplace.catalog.utils import validate_endpoint_domain
from waldur_mastermind.marketplace.catalog.views import (
    OFFERING_PROVIDER_SOURCES,
    readable_by_support,
)
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.managers import (
    ResourceQuerySet,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import resource_changes
from waldur_mastermind.marketplace.orders import serializers as orders_serializers
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.permissions import ORDER_PROVIDER_SOURCES
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import filters as resources_filters
from waldur_mastermind.marketplace.resources import limits as resources_limits
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    option_secret_serializers,
    option_secrets,
)
from waldur_mastermind.marketplace.resources import permissions as resources_permissions
from waldur_mastermind.marketplace.resources import (
    provider_consumer_serializers as resources_provider_consumer_serializers,
)
from waldur_mastermind.marketplace.resources import releases as resources_releases
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.shared.permissions import any_permission
from waldur_mastermind.marketplace.usage import log as usage_log
from waldur_mastermind.marketplace.usage import (
    spending_limits,
)
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.marketplace.utils import get_model_serializer


class ConnectedOfferingDetailsMixin:
    """Mixin to provide offering details action for connected resources."""

    @extend_schema(
        summary="Get offering details",
        description="Returns details of the offering connected to the requested object.",
        responses=catalog_serializers.PublicOfferingDetailsSerializer,
        filters=False,
    )
    @action(detail=True, methods=["get"])
    def offering(self, request, *args, **kwargs):
        requested_object = self.get_object()
        if hasattr(requested_object, "offering"):
            offering = requested_object.offering
            serializer = catalog_serializers.PublicOfferingDetailsSerializer(
                instance=offering, context=self.get_serializer_context()
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            return Response(status.HTTP_204_NO_CONTENT)


# Permission scopes accepting an offering-level role.
#
# has_permission_on_any_source walks only the paths listed here, so omitting
# "offering" means a role granted on the offering itself (OFFERING.MANAGER) is
# never consulted and the caller has to hold a customer-wide role instead. Both
# scopes are listed wherever an offering-level grant should be sufficient.
#
# The provider's actions on one resource that use it opt in to binding_on_path:
# each changes the resource and what belongs to it alone, so a token bound to the
# offering or its provider may use a role on the offering's organization.
OFFERING_SCOPED_SOURCES = ["offering", "offering.customer"]


logger = logging.getLogger(__name__)


# What ConnectedResourceDetailsMixin.get_connected_resource shows. Change the
# two together.
CONNECTED_RESOURCE_ACCESS = access.custom(
    "Anyone who may see the requested object, for a resource that the consumer "
    "or the provider resource view shows them. Outside staff and support, an "
    "organization that limits portal access to some networks, and an offering "
    "that conceals subnet-restricted resources, hide the resource from "
    "consumers outside the allowed networks; the response is then 404."
)


class ConnectedResourceDetailsMixin:
    """Mixin to provide resource details action for connected resources."""

    def get_connected_resource(self, connected_object) -> resources_models.Resource:
        """The object's resource, if a resource view shows it to the caller.

        The object may be visible to callers whom the resource views refuse:
        the order list hides an order whose resource the network rules hide,
        but an order and a resource need different permissions. So the
        resource is looked up as ConsumerResourceViewSet looks it up -- consumer
        visibility, the organization's network restriction and the offering's
        subnet concealment -- or as ProviderResourceViewSet does, and is 404
        when neither shows it. Those views narrow their querysets in
        get_queryset and filter_backends; change this together with them.
        """
        request = self.request
        user = request.user
        resources = resources_models.Resource.objects.filter(
            pk=connected_object.resource_id
        )
        as_consumer = resources_filters.filter_resources_by_network(
            resources.filter_for_service_consumer(user), request
        )
        as_provider = resources.filter_for_service_provider(user)
        visible = resources.filter(
            Q(pk__in=as_consumer.values("pk")) | Q(pk__in=as_provider.values("pk"))
        )
        try:
            return resources_serializers.ResourceSerializer.eager_load(visible).get()
        except resources_models.Resource.DoesNotExist:
            raise Http404

    @extend_schema(
        summary="Get resource details",
        description=(
            "Returns details of the resource connected to the requested object, "
            "if the consumer or provider resource view shows it to the caller; "
            "otherwise 404."
        ),
        responses=resources_serializers.ResourceSerializer,
        filters=False,
    )
    @action(detail=True, methods=["get"])
    def resource(self, request, *args, **kwargs):
        resource = self.get_connected_resource(self.get_object())
        serializer = resources_serializers.ResourceSerializer(
            instance=resource, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class BaseResourceViewSet(
    FacetsMixin,
    ConnectedOfferingDetailsMixin,
    core_views.HistoryViewSetMixin,
    core_views.ActionsViewSet,
):
    queryset = resources_models.Resource.objects.all()
    filter_backends = (
        DjangoFilterBackend,
        resources_filters.ResourceScopeFilterBackend,
    )
    filterset_class = resources_filters.ResourceFilter
    facet_fields = resources_filters.RESOURCE_FACETS
    lookup_field = "uuid"
    serializer_class = resources_serializers.ResourceSerializer
    disabled_actions = ["create", "destroy"]
    update_serializer_class = partial_update_serializer_class = (
        resources_serializers.ResourceUpdateSerializer
    )
    # Use resource-specific serializer for history endpoints
    history_serializer_class = resources_serializers.ResourceVersionSerializer
    update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE,
            ["project", "project.customer", "offering", "offering.customer"],
        )
    ]

    # Read actions that look the resource up as retrieve does, so show it to
    # whom retrieve does.
    access_filtered_actions = (
        "details",
        "offering",
        "offering_for_subresources",
        "order_period_usage",
        "plan_periods",
        "release_targets",
        "team",
    )

    access_declarations = {
        "pull": [
            access.custom(
                "Anyone who may see the resource. It only schedules a refresh "
                "from the backend."
            )
        ],
    }

    def ensure_resource_operations_allowed(
        self, resource: resources_models.Resource
    ) -> None:
        if resource.offering.state == OfferingStates.UNAVAILABLE:
            raise rf_exceptions.ValidationError(_("Offering is unavailable."))

    def get_object(self):
        resource = super().get_object()
        if self.request.method not in SAFE_METHODS:
            self.ensure_resource_operations_allowed(resource)
        return resource

    def perform_update(self, serializer):
        """Wrap resource updates with reversion tracking."""
        with reversion.create_revision():
            serializer.save()
            reversion.set_user(self.request.user)
            reversion.set_comment("Updated via REST API")

    def list(self, request, *args, **kwargs):
        marketplace_signals.integration_polled.send(
            sender=self.__class__, request=request, endpoint="resources", action="list"
        )
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        # RetrieveModelMixin.retrieve, keeping the object for its offering
        # rather than looking it up a second time.
        resource = self.get_object()
        marketplace_signals.integration_polled.send(
            sender=self.__class__,
            request=request,
            endpoint="resources",
            action="retrieve",
            offering=resource.offering,
        )
        return Response(self.get_serializer(resource).data)

    @extend_schema(
        summary="Get resource details",
        description="Returns the detailed representation of the backend resource associated with the marketplace resource. The format of the response depends on the resource type.",
        filters=False,
        responses={
            200: OpenApiTypes.OBJECT,
            404: OpenApiTypes.NONE,
            204: OpenApiTypes.NONE,
        },
    )
    @action(detail=True, methods=["get"])
    def details(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        if not resource.scope:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if isinstance(resource.scope, resources_models.Resource):
            serializer = resources_serializers.ResourceSerializer(
                instance=resource.scope, context=self.get_serializer_context()
            )
            return Response(serializer.data, status=status.HTTP_200_OK)

        serializer_class = get_model_serializer(resource.scope)
        if not serializer_class:
            return Response(status=status.HTTP_204_NO_CONTENT)
        serializer = serializer_class(
            instance=resource.scope, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Get usage for the whole order period",
        description="Returns the usage of each limit-based, non-prepaid component "
        "with a monthly limit period, summed since the resource was created, "
        "counting each billing period with its highest reported usage. Available "
        "when the offering has show_order_period_totals enabled. Not shown to "
        "users who see the resource only through a ResourceProject role.",
        filters=False,
        responses={
            200: orders_serializers.OrderPeriodUsageSerializer(many=True),
            400: OpenApiTypes.STR,
            403: OpenApiTypes.STR,
        },
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def order_period_usage(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        # retrieve hides limits and usage from a user who sees the resource
        # only through a ResourceProject role; the lifetime total is no less.
        if resources_utils.is_resource_project_only_viewer(request.user, resource):
            raise PermissionDenied(
                "Usage of this resource is not shown to ResourceProject-only viewers."
            )
        if not usage_utils.shows_order_period_totals(resource.offering):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Offering %s doesn't have show_order_period_totals enabled"
                % resource.offering,
            )
        usage = usage_utils.get_order_period_usage(resource)
        serializer = orders_serializers.OrderPeriodUsageSerializer(
            [
                {"type": component_type, "usage": value}
                for component_type, value in sorted(usage.items())
            ],
            many=True,
        )
        return Response(serializer.data)

    @extend_schema(
        summary="Unlink a resource (staff only)",
        description="Schedules forced deletion of a marketplace resource and its related plugin resource from the database. This action does not schedule operations on the backend and is intended for cleaning up resources stuck in transitioning states. The resource keeps its state until the deletion finishes. If the deletion fails, it is rolled back and the resource is left in the Erred state with the error recorded. Requires staff permissions.",
        request=None,
        responses={202: None, 403: None},
    )
    @action(detail=True, methods=["post"])
    def unlink(self, request, uuid=None):
        """
        Delete marketplace resource and related plugin resource from the database without scheduling operations on backend
        and without checking current state of the resource. It is intended to be used
        for removing resource stuck in transitioning state.
        """
        resource: resources_models.Resource = self.get_object()
        logger.info("Starting unlink for resource %s", resource.uuid)
        # Deletion cascades through quota ledgers and can outlast the request timeout.
        # The task records the audit event, and holds the row lock while it deletes.
        resource_uuid = resource.uuid.hex
        transaction.on_commit(
            lambda: resources_tasks.unlink_resource.delay(resource_uuid)
        )
        return Response(status=status.HTTP_202_ACCEPTED)

    unlink_permissions = [structure_permissions.is_staff]

    def create_resource_order(
        self,
        request,
        resource: resources_models.Resource,
        switch_price=None,
        order_author=None,
        **kwargs,
    ):
        """Place an order for an action on an existing resource.

        ``order_author`` names somebody other than the caller as the person the
        order is for. It has no HTTP spelling -- the router only ever supplies
        ``uuid`` -- and is reserved for the automated termination sweeps, which
        replay this view as the system robot because both resolving the
        resource and the delete leg that follows need a role on the project
        that the person named need not hold. Such an order is marked
        ``placed_automatically``: ``created_by`` says who it is for, and
        ``utils.get_order_processing_user`` keeps the work on the robot.
        """
        self.ensure_resource_operations_allowed(resource)
        order = orders_services.place_order(
            project=resource.project,
            offering=resource.offering,
            resource=resource,
            **self._resource_order_fields(
                request, switch_price, order_author, kwargs.get("type")
            ),
            **kwargs,
        )
        return Response({"order_uuid": order.uuid.hex}, status=status.HTTP_200_OK)

    def build_resource_order(
        self,
        request,
        resource: resources_models.Resource,
        switch_price=None,
        order_author=None,
        preview_skipped_checks: "list[str] | None" = None,
        **kwargs,
    ) -> orders_models.Order:
        """The order ``create_resource_order`` places, checked and priced but
        not saved. Raises what the action would answer with an error.

        ``preview_skipped_checks`` marks the order as only previewed: checks
        that would call the backend are left out and named in that list
        (see ``BaseOrderProcessor.skip_in_preview``).
        """
        self.ensure_resource_operations_allowed(resource)
        return orders_services.draft_order(
            resource=resource,
            preview_skipped_checks=preview_skipped_checks,
            **self._resource_order_fields(
                request, switch_price, order_author, kwargs.get("type")
            ),
            **kwargs,
        )

    @staticmethod
    def _resource_order_fields(request, switch_price, order_author, order_type) -> dict:
        """What an order for an action on a resource takes from the call.

        An order for somebody else carries the consumer approval of the
        caller, recorded up front as proposal allocation does: the decision
        was taken elsewhere -- an end date reached, a cost policy fired -- and
        the person named holds no role to approve with, so the order would
        sit in PENDING_CONSUMER and mail every approver on the project about
        something the robot force-approves moments later. A one-time charge,
        such as a renewal fee, is the cost of an update order.
        """
        fields = {
            "actor": orders_services.OrderActor.from_request(request),
            "accepting_terms_of_service": bool(
                request.data.get("accepting_terms_of_service", False)
            ),
        }
        if order_author is not None:
            fields.update(
                created_by=order_author,
                placed_automatically=True,
                consumer_reviewed_by=request.user,
            )
        if order_type == OrderTypes.UPDATE and switch_price is not None:
            # A renewal costs its fee alone; a plan switch its switch price.
            fields["cost"] = switch_price
        return fields

    @extend_schema(
        summary="Terminate a resource",
        description="Creates a marketplace order to terminate the resource. This action is asynchronous and may require approval.",
        request=resources_serializers.ResourceTerminateSerializer,
        responses=orders_serializers.OrderUUIDSerializer,
    )
    @action(detail=True, methods=["post"])
    def terminate(self, request, uuid=None, order_author=None):
        resource: resources_models.Resource = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attributes = serializer.validated_data.get("attributes", {})

        pending_order = orders_utils.get_pending_consumer_terminate_order(resource)
        if pending_order:
            self.check_pending_termination(request, resource, pending_order)
            order = orders_services.confirm_pending_terminate_order(
                pending_order, request.user
            )
            return Response({"order_uuid": order.uuid.hex}, status=status.HTTP_200_OK)

        return self.create_resource_order(
            request=request,
            resource=resource,
            type=OrderTypes.TERMINATE,
            attributes=attributes,
            order_author=order_author,
        )

    def check_pending_termination(
        self,
        request,
        resource: resources_models.Resource,
        pending_order: orders_models.Order,
    ) -> None:
        """Raise unless the caller may confirm ``pending_order``, the
        termination of ``resource`` waiting for consumer approval.

        Confirming approves the pending order, so the request is checked as
        approve_by_consumer checks it.
        """
        if not orders_permissions.user_can_approve_order_as_consumer(
            request, pending_order
        ):
            raise ValidationError(_("Pending order for resource already exists."))
        self.ensure_resource_operations_allowed(resource)
        structure_utils.check_customer_blocked_or_archived(
            pending_order.project.customer
        )

    @extend_schema(
        responses={status.HTTP_200_OK: orders_serializers.OrderUUIDSerializer}
    )
    @action(detail=True, methods=["post"])
    def restore(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()

        if not resource.offering.plugin_options.get("can_restore_resource"):
            raise ValidationError(
                _("Restoring resource is not supported for this offering type.")
            )

        with transaction.atomic():
            resources_utils.lock_and_validate_unique_options_of_resource(resource)
            resource.set_state_creating()
            resource.save(update_fields=["state"])

            return self.create_resource_order(
                request=request,
                resource=resource,
                type=OrderTypes.RESTORE,
                attributes=resource.attributes,
                plan=resource.plan,
                limits=resource.limits,
            )

    restore_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            ["offering.customer"],
        )
    ]

    restore_validators = [
        core_validators.StateValidator(
            ResourceStates.TERMINATED,
            state_enum=ResourceStates,
        ),
    ]

    terminate_serializer_class = resources_serializers.ResourceTerminateSerializer

    terminate_permissions = [resources_permissions.user_can_terminate_resource]

    terminate_validators = [resources_permissions.validate_resource_terminate_state]

    @extend_schema(
        summary="List resource plan periods",
        description="Returns a list of active and future plan periods for the resource. Each period includes the plan details and current component usage.",
        request=None,
        responses=resources_serializers.ResourcePlanPeriodSerializer(many=True),
        filters=False,
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def plan_periods(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        qs = resources_models.ResourcePlanPeriod.objects.filter(resource=resource)
        qs = qs.filter(Q(end=None) | Q(end__gte=month_start(timezone.now())))
        serializer = resources_serializers.ResourcePlanPeriodSerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Move a resource to another project",
        description="Moves a resource and its associated data to a different project. Requires staff permissions.",
        request=resources_serializers.MoveResourceSerializer,
        responses={status.HTTP_200_OK: resources_serializers.ResourceSerializer},
    )
    @action(detail=True, methods=["post"])
    def move_resource(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        request_serializer = resources_serializers.MoveResourceSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        request_serializer.is_valid(raise_exception=True)
        project = request_serializer.validated_data["project"]
        try:
            resources_utils.move_resource(resource, project)
        except resources_utils.MoveResourceException as exception:
            error_message = str(exception)
            return JsonResponse({"error_message": error_message}, status=409)

        response_serializer = resources_serializers.ResourceSerializer(
            resource, context=self.get_serializer_context()
        )

        return Response(response_serializer.data, status=status.HTTP_200_OK)

    move_resource_permissions = [structure_permissions.is_staff]

    @extend_schema(
        summary="Set resource slug",
        description="Updates the slug of a resource. Requires staff or the "
        "RESOURCE.SET_SLUG permission, which no role holds unless the deployment "
        "grants it. Other than staff, a holder cannot change the slug once the "
        "resource's creation order is executing or the resource exists in the "
        "backend.",
        request=resources_serializers.ResourceSlugSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_slug(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(resource, data=request.data)
        serializer.is_valid(raise_exception=True)
        new_slug = serializer.validated_data["slug"]

        with transaction.atomic():
            # Lock the resource and its creation order, so an agent cannot set a
            # backend_id or the order start executing before the save.
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )
            list(
                orders_models.Order.objects.select_for_update()
                .filter(resource=resource, type=OrderTypes.CREATE)
                .values_list("pk", flat=True)
            )
            old_slug = resource.slug
            if new_slug == old_slug:
                return Response(
                    {"status": _("Resource slug is not changed.")},
                    status=status.HTTP_200_OK,
                )

            if (
                not has_staff_access(request)
                and resources_models.Resource.objects.filter(pk=resource.pk)
                .filter(resources_models.slug_locked_q())
                .exists()
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "slug": _(
                            "The slug cannot be changed: the resource is being or "
                            "has been provisioned with a backend account named "
                            "after it."
                        )
                    }
                )
            resource.slug = new_slug
            with reversion.create_revision():
                resource.save(update_fields=["slug"])
                reversion.set_user(request.user)
                reversion.set_comment(f"Slug changed from '{old_slug}' to '{new_slug}'")
        logger.info(
            "%s has changed slug from %s to %s",
            request.user.full_name,
            old_slug,
            new_slug,
        )
        return Response(
            {"status": _("Resource slug has been changed.")},
            status=status.HTTP_200_OK,
        )

    set_slug_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_SLUG,
            resources_permissions.RESOURCE_SLUG_PERMISSION_SOURCES,
        )
    ]

    set_slug_serializer_class = resources_serializers.ResourceSlugSerializer

    @extend_schema(
        summary="Set downscaled flag for resource",
        description="Sets the 'downscaled' flag for a resource. Requires staff permissions.",
        request=resources_serializers.ResourceDownscaledSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_downscaled(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_downscaled = serializer.validated_data["downscaled"]
        old_downscaled = resource.downscaled
        if new_downscaled != old_downscaled:
            resource.downscaled = new_downscaled
            with reversion.create_revision():
                resource.save(update_fields=["downscaled"])
                reversion.set_user(request.user)
                reversion.set_comment(
                    f"Downscaled changed from {old_downscaled} to {new_downscaled}"
                )
            logger.info(
                "%s has changed downscaled from %s to %s for resource %s",
                request.user.full_name,
                old_downscaled,
                new_downscaled,
                resource.uuid,
            )
            return Response(
                {"status": _("Resource downscaled flag has been changed.")},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"status": _("Resource downscaled flag is not changed.")},
                status=status.HTTP_200_OK,
            )

    set_downscaled_permissions = [structure_permissions.is_staff]

    set_downscaled_serializer_class = resources_serializers.ResourceDownscaledSerializer

    @extend_schema(
        summary="Set paused flag for resource",
        description="Sets the 'paused' flag for a resource. Requires staff permissions.",
        request=resources_serializers.ResourcePausedSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_paused(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_paused = serializer.validated_data["paused"]
        old_paused = resource.paused
        # Staff take the pause over from the project grace period either way: a
        # staff pause is not lifted when the end date is extended, and unpausing
        # during the grace period lasts until the next grace-period run.
        took_over = resource.paused_by_grace_period
        if new_paused == old_paused and not took_over:
            return Response(
                {"status": _("Resource paused flag is not changed.")},
                status=status.HTTP_200_OK,
            )
        resource.paused = new_paused
        resource.paused_by_grace_period = False
        with reversion.create_revision():
            resource.save(update_fields=["paused", "paused_by_grace_period"])
            reversion.set_user(request.user)
            reversion.set_comment(
                f"Paused changed from {old_paused} to {new_paused}"
                if new_paused != old_paused
                else "Pause taken over from the project grace period"
            )
        logger.info(
            "%s has set paused from %s to %s for resource %s",
            request.user.full_name,
            old_paused,
            new_paused,
            resource.uuid,
        )
        if new_paused == old_paused:
            return Response(
                {"status": _("Resource paused flag is not changed.")},
                status=status.HTTP_200_OK,
            )
        return Response(
            {"status": _("Resource paused flag has been changed.")},
            status=status.HTTP_200_OK,
        )

    set_paused_permissions = [structure_permissions.is_staff]

    set_paused_serializer_class = resources_serializers.ResourcePausedSerializer

    @extend_schema(
        summary="Set restrict member access flag",
        description="Sets the 'restrict_member_access' flag for a resource. Requires staff permissions.",
        request=resources_serializers.ResourceRestrictMemberAccessSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_restrict_member_access(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_restrict = serializer.validated_data["restrict_member_access"]
        old_restrict = resource.restrict_member_access
        if new_restrict != old_restrict:
            resource.restrict_member_access = new_restrict
            with reversion.create_revision():
                resource.save(update_fields=["restrict_member_access"])
                reversion.set_user(request.user)
                reversion.set_comment(
                    f"Restrict member access changed from {old_restrict} to {new_restrict}"
                )
            logger.info(
                "%s has changed restrict_member_access from %s to %s for resource %s",
                request.user.full_name,
                old_restrict,
                new_restrict,
                resource.uuid,
            )
            return Response(
                {"status": _("Resource restrict_member_access flag has been changed.")},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"status": _("Resource restrict_member_access flag is not changed.")},
                status=status.HTTP_200_OK,
            )

    set_restrict_member_access_permissions = [structure_permissions.is_staff]

    set_restrict_member_access_serializer_class = (
        resources_serializers.ResourceRestrictMemberAccessSerializer
    )

    @extend_schema(
        summary="Adjust resource start and end dates (staff only)",
        description=(
            "Updates both the originating order's start_date and the resource's "
            "end_date in one atomic operation. Intended for helpdesk-style prepaid "
            "offerings where staff need to shift the service window forward. "
            "Does not regenerate invoices, issue credits, or send notifications."
        ),
        request=resources_serializers.AdjustResourceDatesSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def adjust_dates(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        start_date = serializer.validated_data["start_date"]
        end_date = serializer.validated_data["end_date"]
        comment = serializer.validated_data.get("comment", "")

        allowed_states = (
            ResourceStates.CREATING,
            ResourceStates.UPDATING,
            ResourceStates.OK,
            ResourceStates.ERRED,
        )
        if resource.state not in allowed_states:
            raise rf_exceptions.ValidationError(
                _(
                    "Dates can only be adjusted on resources in OK, ERRED, "
                    "CREATING, or UPDATING state."
                )
            )

        if not resource.offering.components.filter(is_prepaid=True).exists():
            raise rf_exceptions.ValidationError(
                _("Action is only available for prepaid resources.")
            )

        with transaction.atomic():
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )
            creation_order = (
                orders_models.Order.objects.select_for_update()
                .filter(resource=resource, type=OrderTypes.CREATE)
                .order_by("created")
                .first()
            )
            with reversion.create_revision():
                if creation_order is not None:
                    creation_order.start_date = start_date
                    creation_order.save(update_fields=["start_date"])
                resource.end_date = end_date
                resource.end_date_requested_by = request.user
                resource.save(update_fields=["end_date", "end_date_requested_by"])
                reversion.set_user(request.user)
                reversion.set_comment(
                    comment
                    or f"Staff adjusted dates: start_date={start_date}, end_date={end_date}"
                )

        template = (
            "End date of marketplace resource %(resource_name)s has been"
            " adjusted by staff. End date: %(end_date)s. User: %(user)s."
        )
        resources_log.log_resource_end_date_has_been_updated(
            resource, request.user, template
        )
        logger.info(
            "%s adjusted dates of resource %s to start=%s end=%s",
            request.user.full_name,
            resource.uuid,
            start_date,
            end_date,
        )
        return Response(
            {"status": _("Resource dates have been adjusted.")},
            status=status.HTTP_200_OK,
        )

    adjust_dates_permissions = [structure_permissions.is_staff]

    adjust_dates_serializer_class = resources_serializers.AdjustResourceDatesSerializer

    def _set_end_date(self, request, is_staff_action):
        resource: resources_models.Resource = self.get_object()
        if not is_staff_action:
            check_end_date_change_for_prepaid(resource, request)
        serializer = resources_serializers.ResourceEndDateByProviderSerializer(
            data=request.data, instance=resource, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        transaction.on_commit(
            lambda: resources_tasks.notify_about_resource_termination.delay(
                resource.uuid.hex, request.user.uuid.hex, is_staff_action
            )
        )

        if not is_staff_action:
            template = (
                "End date of marketplace resource %(resource_name)s has been updated by provider."
                " End date: %(end_date)s."
                " User: %(user)s."
            )
        else:
            template = (
                "End date of marketplace resource %(resource_name)s has been updated by staff."
                " End date: %(end_date)s."
                " User: %(user)s."
            )
        resources_log.log_resource_end_date_has_been_updated(
            resource, request.user, template
        )

        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="Set end date of the resource by staff",
        description="Deprecated: Use set_end_date instead. Allows a staff user to set or update the end date for a resource.",
        request=resources_serializers.ResourceEndDateByProviderSerializer,
        responses={status.HTTP_200_OK: None},
        deprecated=True,
    )
    @action(detail=True, methods=["post"])
    def set_end_date_by_staff(self, request, uuid=None):
        return self._set_end_date(request, True)

    set_end_date_by_staff_permissions = [structure_permissions.is_staff]

    def _set_end_date_v2(self, request, template):
        resource: resources_models.Resource = self.get_object()
        check_end_date_change_for_prepaid(resource, request)

        serializer = resources_serializers.ResourceEndDateSerializer(
            data=request.data, instance=resource, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        transaction.on_commit(
            lambda: resources_tasks.notify_about_resource_termination.delay(
                resource.uuid.hex, request.user.uuid.hex, False
            )
        )
        resources_log.log_resource_end_date_has_been_updated(
            resource, request.user, template
        )
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="List offerings for sub-resources",
        description="Returns a list of offerings that can be provisioned as sub-resources of the current resource.",
        filters=False,
        responses=resources_serializers.SubresourceOfferingSerializer(many=True),
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def offering_for_subresources(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()

        # scope is None for unlinked/terminated resources and offerings
        # without backend integration — GenericKeyMixin managers cannot
        # filter by scope=None.
        if not resource.scope:
            return Response([])

        scope = (
            structure_models.ServiceSettings.objects.filter(
                scope=resource.scope
            ).first()
            or resource.scope
        )

        offerings = catalog_models.Offering.objects.filter(scope=scope)
        result = [
            {"uuid": offering.uuid.hex, "type": offering.type} for offering in offerings
        ]
        return Response(result)

    @extend_schema(
        summary="Pull resource data",
        description="Schedules a task to pull the latest data for the resource from its backend.",
        request=None,
        responses={
            202: {
                "type": "object",
                "properties": {"detail": {"type": "string"}},
            }
        },
    )
    @action(detail=True, methods=["post"])
    def pull(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        pull_executor = plugins.manager.get_pull_resource_executor(
            resource.offering.type
        )
        if not pull_executor:
            return Response(
                {"detail": _("Pull operation is not implemented.")},
                status=status.HTTP_409_CONFLICT,
            )

        match resource.scope:
            case scope if (
                scope is None or resource.offering.type == SITE_AGENT_OFFERING
            ):
                # 1. Case when Waldur doesn't have direct access to the resource backend
                # 2. Case when the resource scope used to be managed by Waldur
                # and now is managed by the Site Agent plugin
                pull_executor.execute(resource)
            case scope if isinstance(scope, structure_models.BaseResource):
                # Case when Waldur has direct access to the backend resource
                pull_executor.execute(scope)

        return Response(
            {"detail": _("Pull operation was successfully scheduled.")},
            status=status.HTTP_202_ACCEPTED,
        )

    # A pull talks to the provider's backend, so seeing the resource is not
    # enough to schedule one.
    pull_permissions = [
        permission_factory(
            PermissionEnum.PULL_RESOURCE,
            ["project", "project.customer", *ORDER_PROVIDER_SOURCES],
        )
    ]
    pull_validators = [
        core_validators.StateValidator(ResourceStates.OK, ResourceStates.ERRED),
        structure_views.check_resource_backend_id,
    ]

    @extend_schema(
        summary="Update resource options",
        description="Updates the options of a resource. If the offering is configured to create orders for option changes, a new UPDATE order will be created. Otherwise, the options are updated directly.",
        request=resources_serializers.ResourceOptionsSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
            status.HTTP_201_CREATED: orders_serializers.OrderUUIDSerializer,
            status.HTTP_409_CONFLICT: None,
        },
    )
    @action(detail=True, methods=["post"])
    def update_options(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data, instance=resource)
        serializer.is_valid(raise_exception=True)
        response = self._change_options(request, resource, serializer)
        # A secret option's value is never part of the options: it is stored
        # encrypted once the change is accepted. It takes effect now, also when
        # the change itself waits for an order.
        option_secrets.store_submitted_secrets(
            resource, serializer.option_secrets, request.user
        )
        return response

    def _change_options(self, request, resource, serializer):
        # A changed formula input changes the limits calculated from it, and so
        # the price: it is always ordered, with the new limits on the order,
        # which needs order creation rights whatever the offering says.
        # The validated options repeat the release the resource runs, which
        # only switch_release changes: an order for other options leaves it
        # out, or it would read as a release change.
        new_options = catalog_releases.without_release(
            serializer.validated_data.get("options", {})
        )
        changed = catalog_limits.changed_derived_inputs(resource, new_options)
        if changed:
            orders_permissions.check_order_creation_permission_as_consumer(
                request, self, resource
            )
            limits = resources_limits.validate_limits(
                resource.limits or {},
                resource.offering,
                resource,
                attributes=catalog_limits.derived_limit_inputs(resource, new_options),
                fallback=resource.limits,
            )
            # A pending update order reserves its unique values, so they are
            # re-checked under the lock in the transaction that creates it.
            with transaction.atomic():
                serializer.lock_and_validate_unique_options()
                return self.create_resource_order(
                    request=request,
                    resource=resource,
                    plan=resource.plan,
                    type=OrderTypes.UPDATE,
                    limits=limits,
                    attributes={
                        # A resource ordered before its resource option existed
                        # has the old value only in its attributes.
                        "old_options": {
                            **(resource.options or {}),
                            **{
                                name: catalog_limits.derived_limit_inputs(resource).get(
                                    name
                                )
                                for name in changed
                            },
                        },
                        "new_options": new_options,
                        "old_limits": resource.limits,
                    },
                )

        # Check if offering requires order creation for option changes
        if resource.offering.plugin_options.get(
            "create_orders_on_resource_option_change"
        ):
            # Store old options for comparison
            old_options = resource.options or {}

            # Create order for option change; as above, it reserves the values.
            with transaction.atomic():
                serializer.lock_and_validate_unique_options()
                return self.create_resource_order(
                    request=request,
                    resource=resource,
                    plan=resource.plan,
                    type=OrderTypes.UPDATE,
                    attributes={
                        "old_options": old_options,
                        "new_options": new_options,
                    },
                )
        else:
            # Direct update without order
            serializer.save()
            return Response(
                {"status": _("Resource options are submitted")},
                status=status.HTTP_200_OK,
            )

    update_options_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_OPTIONS,
            ["project", "project.customer", "offering.customer"],
        ),
        orders_permissions.check_order_creation_permission_for_options,
    ]
    update_options_serializer_class = resources_serializers.ResourceOptionsSerializer
    update_options_validators = [
        core_validators.StateValidator(ResourceStates.OK, state_enum=ResourceStates),
    ]


# States in which a resource's option secrets may be set: from its creation,
# while the provider builds it, until it is being terminated.
OPTION_SECRET_STATES = (
    ResourceStates.CREATING,
    ResourceStates.OK,
    ResourceStates.UPDATING,
    ResourceStates.ERRED,
)


OPTION_SECRET_UNREADABLE = (
    "The stored secret cannot be decrypted with the configured "
    "encryption keys; check FIELD_ENCRYPTION_KEY and "
    "FIELD_ENCRYPTION_KEY_FALLBACKS."
)


@access.describes(
    access.custom(
        "Who holds RESOURCE.REVEAL_API_KEY through a role on the resource's "
        "project or its organization, as for a resource's API keys. Staff, "
        "support and site-wide grants are no exception. A personal access "
        "token reveals one only when it carries RESOURCE.REVEAL_API_KEY and is "
        "unbound or bound to the resource, its project or its organization."
    ),
    needs_object=True,
)
def can_reveal_option_secret(request, view, resource=None):
    if not resource:
        return
    if not check_pat_permission_on_objects(
        request,
        PermissionEnum.REVEAL_RESOURCE_API_KEY,
        [resource, resource.project, resource.project.customer],
    ):
        raise PermissionDenied(
            "A personal access token reveals a secret only when it "
            "carries RESOURCE.REVEAL_API_KEY and is unbound or bound to the "
            "resource, its project or its organization."
        )
    if not resources_utils.holds_reveal_permission(request.user, resource):
        raise PermissionDenied(
            "You do not have permission to reveal the secrets of this resource."
        )


def _option_secret_serializer(view, request, resource):
    serializer = view.get_serializer(
        data=request.data,
        context={**view.get_serializer_context(), "resource": resource},
    )
    serializer.is_valid(raise_exception=True)
    return serializer


def set_option_secret(view, request, source):
    """Store the value of one of the resource's secret options."""
    resource = cast(resources_models.Resource, view.get_object())
    serializer = _option_secret_serializer(view, request, resource)
    option_name = serializer.validated_data["option_name"]
    if (
        source == resources_models.ResourceOptionSecret.Sources.CUSTOMER
        and not serializer.policy.customer_sets
    ):
        raise ValidationError({"option_name": _("The provider sets this secret.")})
    option_secrets.store_secret(
        resource, option_name, serializer.validated_data["value"], source, request.user
    )
    return Response(
        option_secret_serializers.ResourceOptionSecretStatusSerializer(
            option_secrets.secret_statuses(resource)[option_name]
        ).data,
        status=status.HTTP_200_OK,
    )


def reveal_option_secret(view, request, by_customer):
    """The value of one of the resource's secret options. Audited."""
    resource = cast(resources_models.Resource, view.get_object())
    serializer = _option_secret_serializer(view, request, resource)
    option_name = serializer.validated_data["option_name"]
    if by_customer and not serializer.policy.customer_can_reveal:
        # The offering decides; a secret the customer entered is by default
        # shown to them only as set.
        raise PermissionDenied(
            _(
                "This secret is not shown to the customer. Set a new value to "
                "replace it."
            )
        )
    secret = option_secrets.get_secret(resource, option_name)
    if secret is None:
        raise IncorrectStateException(
            _("Secret option %s has no value set.") % option_name
        )
    try:
        value = option_secrets.reveal_secret(secret)
    except InvalidToken:
        raise IncorrectStateException(OPTION_SECRET_UNREADABLE)
    register_secret_value(value)
    resources_log.log_resource_option_secret_revealed(
        resource, option_name, request.user
    )
    response = Response(
        option_secret_serializers.ResourceOptionSecretValueSerializer(
            {"option_name": option_name, "value": value}
        ).data
    )
    # The body carries a live secret; no cache may retain it.
    response["Cache-Control"] = "no-store"
    return response


def check_prepaid_resource(resource):
    if not resource.offering.components.filter(is_prepaid=True).exists():
        raise ValidationError(_("This action is only available for prepaid resources."))


def check_end_date_change_for_prepaid(resource, request):
    """For prepaid resources, only staff can manually change the end date."""
    if resource.offering.components.filter(
        is_prepaid=True
    ).exists() and not has_staff_access(request):
        raise ValidationError(
            _(
                "Only staff can manually change the termination date of a prepaid resource. "
                "Use the renewal action to extend the subscription period."
            )
        )


@extend_schema_view(
    list=extend_schema(
        summary="List consumer resources",
        description="Returns a paginated list of resources accessible to the current user as a service consumer.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a consumer resource",
        description="Returns details of a specific resource accessible to the consumer.",
    ),
    update=extend_schema(
        summary="Update a consumer resource",
        description="Updates the name, description, or end date of a resource.",
    ),
    partial_update=extend_schema(
        summary="Partially update a consumer resource",
        description="Partially updates the name, description, or end date of a resource.",
    ),
)
class ConsumerResourceViewSet(UserRoleMixin, BaseResourceViewSet):
    # Conceal resources whose offering opted into subnet-based concealment from
    # callers outside the resource's access subnets (consumer API only).
    filter_backends = BaseResourceViewSet.filter_backends + (
        resources_filters.ResourceAccessSubnetConcealmentFilterBackend,
    )
    # Resources of projects an app grants read-only access to (a call manager
    # following the projects of the call's accepted proposals) are reachable
    # by these actions only; every other action needs a role. ``details`` stays
    # closed: it serialises the backend object in full, which for some plugins
    # includes credentials meant for project members only. ``order_period_usage``
    # sums the usage behind limit_usage, which retrieve already shows them.
    read_only_project_actions = ("list", "retrieve", "order_period_usage")
    access_declarations = {
        "team_members": [TEAM_VIEW_ACCESS],
        "suggest_name": [resources_serializers.SUGGEST_NAME_ACCESS],
    }

    @extend_schema(
        summary="Set the value of a secret option",
        description="Stores, or replaces, the value of one of the resource's "
        "secret options, encrypted. Only for an option the customer sets "
        "(secret_source customer). The value is checked against the option's "
        "policy and never returned; the response says whether it is set. Audited.",
        request=option_secret_serializers.ResourceOptionSecretSetSerializer,
        responses={
            status.HTTP_200_OK: option_secret_serializers.ResourceOptionSecretStatusSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def set_option_secret(self, request, uuid=None):
        return set_option_secret(
            self, request, resources_models.ResourceOptionSecret.Sources.CUSTOMER
        )

    # Who may change the resource's options.
    set_option_secret_permissions = BaseResourceViewSet.update_options_permissions
    set_option_secret_serializer_class = (
        option_secret_serializers.ResourceOptionSecretSetSerializer
    )
    set_option_secret_validators = [
        core_validators.StateValidator(*OPTION_SECRET_STATES, state_enum=ResourceStates)
    ]

    @extend_schema(
        summary="Reveal the value of a secret option",
        description="Returns the value of one of the resource's secret options, "
        "when the option's policy lets customers read it (customer_can_reveal). "
        "The response must not be cached. Audited, naming any impersonator.",
        request=option_secret_serializers.ResourceOptionSecretNameSerializer,
        responses={
            status.HTTP_200_OK: option_secret_serializers.ResourceOptionSecretValueSerializer,
            status.HTTP_409_CONFLICT: None,
        },
    )
    @action(detail=True, methods=["post"])
    def reveal_option_secret(self, request, uuid=None):
        return reveal_option_secret(self, request, by_customer=True)

    reveal_option_secret_permissions = [can_reveal_option_secret]
    reveal_option_secret_serializer_class = (
        option_secret_serializers.ResourceOptionSecretNameSerializer
    )

    @access.shows(resources_filters.CONSUMER_ACCESS_VISIBILITY)
    def get_queryset(self):
        queryset = resources_filters.filter_resources_by_consumer_access(
            self.queryset,
            self.request,
            read_only=structure_filters.is_read_only_project_action(self),
        )
        return resources_serializers.ResourceSerializer.eager_load(queryset)

    @extend_schema(
        summary="Get resource team",
        description=(
            "Returns the resource's team: project users, and users with a role "
            "only on the resource or on one of its resource projects. Each row "
            "carries the user's project role, or else their resource or "
            "resource-project role, and offering-specific usernames. Use has_consent=true to list only users "
            "with active Terms of Service consent for the offering."
        ),
        request=None,
        responses=resources_serializers.ProjectUserSerializer(many=True),
        filters=False,
        parameters=[
            OpenApiParameter(
                name="has_consent",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="When true, return only users who have active consent for this offering.",
                required=False,
            ),
        ],
    )
    @action(
        detail=True,
        methods=["get"],
        # Not the query filters, but a resource concealed from the caller is
        # not found here either, as on retrieve.
        filter_backends=[
            resources_filters.ResourceAccessSubnetConcealmentFilterBackend
        ],
        pagination_class=None,
    )
    def team(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        users = accounts_utils.get_resource_team_users(resource)
        if request.query_params.get("has_consent", "").lower() == "true":
            users = accounts_utils.filter_users_with_active_offering_consent(
                users, resource.offering
            )
        return resources_utils.build_resource_team_response(resource, request, users)

    team_permissions = [resources_permissions.can_view_resource_team]

    def get_role_management_parents(self, scope):
        # Project managers run the teams of their project's resources.
        return [scope.project]

    def get_user_roles_queryset(self, scope, user=None):
        """Return UserRoles scoped to this resource AND all its resource projects."""
        resource_ct = ContentType.objects.get_for_model(scope)
        project_ct = ContentType.objects.get_for_model(
            resource_projects_models.ResourceProject
        )
        project_ids = scope.projects.values_list("id", flat=True)

        qs = UserRole.objects.filter(
            Q(content_type=resource_ct, object_id=scope.id)
            | Q(content_type=project_ct, object_id__in=project_ids),
            is_active=True,
            user__is_active=True,
        ).select_related("role", "user", "created_by")
        if user:
            qs = qs.filter(user=user)
        return qs

    @extend_schema(
        summary="List team members of a resource",
        description=(
            "One row per user (deduplicated) with their direct Resource role "
            "and a nested `resource_projects[]` array of their per-ResourceProject "
            "grants under this resource. Mirrors the org-level "
            "`customers/{uuid}/users/` shape so the frontend can render an "
            "expandable per-user view."
        ),
        responses={200: resources_serializers.ResourceTeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def team_members(self, request, uuid=None):
        resource = self.get_object()
        if not self.can_view_scope_team(request.user, resource):
            raise PermissionDenied(
                "You do not have permission to list team members of this resource."
            )
        resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
        rp_ct = ContentType.objects.get_for_model(
            resource_projects_models.ResourceProject
        )
        rp_by_id = {
            rp.id: rp
            for rp in resource_projects_models.ResourceProject.available_objects.filter(
                resource=resource
            )
        }
        rp_ids = list(rp_by_id)
        users = (
            User.objects.filter(
                Q(
                    userrole__content_type=resource_ct,
                    userrole__object_id=resource.id,
                )
                | Q(
                    userrole__content_type=rp_ct,
                    userrole__object_id__in=rp_ids,
                ),
                userrole__is_active=True,
                is_active=True,
            )
            .distinct()
            .order_by("username")
        )
        search_string = request.query_params.get(
            "search_string"
        ) or request.query_params.get("user_keyword")
        if search_string:
            users = users.filter(
                Q(first_name__icontains=search_string)
                | Q(last_name__icontains=search_string)
                | Q(email__icontains=search_string)
                | Q(username__icontains=search_string)
            ).distinct()
        page = self.paginate_queryset(users)
        context = {**self.get_serializer_context(), "resource": resource}

        # Bulk-load every role grant for the page's users in two queries
        # (resource scope + resource_project scope) grouped by user, so the
        # per-member serializer fields resolve from these maps instead of
        # querying UserRole once per member (mirrors
        # utils.build_resource_team_response). Priming each RP grant's
        # generic-FK scope from rp_by_id keeps the nested serializer's
        # scope.* reads from fanning out too.
        page_user_ids = [user.id for user in page]
        resource_roles_by_user: dict = {}
        for grant in (
            UserRole.objects.filter(
                content_type=resource_ct,
                object_id=resource.id,
                user_id__in=page_user_ids,
                is_active=True,
            )
            .select_related("role")
            .order_by("role__name")
        ):
            # Prime the generic-FK scope (all these grants point at this
            # resource) so MemberSyncFieldsMixin._sync_row's scope check
            # doesn't fetch the Resource once per grant.
            grant.scope = resource
            resource_roles_by_user.setdefault(grant.user_id, []).append(grant)

        rp_roles_by_user: dict = {}
        for grant in (
            UserRole.objects.filter(
                content_type=rp_ct,
                object_id__in=rp_ids,
                user_id__in=page_user_ids,
                is_active=True,
            )
            .select_related("role")
            .order_by("role__name")
        ):
            grant.scope = rp_by_id.get(grant.object_id)
            rp_roles_by_user.setdefault(grant.user_id, []).append(grant)

        context["resource_roles_by_user"] = resource_roles_by_user
        context["rp_roles_by_user"] = rp_roles_by_user

        # Agent-reported per-grant sync state, opt-in per offering. The
        # index is keyed exactly like MemberSyncFieldsMixin._sync_row
        # looks it up; when the flag is off the context key stays absent
        # and the serializer omits the sync fields entirely, keeping the
        # opted-out response shape (and query cost) unchanged.
        if (resource.offering.plugin_options or {}).get(
            "enable_membership_sync_status"
        ):
            context["member_sync_index"] = {
                row.report_key: row
                for row in resource_projects_models.ResourceMemberSyncStatus.objects.filter(
                    resource=resource
                )
            }
            report = resource_projects_models.ResourceMemberSyncReport.objects.filter(
                resource=resource
            ).first()
            context["member_sync_reported_at"] = report and report.reported_at
        serializer = resources_serializers.ResourceTeamMemberSerializer(
            page,
            many=True,
            context=context,
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Set end date of the resource",
        description="Allows a consumer (customer owner) to set or update the end date for a resource.",
        request=resources_serializers.ResourceEndDateSerializer,
        responses={status.HTTP_200_OK: None},
    )
    @action(detail=True, methods=["post"])
    def set_end_date(self, request, uuid=None):
        template = (
            "End date of marketplace resource %(resource_name)s has been updated by consumer."
            " End date: %(end_date)s."
            " User: %(user)s."
        )
        return self._set_end_date_v2(request, template)

    set_end_date_permissions = [resources_permissions.user_can_set_end_date_as_consumer]
    set_end_date_serializer_class = resources_serializers.ResourceEndDateSerializer

    @extend_schema(
        summary="Suggest a resource name",
        description=(
            "Generates a suggested name for a new resource based on the project and offering. "
            "If the offering has a `resource_name_pattern` in `plugin_options`, "
            "it is used as a Python format string with variables: "
            "`{customer_name}`, `{customer_slug}`, `{project_name}`, `{project_slug}`, "
            "`{offering_name}`, `{offering_slug}`, `{plan_name}`, `{counter}`, "
            "and `{attributes[KEY]}` for any order form value."
        ),
        request=resources_serializers.ResourceSuggestNameSerializer,
        responses={200: {"type": "object", "properties": {"name": {"type": "string"}}}},
        examples=[
            OpenApiExample(
                "Suggest a name for a new resource",
                value={
                    "project": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "offering": "b2c3d4e5-f678-9012-3456-7890abcdef12",
                },
                response_only=False,
                request_only=True,
            ),
            OpenApiExample(
                "Example response with suggested name",
                value={"name": "customer-slug-project-slug-offering-slug-1"},
                response_only=True,
                request_only=False,
            ),
        ],
    )
    @action(detail=False, methods=["post"])
    def suggest_name(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project: structure_models.Project = serializer.validated_data["project"]
        offering: catalog_models.Offering = serializer.validated_data["offering"]
        plan = serializer.validated_data.get("plan")
        attributes = serializer.validated_data.get("attributes") or {}
        return Response(
            {
                "name": resources_utils.generate_resource_name(
                    project, offering, plan=plan, attributes=attributes
                )
            }
        )

    suggest_name_serializer_class = resources_serializers.ResourceSuggestNameSerializer

    @extend_schema(
        summary="Switch resource plan",
        description="Creates a marketplace order to switch the billing plan for a resource. This action is asynchronous and may require approval.",
        request=resources_serializers.ResourceSwitchPlanSerializer,
        responses=orders_serializers.OrderUUIDSerializer,
    )
    @action(detail=True, methods=["post"])
    def switch_plan(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        plan = serializer.validated_data["plan"]

        # The new plan may round a derived limit differently, or not bill its
        # component as a limit at all, which refuses the switch.
        limits = catalog_limits.apply_derived_limits(
            resource.limits or {},
            resource.offering,
            catalog_limits.derived_limit_inputs(resource),
            plan=plan,
            fallback=resource.limits,
        )

        return self.create_resource_order(
            request=request,
            resource=resource,
            old_plan=resource.plan,
            plan=plan,
            type=OrderTypes.UPDATE,
            limits=limits,
        )

    switch_plan_serializer_class = resources_serializers.ResourceSwitchPlanSerializer

    @extend_schema(
        summary="List the releases a resource may move to",
        description="Returns the release the resource runs, the offering's "
        "release settings, and the releases the offering's rules let it move "
        "to, newest first. Each target lists the releases the move brings in, "
        "with their changelogs.",
        responses=resources_serializers.ResourceReleaseTargetsSerializer,
    )
    @action(detail=True, methods=["get"])
    def release_targets(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        offering = resource.offering
        settings = catalog_releases.ReleaseSettings.of(offering)
        releases = list(offering.releases.all()) if settings.enabled else []
        current = resources_releases.current_release(resource)
        pending_order = resources_releases.unfinished_change(resource).first()
        pending = catalog_releases.release_of(
            (pending_order.attributes or {}).get("new_options")
            if pending_order
            else None
        )
        # Nothing is offered while the resource cannot move at all, so that
        # the reason, not an empty list, is what a client shows.
        change_refusal = resources_releases.change_refusal(resource)
        targets = (
            []
            if change_refusal
            else [
                release
                for release in catalog_releases.ordered(releases)
                if catalog_releases.refusal(settings, current, release) is None
            ]
        )
        if not change_refusal and not targets:
            change_refusal = str(
                _("No release can replace the current one under this offering's rules.")
            )
        context = {
            **self.get_serializer_context(),
            "current": current,
            "releases": releases,
        }
        data = {
            "current_version": current,
            "current": catalog_releases.find(releases, current) if current else None,
            "pending_version": pending or "",
            "settings": {
                "enabled": settings.enabled,
                "label": settings.label,
                "upgrade_policy": settings.upgrade_policy,
            },
            "targets": targets,
            "change_refusal": change_refusal or "",
        }
        return Response(
            resources_serializers.ResourceReleaseTargetsSerializer(
                data, context=context
            ).data
        )

    @extend_schema(
        summary="Move a resource to another release",
        description="Creates an update order that moves the resource to another "
        "release of its offering, within the offering's rules (see "
        "release_targets). The order is an option change that holds only the "
        "release_version option; the resource records the new release when it "
        "is done. It costs nothing and changes neither plan nor limits. "
        "update_options cannot change the release.",
        request=resources_serializers.ResourceSwitchReleaseSerializer,
        responses=orders_serializers.OrderUUIDSerializer,
    )
    @action(detail=True, methods=["post"])
    def switch_release(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("request_comment") or None
        return resources_releases.change_release(
            resource,
            serializer.validated_data["release_version"],
            lambda locked, release: self.create_resource_order(
                request=request,
                resource=locked,
                type=OrderTypes.UPDATE,
                attributes=catalog_releases.release_change_attributes(
                    resources_releases.current_release(locked), release.version
                ),
                request_comment=comment,
            ),
        )

    switch_release_serializer_class = (
        resources_serializers.ResourceSwitchReleaseSerializer
    )

    @extend_schema(
        summary="Update resource limits",
        description="Creates a marketplace order to update the limits (e.g., CPU, RAM) for a resource. This action is asynchronous and may require approval.",
        request=resources_serializers.ResourceUpdateLimitsSerializer,
        responses=orders_serializers.OrderUUIDSerializer,
        examples=[
            OpenApiExample(
                "Update resource limits",
                value={"limits": {"cpu": 4, "ram_gb": 8}},
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def update_limits(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        limits = serializer.validated_data["limits"]
        request_comment = serializer.validated_data.get("request_comment", "")
        attachment = serializer.validated_data.get("attachment")

        # Derived limits are set by the server, so compare what it would order.
        limits = resources_limits.validate_limits(limits, resource.offering, resource)

        if resource.limits == limits:
            raise ValidationError(
                "Impossible to create update orders with limits set to exactly the same."
            )

        return self.create_resource_order(
            request=request,
            resource=resource,
            plan=resource.plan,
            type=OrderTypes.UPDATE,
            limits=limits,
            attributes={"old_limits": resource.limits},
            request_comment=request_comment,
            attachment=attachment,
        )

    @extend_schema(
        summary="Set resource spending limits",
        description="Replaces the spending limits of the resource's usage-based "
        "components at once, with no order or provider approval. Each value must "
        "be within the provider's maximum. The usage-limit restriction is "
        "re-evaluated immediately.",
        request=resources_serializers.SetResourceSpendingLimitsSerializer,
        responses=resources_serializers.SetResourceSpendingLimitsSerializer,
        examples=[
            OpenApiExample(
                "Daily and monthly limits",
                value={"spending_limits": {"token_cost": {"day": 20, "month": 300}}},
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def set_spending_limits(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )
            if resource.state not in spending_limits.EDITABLE_STATES:
                raise ValidationError(
                    _("Spending limits cannot be changed in the current state.")
                )
            limits = spending_limits.validate_resource_limits(
                serializer.validated_data["spending_limits"],
                resource.offering,
                resource.plan,
            )
            old_limits = resource.spending_limits
            if limits != old_limits:
                resource.spending_limits = limits
                resource.save(update_fields=["spending_limits"])
                usage_log.log_resource_spending_limits_updated(
                    resource, old_limits, limits
                )

        usage_utils.evaluate_usage_limit_restriction(resource)
        return Response({"spending_limits": limits})

    set_spending_limits_serializer_class = (
        resources_serializers.SetResourceSpendingLimitsSerializer
    )
    set_spending_limits_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            ["project", "project.customer"],
        ),
    ]

    def check_reallocation_target_permissions(self, request, target):
        """Authorize a reallocation target with the checks of update_limits.

        Targets come from the request body rather than the action's object, so
        the view's permission checks do not cover them. Each target gets an
        update order of its own, which update_limits on that resource would
        also create, so it runs the same checks. A refusal is reported as
        invalid input naming the target by the UUID the caller sent, not by
        anything the caller may not know about it.
        """
        for check in self.update_limits_permissions:
            try:
                check(request, self, target)
            except rf_exceptions.PermissionDenied as error:
                raise rf_exceptions.ValidationError(
                    _(
                        "User does not have permission to update target resource "
                        "%(uuid)s limits: %(reason)s"
                    )
                    % {"uuid": target.uuid.hex, "reason": error.detail}
                )

    @extend_schema(
        summary="Reallocate resource limits",
        description="Creates marketplace orders to reallocate limits from source resource to target resources.",
        request=resources_serializers.ResourceReallocateLimitsSerializer,
        responses=resources_serializers.ResourceReallocateLimitsResponseSerializer,
        examples=[
            OpenApiExample(
                "Reallocate limits",
                value={
                    "limits": {"cores": 2, "ram": 4},
                    "targets": [
                        {
                            "resource_uuid": "550e8400-e29b-41d4-a716-446655440000",
                            "allocated_limits": {"cores": 1, "ram": 2},
                        },
                        {
                            "resource_uuid": "660e8400-e29b-41d4-a716-446655440001",
                            "allocated_limits": {"cores": 1, "ram": 2},
                        },
                    ],
                },
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def reallocate_limits(self, request, uuid=None):
        source_resource = cast(resources_models.Resource, self.get_object())

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        limits_to_reallocate = serializer.validated_data["limits"]
        targets = serializer.validated_data["targets"]

        # Looked up as update_limits looks up its resource, so a target the
        # caller may not see is reported as missing rather than as forbidden.
        target_resources = {
            resource.uuid: resource
            for resource in self.filter_queryset(self.get_queryset())
            .filter(uuid__in=[target["resource_uuid"] for target in targets])
            .prefetch_related(None)
        }
        for target_resource in target_resources.values():
            self.check_reallocation_target_permissions(request, target_resource)

        resources_utils.validate_reallocation(
            source_resource,
            limits_to_reallocate,
            targets,
            target_resources,
            may_lower_increase_only=orders_permissions.may_lower_increase_only_limits(
                request, source_resource
            ),
        )

        source_new_limits = resources_utils.calculate_new_limits(
            source_resource.limits, limits_to_reallocate, subtract=True
        )

        actor = orders_services.OrderActor.from_request(request)
        # One source order and the target orders: all are placed, or none.
        with transaction.atomic():
            # The offering type re-derives the source's limits, so moving a
            # component a sum adds up lowers the sum too: the increase-only
            # check runs on what is ordered, beyond the components named above.
            source_order = orders_services.place_order(
                project=source_resource.project,
                offering=source_resource.offering,
                resource=source_resource,
                actor=actor,
                plan=source_resource.plan,
                type=OrderTypes.UPDATE,
                limits=source_new_limits,
                attributes={"old_limits": source_resource.limits},
                accepting_terms_of_service=bool(
                    request.data.get("accepting_terms_of_service", False)
                ),
            )

            target_orders = []
            for target_data in targets:
                # The instance authorized above, so that each order goes where
                # its permissions were checked.
                target_resource = target_resources[target_data["resource_uuid"]]
                self.ensure_resource_operations_allowed(target_resource)
                target_orders.append(
                    orders_services.place_order(
                        project=target_resource.project,
                        offering=target_resource.offering,
                        resource=target_resource,
                        actor=actor,
                        plan=target_resource.plan,
                        type=OrderTypes.UPDATE,
                        limits=resources_utils.calculate_new_limits(
                            target_resource.limits,
                            target_data["allocated_limits"],
                            subtract=False,
                        ),
                        attributes={"old_limits": target_resource.limits},
                        accepting_terms_of_service=bool(
                            request.data.get("accepting_terms_of_service", False)
                        ),
                        # A target only gains what the source gives up.
                        skip=orders_services.OrderCheckSkip.LIMIT_INCREASE_ONLY,
                    )
                )

        return Response(
            {
                "source_order_uuid": source_order.uuid.hex,
                "target_order_uuids": [order.uuid.hex for order in target_orders],
            }
        )

    reallocate_limits_serializer_class = (
        resources_serializers.ResourceReallocateLimitsSerializer
    )

    update_limits_serializer_class = (
        resources_serializers.ResourceUpdateLimitsSerializer
    )

    switch_plan_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.SWITCH_RESOURCE_PLAN,
            ["project", "project.customer"],
        ),
        orders_permissions.check_order_creation_permission,
    ]
    reallocate_limits_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            ["project", "project.customer"],
        ),
        orders_permissions.check_order_creation_permission,
    ]
    update_limits_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            ["project", "project.customer"],
        ),
        orders_permissions.check_order_creation_permission,
    ]

    switch_plan_validators = [
        core_validators.StateValidator(resources_models.Resource.States.OK),
    ]

    # Moving to another release is a change of what the resource runs, asked
    # for as an options change is: by who may change its options.
    switch_release_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_OPTIONS,
            ["project", "project.customer", "offering.customer"],
        ),
        orders_permissions.check_order_creation_permission_for_release,
    ]
    switch_release_validators = [
        core_validators.StateValidator(resources_models.Resource.States.OK),
    ]

    update_limits_validators = [
        core_validators.StateValidator(resources_models.Resource.States.OK),
    ]

    @extend_schema(
        summary="Renew a prepaid resource",
        description="Creates a renewal order to extend the subscription period of a prepaid resource. Optionally, limits can be upgraded at the same time.",
        request=resources_serializers.ResourceRenewSerializer,
        responses={200: orders_serializers.OrderUUIDSerializer},
        examples=[
            OpenApiExample(
                "Renew for 12 months with limit upgrade",
                value={"extension_months": 12, "limits": {"storage": 200}},
            ),
            OpenApiExample(
                "Renew for 6 months without changing limits",
                value={"extension_months": 6},
            ),
        ],
    )
    @action(detail=True, methods=["post"])
    def renew(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())

        serializer = self.get_serializer(
            data=request.data,
            context={"resource": resource},  # Pass resource to serializer context
        )
        serializer.is_valid(raise_exception=True)

        extension_months = serializer.validated_data["extension_months"]
        new_limits = serializer.validated_data.get("limits")  # This can be None
        request_comment = serializer.validated_data.get("request_comment", "")
        attachment = serializer.validated_data.get("attachment")

        # Priced at the limits the order will apply: those left out keep their
        # current values and derived ones are set by the server.
        final_limits = resources_utils.renewal_limits(resource, new_limits)

        # Extend from the current end date, or from today if it has passed (the
        # local date, as for the end-date sweeps and the estimate). A renewal
        # that only lowers limits extends from where the paid-up value spread
        # over the lower limits runs out instead.
        quote = resource.get_renewal_quote(extension_months, final_limits)
        new_end_date = quote["new_end_date"]

        # The priced lines are recorded on the order, so that it shows what the
        # user is charged for each term and the invoice bills exactly that.
        renewal_lines = quote["lines"]
        # Less the volume discount the invoice will give, where it is known now:
        # the order cost is what the consumer is quoted and approves.
        renewal_cost = sum(
            (line["total"] - line["discount_total"] for line in renewal_lines),
            Decimal("0"),
        )

        # Create an 'UPDATE' order to handle the renewal.
        # The order processor will be responsible for updating the resource's
        # end_date and limits upon successful payment/approval.
        order_attributes = {
            "name": resource.name,
            "action": "renew",
            "old_limits": resource.limits,
            "old_end_date": resource.end_date.isoformat()
            if resource.end_date
            else None,
            "paid_up_end_date": quote["paid_up_end_date"].isoformat(),
            "new_end_date": new_end_date.isoformat(),
            "extension_months": extension_months,
            # The prices the quote used, so the invoice matches it even if the
            # plan price changes before the renewal is approved.
            "unit_prices": {
                c.component.type: str(c.price) for c in resource.plan.components.all()
            }
            if resource.plan
            else {},
            "cost_lines": resources_utils.serialize_renewal_lines(renewal_lines),
        }

        # The renewal cost is passed as 'switch_price' to the order,
        # which is the mechanism for one-time charges on UPDATE orders.
        response = self.create_resource_order(
            request=request,
            resource=resource,
            plan=resource.plan,
            type=OrderTypes.UPDATE,
            limits=final_limits,
            attributes=order_attributes,
            switch_price=renewal_cost,
            request_comment=request_comment,
            attachment=attachment,
        )

        # Silence all expiring_resource user actions for this resource
        # since a renewal order has been submitted
        from waldur_core.user_actions.models import UserAction

        UserAction.objects.filter(
            action_type="expiring_resource",
            resource_uuid=resource.uuid,
            is_silenced=False,
        ).update(is_silenced=True, silenced_at=timezone.now())

        return response

    renew_serializer_class = resources_serializers.ResourceRenewSerializer

    renew_permissions = [
        resources_permissions.check_tos_consent_permission,
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_LIMITS,  # Re-use existing permission
            ["project", "project.customer"],
        ),
        orders_permissions.check_order_creation_permission,
    ]

    renew_validators = [
        core_validators.StateValidator(ResourceStates.OK, ResourceStates.ERRED),
        check_prepaid_resource,
    ]

    @extend_schema(
        summary="Estimate renewal cost breakdown",
        request=resources_serializers.RenewalEstimateRequestSerializer,
        responses={200: resources_serializers.RenewalEstimateResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def estimate_renewal(self, request, uuid=None):
        resource = self.get_object()
        serializer = resources_serializers.RenewalEstimateRequestSerializer(
            data=request.data, context={"resource": resource}
        )
        serializer.is_valid(raise_exception=True)
        estimate = resource.get_renewal_estimate(
            serializer.validated_data["extension_months"],
            resources_utils.renewal_limits(
                resource, serializer.validated_data.get("limits")
            ),
        )
        response_serializer = resources_serializers.RenewalEstimateResponseSerializer(
            estimate
        )
        return Response(response_serializer.data)

    estimate_renewal_serializer_class = (
        resources_serializers.RenewalEstimateRequestSerializer
    )

    estimate_renewal_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            ["project", "project.customer"],
        ),
    ]

    estimate_renewal_validators = [
        core_validators.StateValidator(ResourceStates.OK, ResourceStates.ERRED),
    ]

    @extend_schema(
        summary="Estimate the charge for a prepaid limit change",
        description=(
            "Prices a change of a prepaid resource's limits outside a renewal as "
            "the invoice will: the difference for the calendar months left of the "
            "term, a partial month as the fraction of its own days, with the "
            "volume discount known now. A lower limit is a credit."
        ),
        request=resources_serializers.LimitChangeEstimateRequestSerializer,
        responses={200: resources_serializers.LimitChangeEstimateResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def estimate_limit_change(self, request, uuid=None):
        resource = self.get_object()
        serializer = resources_serializers.LimitChangeEstimateRequestSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        quote = resource.get_limit_change_quote(
            resources_utils.renewal_limits(
                resource, serializer.validated_data["limits"]
            )
        )
        response_serializer = (
            resources_serializers.LimitChangeEstimateResponseSerializer(quote)
        )
        return Response(response_serializer.data)

    estimate_limit_change_serializer_class = (
        resources_serializers.LimitChangeEstimateRequestSerializer
    )

    estimate_limit_change_permissions = estimate_renewal_permissions

    estimate_limit_change_validators = [
        core_validators.StateValidator(ResourceStates.OK, ResourceStates.ERRED),
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List provider resources",
        description="Returns a paginated list of resources for offerings managed by the current user as a service provider.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a provider resource",
        description="Returns details of a specific resource from a provider's perspective.",
    ),
    update=extend_schema(
        summary="Update a provider resource",
        description="Updates the name or description of a resource. Requires provider permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a provider resource",
        description="Partially updates the name or description of a resource. Requires provider permissions.",
    ),
)
@extend_schema_view(
    list_users=extend_schema(
        responses=accounts_serializers.ProviderUserRoleDetailsSerializer(many=True)
    )
)
class ProviderResourceViewSet(UserRoleMixin, BaseResourceViewSet):
    # The provider's side: references it sets are not limited to what
    # its user can see as a customer.
    acts_as_provider = True

    @access.shows(ResourceQuerySet.PROVIDER_VISIBILITY)
    def get_queryset(self):
        # Avoid N+1 queries when serializing offering fields (image, thumbnail, etc.)
        queryset = self.queryset.filter_for_service_provider(self.request.user)
        return resources_serializers.ResourceSerializer.eager_load(queryset)

    def get_user_roles_queryset(self, scope, user=None):
        return accounts_utils.user_roles_for_provider_caller(
            self.request.user, scope, scope.offering, user
        )

    def get_list_users_serializer(self, queryset, scope):
        return accounts_serializers.ProviderUserRoleDetailsSerializer(
            queryset,
            many=True,
            context={"request": self.request, "offering": scope.offering},
        )

    @extend_schema(
        summary="Get resource team",
        description=(
            "Returns the project users of this resource from the service "
            "provider perspective; users with a role only on the resource or "
            "its resource projects are not listed. When ENFORCE_USER_CONSENT_FOR_OFFERINGS is enabled and the "
            "offering has active Terms of Service, only users with active consent are "
            "returned (staff and support still see the full team)."
        ),
        request=None,
        responses=resources_serializers.ProjectUserSerializer(many=True),
        filters=False,
        parameters=[
            OpenApiParameter(
                name="has_consent",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description=(
                    "When ENFORCE_USER_CONSENT_FOR_OFFERINGS is disabled, passing true "
                    "returns only users who have active consent for this offering."
                ),
                required=False,
            ),
        ],
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def team(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        offering = resource.offering
        # The project team only. The site agent's Waldur-to-Waldur federation
        # adds everyone listed here to the remote project, and roles held only
        # on the resource or its resource projects are never pushed to a
        # remote Waldur.
        users = resource.project.get_users()
        if accounts_utils.should_filter_provider_resource_team_by_consent(
            request.user, offering
        ):
            users = accounts_utils.filter_users_with_active_offering_consent(
                users, offering
            )
        elif request.query_params.get("has_consent", "").lower() == "true":
            users = accounts_utils.filter_users_with_active_offering_consent(
                users, offering
            )
        return resources_utils.build_resource_team_response(resource, request, users)

    team_permissions = [resources_permissions.can_view_resource_team]

    @extend_schema(
        summary="List users a robot account on this resource may link",
        description=(
            "Returns the project and organization users of this resource, and "
            "users with a role on the resource or one of its resource projects, "
            "that a robot account may link as users or as the responsible user. When "
            "ENFORCE_USER_CONSENT_FOR_OFFERINGS is enabled and the offering has "
            "active Terms of Service, only users with active consent are returned, "
            "for every caller."
        ),
        request=None,
        responses=structure_serializers.BasicUserSerializer(many=True),
        filters=False,
        parameters=[
            OpenApiParameter(
                name="full_name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by full name.",
                required=False,
            ),
            OpenApiParameter(
                name="user_keyword",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by full name, username or email.",
                required=False,
            ),
        ],
    )
    @action(detail=True, methods=["get"], filter_backends=[])
    def robot_account_users(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        users = accounts_utils.get_robot_account_linkable_users(resource)
        full_name = request.query_params.get("full_name")
        if full_name:
            users = core_filters.filter_by_full_name(users, full_name)
        user_keyword = request.query_params.get("user_keyword")
        if user_keyword:
            users = core_filters.filter_by_user_keyword(users, user_keyword)
        page = self.paginate_queryset(
            users.order_by("first_name", "last_name", "username")
        )
        serializer = structure_serializers.BasicUserSerializer(
            page, many=True, context={"request": request}
        )
        return self.get_paginated_response(serializer.data)

    robot_account_users_permissions = [
        resources_permissions.can_link_robot_account_users
    ]

    @extend_schema(
        summary="Set end date by provider",
        description="Deprecated: Use set_end_date instead. Allows a service provider to set or update the end date for a resource.",
        request=resources_serializers.ResourceEndDateByProviderSerializer,
        responses={200: None},
        deprecated=True,
    )
    @action(detail=True, methods=["post"])
    def set_end_date_by_provider(self, request, uuid=None):
        return self._set_end_date(request, False)

    set_end_date_by_provider_permissions = [
        resources_permissions.user_can_set_end_date_by_provider
    ]

    @extend_schema(
        summary="Set end date of the resource",
        description="Allows a service provider to set or update the end date for a resource.",
        request=resources_serializers.ResourceEndDateSerializer,
        responses={status.HTTP_200_OK: None},
    )
    @action(detail=True, methods=["post"])
    def set_end_date(self, request, uuid=None):
        template = (
            "End date of marketplace resource %(resource_name)s has been updated by provider."
            " End date: %(end_date)s."
            " User: %(user)s."
        )
        return self._set_end_date_v2(request, template)

    set_end_date_permissions = [resources_permissions.user_can_set_end_date_as_provider]
    set_end_date_serializer_class = resources_serializers.ResourceEndDateSerializer

    @extend_schema(
        summary="Set resource backend ID",
        description="Allows a service provider to set or update the backend ID for a resource, linking it to an external system's identifier.",
        request=resources_serializers.ResourceBackendIDSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_backend_id(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_backend_id = serializer.validated_data["backend_id"]
        resources_utils.validate_backend_id(
            new_backend_id, resource.offering, exclude_resource=resource
        )
        old_backend_id = resource.backend_id
        if new_backend_id != old_backend_id:
            resource.backend_id = serializer.validated_data["backend_id"]
            resource.save(update_fields=["backend_id"])
            logger.info(
                "%s has changed backend_id from %s to %s",
                request.user.full_name,
                old_backend_id,
                new_backend_id,
            )

            return Response(
                {"status": _("Resource backend_id has been changed.")},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"status": _("Resource backend_id is not changed.")},
                status=status.HTTP_200_OK,
            )

    set_backend_id_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_ID,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]
    set_backend_id_serializer_class = resources_serializers.ResourceBackendIDSerializer

    @extend_schema(
        summary="Set resource effective ID",
        description="Allows a service provider to set or update the effective ID for a resource. The effective ID represents the backend identifier assigned by a downstream provider in federated Waldur deployments.",
        request=resources_serializers.ResourceEffectiveIDSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_effective_id(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_effective_id = serializer.validated_data["effective_id"]
        old_effective_id = resource.effective_id
        if new_effective_id != old_effective_id:
            resource.effective_id = new_effective_id
            resource.save(update_fields=["effective_id"])
            logger.info(
                "%s has changed effective_id from %s to %s",
                request.user.full_name,
                old_effective_id,
                new_effective_id,
            )
            return Response(
                {"status": _("Resource effective_id has been changed.")},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"status": _("Resource effective_id is not changed.")},
                status=status.HTTP_200_OK,
            )

    set_effective_id_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_ID,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]
    set_effective_id_serializer_class = (
        resources_serializers.ResourceEffectiveIDSerializer
    )

    @extend_schema(
        summary="Update resource options directly",
        description="Allows a service provider to directly update the options of a resource without creating an order. This is typically used for administrative changes or backend synchronization.",
        request=resources_serializers.ResourceOptionsSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def update_options_direct(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data, instance=resource)
        serializer.is_valid(raise_exception=True)
        changed = catalog_limits.changed_derived_inputs(
            resource, serializer.validated_data.get("options", {})
        )
        if changed:
            # Written straight to the resource, the value would no longer
            # match the limits billed for it.
            raise ValidationError(
                {
                    "options": _(
                        "%s sets limits, so a change to it has to be ordered "
                        "(update_options)."
                    )
                    % ", ".join(sorted(changed))
                }
            )
        # Always update options directly without creating orders
        serializer.save()
        return Response(
            {"status": _("Resource options have been updated directly.")},
            status=status.HTTP_200_OK,
        )

    update_options_direct_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_OPTIONS,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]
    update_options_direct_serializer_class = (
        resources_serializers.ResourceOptionsSerializer
    )

    @extend_schema(
        summary="Set the value of a secret option",
        description="Lets the service provider or its site agent store, or "
        "replace, the value of one of the resource's secret options, encrypted, "
        "whoever the option's source. The value is never returned; the response "
        "says whether it is set. Audited.",
        request=option_secret_serializers.ResourceOptionSecretSetSerializer,
        responses={
            status.HTTP_200_OK: option_secret_serializers.ResourceOptionSecretStatusSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def set_option_secret(self, request, uuid=None):
        return set_option_secret(
            self, request, resources_models.ResourceOptionSecret.Sources.PROVIDER
        )

    set_option_secret_permissions = update_options_direct_permissions
    set_option_secret_serializer_class = (
        option_secret_serializers.ResourceOptionSecretSetSerializer
    )
    set_option_secret_validators = [
        core_validators.StateValidator(*OPTION_SECRET_STATES, state_enum=ResourceStates)
    ]

    @extend_schema(
        summary="Reveal the value of a secret option",
        description="Lets the service provider or its site agent read the value "
        "of one of the resource's secret options, such as a VPN pre-shared key "
        "to configure its end of a tunnel. The response must not be cached. "
        "Audited, naming any impersonator.",
        request=option_secret_serializers.ResourceOptionSecretNameSerializer,
        responses={
            status.HTTP_200_OK: option_secret_serializers.ResourceOptionSecretValueSerializer,
            status.HTTP_409_CONFLICT: None,
        },
    )
    @action(detail=True, methods=["post"])
    def reveal_option_secret(self, request, uuid=None):
        return reveal_option_secret(self, request, by_customer=False)

    reveal_option_secret_permissions = update_options_direct_permissions
    reveal_option_secret_serializer_class = (
        option_secret_serializers.ResourceOptionSecretNameSerializer
    )

    @extend_schema(
        summary="Submit a report for a resource",
        description="Allows a service provider to submit a report (e.g., usage or status report) for a resource.",
        request=resources_serializers.ResourceReportSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def submit_report(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resource.report = serializer.validated_data["report"]
        resource.save(update_fields=["report"])

        return Response({"status": _("Report is submitted")}, status=status.HTTP_200_OK)

    submit_report_permissions = [
        permission_factory(
            PermissionEnum.SUBMIT_RESOURCE_REPORT,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]
    submit_report_serializer_class = resources_serializers.ResourceReportSerializer

    @extend_schema(
        summary="Set resource state to OK",
        description="Allows a service provider to manually set the resource state to OK. This is useful for recovering from Erred state.",
        methods=["POST"],
        request=None,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_state_ok(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        resource.set_state_ok()
        resource.save(update_fields=["state"])
        return Response(
            {"status": _("Resource state has been set to OK.")},
            status=status.HTTP_200_OK,
        )

    set_state_ok_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]
    set_state_ok_validators = [
        core_validators.StateValidator(
            ResourceStates.ERRED,
            ResourceStates.CREATING,
            ResourceStates.UPDATING,
            ResourceStates.TERMINATING,
            state_enum=ResourceStates,
        )
    ]

    @extend_schema(
        summary="Set resource backend metadata",
        description="Allows a service provider to set or update the backend-specific metadata for a resource.",
        request=resources_serializers.ResourceBackendMetadataSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_backend_metadata(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        resource.backend_metadata = serializer.validated_data["backend_metadata"]
        resource.save(update_fields=["backend_metadata"])

        return Response(
            {"status": _("The backend metadata is updated")}, status=status.HTTP_200_OK
        )

    set_backend_metadata_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_METADATA,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    set_backend_metadata_serializer_class = (
        resources_serializers.ResourceBackendMetadataSerializer
    )

    @extend_schema(
        summary="Report per-member sync statuses for a resource",
        description=(
            "Complete report from the site agent: afterwards the resource's "
            "stored member sync statuses are exactly the submitted set. Only "
            "the differences are written; unchanged statuses are left as "
            "they are, and the report time is recorded once per resource. "
            "Requires the offering to opt in via the "
            "enable_membership_sync_status plugin option. Entries whose "
            "user cannot be resolved are skipped and echoed back in the "
            "response instead of failing the whole report."
        ),
        request=resources_serializers.MemberSyncStatusReportSerializer,
        responses={
            status.HTTP_200_OK: resources_serializers.MemberSyncStatusReportResultSerializer,
            status.HTTP_409_CONFLICT: resources_serializers.DetailResponseSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_membership_sync_statuses(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        if not (resource.offering.plugin_options or {}).get(
            "enable_membership_sync_status"
        ):
            return Response(
                {"detail": "Membership sync status is not enabled for this offering."},
                status=status.HTTP_409_CONFLICT,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        rp_by_uuid = {
            rp.uuid.hex: rp
            for rp in resource_projects_models.ResourceProject.available_objects.filter(
                resource=resource
            )
        }

        # Resolve every referenced user up front with two bulk queries
        # (by UUID, then by username) rather than one or two User lookups
        # per reported entry.
        statuses = serializer.validated_data["statuses"]
        users_by_uuid = {
            user.uuid.hex: user
            for user in User.objects.filter(
                uuid__in={e["user_uuid"].hex for e in statuses if e.get("user_uuid")}
            )
        }
        users_by_username = {
            user.username: user
            for user in User.objects.filter(
                username__in={e["username"] for e in statuses if e.get("username")}
            )
        }

        rows: dict[tuple, resource_projects_models.ResourceMemberSyncStatus] = {}
        skipped = []
        for entry in statuses:
            user = None
            if entry.get("user_uuid"):
                user = users_by_uuid.get(entry["user_uuid"].hex)
            if user is None and entry.get("username"):
                user = users_by_username.get(entry["username"])
            if user is None:
                skipped.append(entry.get("username") or entry["user_uuid"].hex)
                continue
            resource_project = None
            if (
                entry["scope_type"]
                == resource_projects_models.ResourceMemberSyncStatus.ScopeTypes.RESOURCE_PROJECT
            ):
                resource_project = rp_by_uuid.get(entry["resource_project_uuid"].hex)
                if resource_project is None:
                    skipped.append(entry["resource_project_uuid"].hex)
                    continue
            row = resource_projects_models.ResourceMemberSyncStatus(
                resource=resource,
                user=user,
                scope_type=entry["scope_type"],
                resource_project=resource_project,
                role_name=entry["role_name"],
                state=entry["state"],
                message=entry.get("message", ""),
            )
            # A grant listed twice keeps its last entry.
            rows[row.report_key] = row

        # The agent reports every cycle and most reports change nothing, so
        # only the differences are written rather than replacing every row.
        now = timezone.now()
        with transaction.atomic():
            # Serialize reports for one resource: two diffs taken against the
            # same snapshot would both insert the same new rows.
            resources_models.Resource.objects.select_for_update(of=("self",)).only(
                "id"
            ).get(pk=resource.pk)
            existing: dict[
                tuple, resource_projects_models.ResourceMemberSyncStatus
            ] = {}
            stale_ids = []
            for (
                current
            ) in resource_projects_models.ResourceMemberSyncStatus.objects.filter(
                resource=resource
            ):
                if current.report_key in existing:
                    stale_ids.append(current.id)  # duplicate left by a past report
                else:
                    existing[current.report_key] = current

            to_create = []
            to_update = []
            for key, row in rows.items():
                current = existing.get(key)
                if current is None:
                    to_create.append(row)
                elif (current.state, current.message) != (row.state, row.message):
                    current.state = row.state
                    current.message = row.message
                    current.modified = now
                    to_update.append(current)
            stale_ids.extend(
                current.id for key, current in existing.items() if key not in rows
            )

            if stale_ids:
                resource_projects_models.ResourceMemberSyncStatus.objects.filter(
                    id__in=stale_ids
                ).delete()
            if to_update:
                resource_projects_models.ResourceMemberSyncStatus.objects.bulk_update(
                    to_update, ["state", "message", "modified"]
                )
            if to_create:
                resource_projects_models.ResourceMemberSyncStatus.objects.bulk_create(
                    to_create
                )
            resource_projects_models.ResourceMemberSyncReport.objects.update_or_create(
                resource=resource, defaults={"reported_at": now}
            )

        result = resources_serializers.MemberSyncStatusReportResultSerializer(
            {"stored": len(rows), "skipped": skipped}
        )
        return Response(result.data, status=status.HTTP_200_OK)

    # Reuses the backend-metadata permission: sync statuses are
    # agent-reported backend state.
    set_membership_sync_statuses_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_METADATA,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    set_membership_sync_statuses_serializer_class = (
        resources_serializers.MemberSyncStatusReportSerializer
    )

    @extend_schema(
        summary="Set resource access endpoints",
        description="Allows a service provider to replace the set of access "
        "endpoints (name + URL) reported for a resource. Used to surface "
        "dynamic per-resource endpoints (e.g. an inference API) in the UI.",
        request=resources_serializers.ResourceEndpointsSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_endpoints(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        for endpoint in serializer.validated_data["endpoints"]:
            validate_endpoint_domain(resource.offering, endpoint["url"])

        with transaction.atomic():
            resource.endpoints.all().delete()
            for endpoint in serializer.validated_data["endpoints"]:
                resources_models.ResourceAccessEndpoint.objects.create(
                    resource=resource,
                    name=endpoint["name"],
                    url=endpoint["url"],
                )

        return Response(
            {"status": _("The access endpoints are updated")},
            status=status.HTTP_200_OK,
        )

    set_endpoints_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_METADATA,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    set_endpoints_serializer_class = resources_serializers.ResourceEndpointsSerializer

    @extend_schema(
        summary="Set resource state to erred",
        description="Allows a service provider to manually set the state of a resource to 'erred'. An error message and traceback can be provided.",
        request=resources_serializers.ResourceSetStateErredSerializer,
        responses={status.HTTP_200_OK: None},
    )
    @action(detail=True, methods=["post"])
    def set_as_erred(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            # Re-read under a lock: the copy get_object() loaded may already be
            # stale, and saving all of its fields would undo concurrent changes.
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )
            update_fields = ["state"]

            if serializer.validated_data.get("error_message"):
                resource.error_message = serializer.validated_data["error_message"]
                update_fields.append("error_message")

            if serializer.validated_data.get("error_traceback"):
                resource.error_traceback = serializer.validated_data["error_traceback"]
                update_fields.append("error_traceback")

            resource.set_state_erred()
            resource.save(update_fields=update_fields)

            if resource.scope and hasattr(resource.scope, "set_erred"):
                resource.scope.set_erred()
                resource.scope.save()

        return Response(status=status.HTTP_200_OK)

    set_as_erred_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    set_as_erred_serializer_class = (
        resources_serializers.ResourceSetStateErredSerializer
    )

    @extend_schema(
        summary="Set resource state to OK",
        description="Allows a service provider to manually set the state of a resource to 'OK', clearing any previous error messages.",
        request=None,
        responses={status.HTTP_200_OK: None},
    )
    @action(detail=True, methods=["post"])
    def set_as_ok(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()

        with transaction.atomic():
            # Re-read under a lock and decide on the current state, not on the
            # copy get_object() loaded.
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )

            if resource.state == ResourceStates.OK:
                logger.warning("Resource %s is already in OK state", resource)
                return Response(status=status.HTTP_200_OK)

            try:
                resource.set_state_ok()
            except TransitionNotAllowed:
                raise ValidationError(
                    _("Resource in state %s cannot be set to OK.")
                    % resource.get_state_display()
                )
            resource.error_message = ""
            resource.error_traceback = ""
            resource.save(update_fields=["state", "error_message", "error_traceback"])

            if resource.scope and hasattr(resource.scope, "set_ok"):
                resource.scope.set_ok()
                resource.scope.save()

        return Response(status=status.HTTP_200_OK)

    set_as_ok_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Refresh last sync time",
        description="Updates the 'last_sync' timestamp for a resource to the current time. This is useful for backend agents to signal that a resource is being actively monitored.",
        request=None,
        responses={status.HTTP_200_OK: None},
    )
    @action(detail=True, methods=["post"])
    def refresh_last_sync(self, request, uuid=None):
        resource = cast(resources_models.Resource, self.get_object())
        resource.last_sync = timezone.now()
        resource.save(update_fields=["last_sync"])
        return Response(status=status.HTTP_200_OK)

    refresh_last_sync_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Set resource limits",
        description="Allows a service provider to directly set the limits for a resource. This is typically used for administrative changes or backend synchronization, bypassing the normal order process.",
        request=resources_serializers.ResourceSetLimitsSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_limits(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        new_limits = dict(serializer.validated_data["limits"])

        # Unlike the order path, this action performs no key validation, so an
        # agent can push backend-native keys that do not correspond to any
        # offering component (e.g. an inference backend reporting "max_tokens"
        # while the offering only declares "token_cost"). Such orphan keys later
        # crash limit formatting on resource update. Reject them: this is a
        # configuration skew between the agent and the offering that must not
        # pass unnoticed. The agent has no error handling for set_limits 4xx and
        # will mark the resource as ERRED, which is the intended signal that the
        # agent's limit reporting needs fixing. (This differs from the
        # periodic-policy echo handling below, which deliberately absorbs a
        # benign inflated value for a *known* component instead of erroring.)
        known_component_types = set(
            resource.offering.components.values_list("type", flat=True)
        )
        unknown_types = set(new_limits) - known_component_types
        if unknown_types:
            raise ValidationError(
                {
                    "limits": _("Unknown component types: %s")
                    % ", ".join(sorted(unknown_types))
                }
            )

        resolved = billing_mode.resolve_for_resource(resource)
        limit_based_components = resource.offering.components.filter(
            type__in=resolved.limit_types
        )

        # When a SLURM periodic usage policy is active on the offering, the
        # policy computes the backend-side limit from resource.limits with a
        # grace_ratio multiplier baked in. If we accept set_limits writes
        # for the same component, the agent's reverse-sync echoes that
        # inflated value back into resource.limits, and the next policy
        # cycle inflates it again — geometric growth per round-trip.
        # Drop offending entries silently rather than rejecting: the agent
        # has no error-handling for set_limits 4xx and would mark the
        # resource as ERRED.
        has_active_periodic_policy = hooks.has_slurm_periodic_policy(resource.offering)
        ignored_components = {}
        if has_active_periodic_policy:
            for component in limit_based_components:
                if component.type not in new_limits:
                    continue
                old_value = resource.limits.get(component.type)
                new_value = new_limits[component.type]
                if old_value == new_value:
                    continue
                ignored_components[component.type] = {
                    "from": old_value,
                    "to": new_value,
                }
                if old_value is None:
                    del new_limits[component.type]
                else:
                    new_limits[component.type] = old_value
            if ignored_components:
                logger.warning(
                    "Ignoring set_limits change(s) on resource %s for LIMIT-typed "
                    "components governed by an active SlurmPeriodicUsagePolicy: %s. "
                    "Use an update_limits order to change them.",
                    resource,
                    ignored_components,
                )

        # Unlike the order path, this action does not reject a value that falls
        # outside the bounds the offering declares. Rejecting would mean a 4xx,
        # which the agent does not handle and answers by marking the resource
        # ERRED, so a configuration skew between the agent and the offering
        # would break the resource. Narrow the value to the nearest acceptable
        # one instead — downwards for a precision the backend would truncate
        # anyway — and log the divergence: these limits are what gets billed,
        # and the log is the signal that the agent's reporting needs fixing.
        clamped_components = {}
        for component_type, component in resolved.limit_components.items():
            if component_type not in new_limits:
                continue
            value = new_limits[component_type]
            if value == resource.limits.get(component_type):
                # The request does not change this component: the agent is
                # echoing what is already stored, or the policy branch above
                # has just restored it. A bound that the stored value does not
                # satisfy predates this request — narrowing it here would
                # resize a working resource, and bill for it, over something
                # nobody asked to change. Bounds apply to what the agent
                # actually moves.
                continue
            clamped_value, reason = resources_limits.clamp_limit_value(
                value,
                component,
                resource,
                stored_value=resource.limits.get(component_type),
            )
            if reason is None:
                continue
            if clamped_value is None:
                # The component's own bounds leave nothing acceptable to fall
                # back to, so keep whatever the resource already had.
                old_value = resource.limits.get(component_type)
                if old_value is None:
                    del new_limits[component_type]
                    outcome = "dropped"
                else:
                    new_limits[component_type] = old_value
                    outcome = old_value
            else:
                new_limits[component_type] = clamped_value
                outcome = clamped_value
            clamped_components[component_type] = {
                "from": value,
                "to": outcome,
                "reason": reason,
            }
        if clamped_components:
            logger.warning(
                "Clamping set_limits value(s) on resource %s to the bounds declared "
                "by the offering components: %s. The agent is expected to report "
                "limits the offering accepts.",
                resource,
                clamped_components,
            )

        # A plugin-level validator judges the limits as a whole and can only
        # reject, so there is no nearest acceptable value to narrow to. Keep the
        # stored limits and still answer 200, for the same reason the bounds
        # above clamp rather than reject.
        limits_validator = plugins.manager.get_limits_validator(resource.offering.type)
        if limits_validator:
            try:
                limits_validator(new_limits)
            except rf_exceptions.ValidationError as e:
                logger.warning(
                    "Ignoring set_limits write on resource %s: the %s validator "
                    "rejected the resulting limits %s: %s",
                    resource,
                    resource.offering.type,
                    new_limits,
                    e,
                )
                return Response(
                    {"status": _("The resource limits are unchanged")},
                    status=status.HTTP_200_OK,
                )

        for component in limit_based_components:
            if (
                component.type in resource.limits
                and component.type in new_limits
                and new_limits[component.type] != resource.limits[component.type]
            ) or (
                component.type not in resource.limits and component.type in new_limits
            ):
                logger.warning(
                    "Limit of the limit based component %s has been changed for resource %s from %s to %s",
                    component.type,
                    resource,
                    resource.limits.get(component.type),
                    new_limits.get(component.type),
                )

        resource.limits = new_limits
        resource.save(update_fields=["limits"])

        return Response(
            {"status": _("The resource limits are updated")}, status=status.HTTP_200_OK
        )

    set_limits_serializer_class = resources_serializers.ResourceSetLimitsSerializer

    set_limits_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_STATE,
            OFFERING_SCOPED_SOURCES,
            binding_on_path=True,
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List offerings for a specific resource category",
        description="""
        Returns a paginated list of offerings that belong to a specified category and are associated with at least one active resource accessible to the current user.
        This endpoint is useful for finding other offerings in the same category as a user's existing resources.
        """,
        parameters=[
            OpenApiParameter(
                name="category_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                required=True,
                description="The UUID of the category to filter offerings by.",
            ),
            OpenApiParameter(
                name="name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by offering name (case-insensitive partial match).",
            ),
        ],
    )
)
class ResourceOfferingsViewSet(ListAPIView):
    serializer_class = resources_serializers.ResourceOfferingSerializer
    queryset = catalog_models.Offering.objects.all()  # used by OpenAPI introspector
    filterset_class = structure_filters.NameFilterSet

    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user. It lists the offerings of the category's "
                "non-terminated resources that the caller sees as a consumer: "
                + ResourceQuerySet.CONSUMER_VISIBILITY
            )
        ],
    }

    def get_category(self):
        if "category_uuid" not in self.kwargs:
            raise rf_exceptions.ValidationError("Category UUID is required.")
        category_uuid = self.kwargs["category_uuid"]
        if not is_uuid_like(category_uuid):
            raise rf_exceptions.ValidationError("Category UUID is invalid.")
        return get_object_or_404(catalog_models.Category, uuid=category_uuid)

    def get_queryset(self):
        user = self.request.user
        category = self.get_category()
        qs = cast(ResourceQuerySet, resources_models.Resource.objects.all())
        offerings = (
            qs.filter_for_service_consumer(user)
            .filter(offering__category=category)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("offering_id", flat=True)
        )
        return catalog_models.Offering.objects.filter(pk__in=offerings)


def _apply_runtime_state_scope_filters(
    resources, user, scope, projects, *, explicit_scope_only=False
):
    if project_uuid := scope.get("project_uuid"):
        project = get_object_or_404(projects, uuid=project_uuid)
        resources = resources.filter(project=project)

    if customer_uuid := scope.get("customer_uuid"):
        customers = filter_queryset_for_user(
            structure_models.Customer.objects.all(), user
        )
        customer = get_object_or_404(customers, uuid=customer_uuid)
        resources = resources.filter(
            project__customer=customer,
            project__in=projects,
        )
    elif not explicit_scope_only and not scope.get("project_uuid"):
        resources = resources.filter(project__in=projects)

    if category_uuid := scope.get("category_uuid"):
        resources = resources.filter(offering__category__uuid=category_uuid)

    return resources


def _get_runtime_state_scoped_resources(user, scope):
    # Only ever read, so read-only grants count: a granted project can be named
    # as the scope, but in it only the granted resources contribute.
    projects = filter_queryset_for_user(
        structure_models.Project.objects.all(), user, read_only=True
    )
    resources = resources_models.Resource.objects.exclude(
        state=ResourceStates.TERMINATED
    )
    if not (user.is_staff or user.is_support):
        role_projects = filter_queryset_for_user(
            structure_models.Project.objects.all(), user
        )
        resources = resources.filter(
            Q(project__in=role_projects) | get_read_only_resource_q(user)
        )
    resources = _apply_runtime_state_scope_filters(resources, user, scope, projects)

    if offering_uuid := scope.get("offering_uuid"):
        # A service provider rarely holds a role in the consumer projects its
        # resources live in, so the project-based scope above would hide every
        # runtime state of its own offering. Add back the resources of this
        # offering that are visible from the provider side.
        provider_resources = _apply_runtime_state_scope_filters(
            resources_models.Resource.objects.filter(offering__uuid=offering_uuid)
            .filter_for_service_provider(user)
            .exclude(state=ResourceStates.TERMINATED),
            user,
            scope,
            projects,
            explicit_scope_only=True,
        )
        resources = resources_models.Resource.objects.filter(
            Q(id__in=resources.filter(offering__uuid=offering_uuid).values("id"))
            | Q(id__in=provider_resources.values("id"))
        ).exclude(state=ResourceStates.TERMINATED)

    return resources


class RuntimeStatesViewSet(generics.GenericAPIView):
    queryset = resources_models.Resource.objects.none()
    serializer_class = resources_serializers.RuntimeStatesSerializer
    filter_backends = []
    pagination_class = None

    # What _get_runtime_state_scoped_resources counts. Change the two together.
    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user. It reads the non-terminated resources of "
                "projects the caller can see; with offering_uuid, only that "
                "offering's resources the caller sees as consumer or as provider."
            )
        ],
    }

    @extend_schema(
        summary="List available runtime states for resources",
        description="""
        Returns a unique, sorted list of runtime states for resources accessible to the current user.
        The runtime state is a backend-specific state of a resource (e.g., 'ACTIVE', 'SHUTOFF' for a VM).
        This endpoint is useful for building dynamic filters in a user interface.

        At least one scope query parameter is required: `project_uuid`, `category_uuid`,
        `offering_uuid`, or `customer_uuid`.
        """,
        parameters=[
            OpenApiParameter(
                name="project_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter runtime states by resources within a specific project.",
                extensions={"x-waldur-operation-id": "projects_retrieve"},
            ),
            OpenApiParameter(
                name="category_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter runtime states by resources belonging to a specific category.",
                extensions={"x-waldur-operation-id": "marketplace_categories_retrieve"},
            ),
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter runtime states by resources of a specific offering.",
                extensions={
                    "x-waldur-operation-id": "marketplace_provider_offerings_retrieve"
                },
            ),
            OpenApiParameter(
                name="customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter runtime states by resources within a specific customer.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
        ],
        request=None,
        responses={
            200: resources_serializers.RuntimeStatesSerializer(many=True),
        },
        examples=[
            OpenApiExample(
                "Example response for runtime states",
                summary="A list of unique runtime states found for the user's resources.",
                description="The response is a list of objects, each containing a `value` (the raw state from the backend) and a `label` (a lowercase version for display).",
                value=[
                    {"value": "ACTIVE", "label": "active"},
                    {"value": "BUILDING", "label": "building"},
                    {"value": "SHUTOFF", "label": "shutoff"},
                ],
            )
        ],
    )
    def get(self, request, **kwargs):
        filter_serializer = resources_serializers.RuntimeStatesFilterSerializer(
            data=request.query_params
        )
        filter_serializer.is_valid(raise_exception=True)
        resources = _get_runtime_state_scoped_resources(
            request.user, filter_serializer.validated_data
        )
        runtime_states = set(
            resources.values_list(
                "backend_metadata__runtime_state", flat=True
            ).distinct()
        )
        result = sorted(
            [
                {"value": state, "label": state.lower()}
                for state in runtime_states
                if state
            ],
            key=lambda option: option["value"],
        )
        return Response(result)


def user_can_approve_resource_limit_change_request(
    request, view, obj: resources_models.ResourceLimitChangeRequest | None = None
):
    """Only users with UPDATE_RESOURCE_LIMITS on customer or project can approve/reject.

    The rule of ``update_limits`` on the resource, checked on the request so
    that a personal access token approves only where it could change the
    limits itself.
    """
    if not obj:
        return
    if has_permission_on_any_source(
        request,
        PermissionEnum.UPDATE_RESOURCE_LIMITS,
        obj.resource,
        ["project", "project.customer"],
    ):
        return
    raise PermissionDenied()


def check_order_creation_permission_for_limit_change_request(
    request, view, obj: resources_models.ResourceLimitChangeRequest | None = None
):
    """Approving a request submits a marketplace order on the requester's
    behalf, so the approver needs order creation rights as well. Rejecting
    creates nothing and is deliberately not gated on this."""
    if not obj:
        return
    orders_permissions.check_order_creation_permission(request, view, obj.resource)


def _is_change_request_author(message):
    """A check that passes the request's author alone."""

    @access.describes(access.owned("The request's author."), needs_object=True)
    def is_change_request_author(request, view, obj=None):
        if obj is not None and obj.created_by != request.user:
            raise PermissionDenied(message)

    return is_change_request_author


class ResourceLimitChangeRequestViewSet(EagerLoadMixin, core_views.ActionsViewSet):
    queryset = resources_models.ResourceLimitChangeRequest.objects.all()
    serializer_class = resources_serializers.ResourceLimitChangeRequestSerializer
    create_serializer_class = (
        resources_serializers.ResourceLimitChangeRequestCreateSerializer
    )
    # Visibility is fully scoped in get_queryset (privileged scopes or own
    # requests).
    filter_backends = [DjangoFilterBackend]
    filterset_class = resources_filters.ResourceLimitChangeRequestFilter
    disabled_actions = ["update", "partial_update", "destroy"]
    lookup_field = "uuid"

    access_declarations = {
        "create": [resources_serializers.REQUESTS_LIMIT_CHANGE],
    }

    @access.shows(
        "Requests on resources of organizations and projects where the caller "
        f"holds {PermissionEnum.UPDATE_RESOURCE_LIMITS.value}, and requests they "
        "made. Staff, support and holders of it site-wide see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        # A site-wide grant covers every request. A grant on a customer or
        # project covers that scope. Anyone else sees requests they created.
        if holds_global_permission(user, PermissionEnum.UPDATE_RESOURCE_LIMITS):
            return qs
        privileged_customer_ids = UserRole.objects.filter(
            user=user,
            role__permissions__permission=PermissionEnum.UPDATE_RESOURCE_LIMITS,
            content_type__model="customer",
            is_active=True,
        ).values_list("object_id", flat=True)
        privileged_project_ids = UserRole.objects.filter(
            user=user,
            role__permissions__permission=PermissionEnum.UPDATE_RESOURCE_LIMITS,
            content_type__model="project",
            is_active=True,
        ).values_list("object_id", flat=True)
        return qs.filter(
            Q(resource__project__customer_id__in=privileged_customer_ids)
            | Q(resource__project_id__in=privileged_project_ids)
            | Q(created_by=user)
        )

    reject_permissions = [user_can_approve_resource_limit_change_request]

    approve_permissions = reject_permissions + [
        check_order_creation_permission_for_limit_change_request
    ]

    @extend_schema(
        request=ReviewCommentSerializer,
        responses=orders_serializers.OrderUUIDSerializer,
        description="Approve resource limit change request and apply limits via marketplace order.",
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, **kwargs):
        limit_change_request: resources_models.ResourceLimitChangeRequest = (
            self.get_object()
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")

        resource = limit_change_request.resource
        requested_limits = limit_change_request.requested_limits

        if resource.state != resources_models.Resource.States.OK:
            raise ValidationError(_("Resource is not in OK state."))

        if resource.limits == requested_limits:
            raise ValidationError(
                _("Requested limits are identical to the current resource limits.")
            )

        # Re-checked here rather than trusted from creation time: the offering
        # may have stopped accepting these while the request waited. Reject and
        # cancel stay open so such requests can still be closed out.
        if not resources_utils.offering_allows_limit_change_requests(resource.offering):
            raise ValidationError(
                _("This offering no longer accepts limit change requests.")
            )

        # The resource's limits may have grown since the request was filed,
        # turning it into a decrease; the approver must be exempt to grant it.
        if not orders_permissions.may_lower_increase_only_limits(request, resource):
            resources_utils.validate_requested_limit_increase_only(
                resource, requested_limits
            )

        with transaction.atomic():
            order = resource_changes.create_limit_update_order(
                resource,
                requested_limits,
                orders_services.OrderActor.from_request(request),
                # Checked above on the requested limits.
                skip=orders_services.OrderCheckSkip.LIMIT_INCREASE_ONLY,
            )
            limit_change_request.approve(request.user, comment)

        return Response(
            {"order_uuid": order.uuid.hex},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=ReviewCommentSerializer,
        responses={status.HTTP_200_OK: None},
        description="Reject resource limit change request.",
    )
    @action(detail=True, methods=["post"])
    def reject(self, request, **kwargs):
        limit_change_request: resources_models.ResourceLimitChangeRequest = (
            self.get_object()
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")
        limit_change_request.reject(request.user, comment)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        request=None,
        responses=orders_serializers.OrderInfoResponseSerializer,
        description="Cancel resource limit change request. Only the creator can cancel.",
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, **kwargs):
        limit_change_request: resources_models.ResourceLimitChangeRequest = (
            self.get_object()
        )
        limit_change_request.cancel()
        return Response(
            {"detail": _("Resource limit change request has been canceled.")},
            status=status.HTTP_200_OK,
        )

    cancel_permissions = [
        _is_change_request_author(
            _("You can only cancel your own resource limit change requests.")
        )
    ]

    approve_serializer_class = reject_serializer_class = ReviewCommentSerializer
    approve_validators = reject_validators = cancel_validators = [
        core_validators.StateValidator(ReviewStates.PENDING, state_enum=ReviewStates)
    ]


def user_can_approve_resource_end_date_change_request(
    request, view, obj: resources_models.ResourceEndDateChangeRequest | None = None
):
    """Deciding a request needs the same right as setting the date outright.

    SET_RESOURCE_END_DATE, checked against the resource's project and its
    customer, so approving is never harder than doing it yourself and no one can
    reach the outcome while bypassing review.

    Deliberately not ORDER.APPROVE: there is no order here, and that permission
    is also granted on the offering, which would hand a consumer-side decision
    to the provider.

    Checked on the request, as ``user_can_set_end_date_as_consumer`` is, so
    that a personal access token's scopes and bindings apply.
    """
    if not obj:
        return
    if has_permission_on_any_source(
        request,
        PermissionEnum.SET_RESOURCE_END_DATE,
        obj.resource,
        ["project.customer", "project"],
    ):
        return
    raise PermissionDenied()


class ResourceEndDateChangeRequestViewSet(EagerLoadMixin, core_views.ActionsViewSet):
    """End date change requests from users who cannot change the date themselves.

    The request records what was asked for; approving it writes the date onto
    the resource. No order is created on any path. Requests are published as
    events so an external approval system can decide instead.
    """

    queryset = resources_models.ResourceEndDateChangeRequest.objects.all()
    serializer_class = resources_serializers.ResourceEndDateChangeRequestSerializer
    create_serializer_class = (
        resources_serializers.ResourceEndDateChangeRequestCreateSerializer
    )
    # Seeing a request follows seeing the resource it concerns: GenericRoleFilter
    # applies the model's Permissions paths, so anyone with a role on the project
    # or its customer sees every request on that resource, and nobody else sees
    # any. Deciding is a separate and narrower question, answered by
    # user_can_approve_resource_end_date_change_request.
    filter_backends = [structure_filters.GenericRoleFilter, DjangoFilterBackend]
    filterset_class = resources_filters.ResourceEndDateChangeRequestFilter
    disabled_actions = ["update", "partial_update", "destroy"]
    lookup_field = "uuid"

    access_declarations = {
        "create": [resources_serializers.REQUESTS_END_DATE_CHANGE],
    }
    approve_permissions = reject_permissions = [
        user_can_approve_resource_end_date_change_request
    ]

    @staticmethod
    def _lock_pending_request(end_date_request):
        """Re-read the request under a row lock and insist it is still pending.

        StateValidator runs before the action, so two concurrent decisions (or
        a decision racing the requester's cancel) can both pass it. Must be
        called inside transaction.atomic().
        """
        locked = resources_models.ResourceEndDateChangeRequest.objects.select_for_update().get(
            pk=end_date_request.pk
        )
        if locked.state != ReviewStates.PENDING:
            raise ValidationError(
                _("This end date change request has already been %(state)s.")
                % {"state": locked.get_state_display()}
            )
        return locked

    @extend_schema(
        request=ReviewCommentSerializer,
        responses={status.HTTP_200_OK: None},
        description="Approve resource end date change request and apply the date "
        "to the resource.",
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, **kwargs):
        end_date_request: resources_models.ResourceEndDateChangeRequest = (
            self.get_object()
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")

        with transaction.atomic():
            end_date_request = self._lock_pending_request(end_date_request)
            resource = end_date_request.resource
            requested_end_date = end_date_request.requested_end_date

            if resource.state != resources_models.Resource.States.OK:
                raise ValidationError(_("Resource is not in OK state."))

            if resource.end_date == requested_end_date:
                raise ValidationError(
                    _("Requested end date is identical to the current end date.")
                )

            # Re-checked here rather than trusted from creation time, for the
            # same reason the date is: the offering may have stopped accepting
            # these while the request waited — the option turned off, or a
            # prepaid component added, which routes extensions through renewal
            # instead.
            if not resources_utils.offering_allows_end_date_change_requests(
                resource.offering
            ):
                raise ValidationError(
                    _("This offering no longer accepts end date change requests.")
                )

            # Likewise the date: it may have stopped being acceptable while the
            # request waited, for instance because the project end date moved in.
            resources_utils.validate_end_date_for_resource(resource, requested_end_date)

            # The end date is a Waldur-side concept — moving it provisions and
            # releases nothing — so the approval writes it directly. The
            # approver is recorded as the requester of the date, mirroring the
            # direct path.
            resource_changes.apply_end_date(resource, requested_end_date, request.user)

            end_date_request.approve(request.user, comment)

        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        request=ReviewCommentSerializer,
        responses={status.HTTP_200_OK: None},
        description="Reject resource end date change request.",
    )
    @action(detail=True, methods=["post"])
    def reject(self, request, **kwargs):
        end_date_request: resources_models.ResourceEndDateChangeRequest = (
            self.get_object()
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")
        with transaction.atomic():
            end_date_request = self._lock_pending_request(end_date_request)
            end_date_request.reject(request.user, comment)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="Set end date change request backend ID",
        description="Records the identifier this request has in an external "
        "approval system, so that system can correlate its own record with the "
        "Waldur request when reporting a verdict.",
        request=resources_serializers.ResourceEndDateChangeRequestBackendIDSerializer,
        responses={status.HTTP_200_OK: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_backend_id(self, request, **kwargs):
        """Record the external approval system's identifier for this request.

        Deliberately *not* modelled on OrderViewSet.set_backend_id, despite the
        name. That one carries SET_RESOURCE_BACKEND_ID scoped to
        ["offering", "offering.customer"], and every backend id in the
        marketplace is provider-only for the same reason — see
        ResourceBackendIDTest, which asserts the consumer side gets 404.

        This identifier is a different thing: the consumer's own approval
        workflow item reference, on a consumer-owned request. Reusing
        SET_RESOURCE_BACKEND_ID here would make one permission mean
        "provider may set identifiers" in three places and the opposite in a
        fourth, so the approve permission gates it instead. Nothing is granted
        by that in practice: an external approver both correlates and decides,
        and when the decision stays inside Waldur no backend id is ever set.
        """
        end_date_request: resources_models.ResourceEndDateChangeRequest = (
            self.get_object()
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_backend_id = serializer.validated_data["backend_id"]
        old_backend_id = end_date_request.backend_id
        if new_backend_id != old_backend_id:
            end_date_request.backend_id = new_backend_id
            end_date_request.save(update_fields=["backend_id"])
            logger.info(
                "%s has changed end date change request %s backend_id from %s to %s",
                request.user.full_name,
                end_date_request.uuid.hex,
                old_backend_id,
                new_backend_id,
            )
        return Response(
            {"status": _("Request backend_id has been changed.")},
            status=status.HTTP_200_OK,
        )

    # Not SET_RESOURCE_BACKEND_ID: that permission is provider-scoped
    # everywhere else and this request is consumer-owned. See set_backend_id.
    set_backend_id_permissions = [user_can_approve_resource_end_date_change_request]
    cancel_permissions = [
        _is_change_request_author(
            _("You can only cancel your own resource end date change requests.")
        )
    ]
    set_backend_id_serializer_class = (
        resources_serializers.ResourceEndDateChangeRequestBackendIDSerializer
    )

    @extend_schema(
        request=None,
        responses=orders_serializers.OrderInfoResponseSerializer,
        description="Cancel resource end date change request. Only the creator can cancel.",
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, **kwargs):
        end_date_request: resources_models.ResourceEndDateChangeRequest = (
            self.get_object()
        )
        with transaction.atomic():
            end_date_request = self._lock_pending_request(end_date_request)
            end_date_request.cancel()
        return Response(
            {"detail": _("Resource end date change request has been canceled.")},
            status=status.HTTP_200_OK,
        )

    approve_serializer_class = reject_serializer_class = ReviewCommentSerializer
    approve_validators = reject_validators = cancel_validators = (
        set_backend_id_validators
    ) = [core_validators.StateValidator(ReviewStates.PENDING, state_enum=ReviewStates)]


class ProviderOfferingResourcesMixin:
    """Resources of a provider offering: import from the backend and user access.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    access_declarations = {
        "user_has_resource_access": [OFFERING_SEEN_ACCESS],
    }

    @extend_schema(
        summary="List importable resources",
        description="Returns a paginated list of resources that can be imported for this offering.",
        filters=False,
        request=None,
        responses=resources_serializers.ImportableResourceSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def importable_resources(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        method = plugins.manager.get_importable_resources_backend_method(offering.type)
        if (
            not method
            or not offering.scope
            or not hasattr(offering.scope, "get_backend")
        ):
            raise rf_exceptions.ValidationError(
                "Current offering plugin does not support resource import"
            )

        backend = offering.scope.get_backend()

        try:
            if isinstance(offering.scope, structure_models.BaseResource):
                resources = getattr(backend, method)(offering.scope)
            else:
                resources = getattr(backend, method)()
        except Exception as e:
            resources = []
            logger.error(
                "Listing importable resources of offering %s failed. Error %s",
                offering,
                str(e),
            )

        page = self.paginate_queryset(resources)
        return self.get_paginated_response(page)

    importable_resources_permissions = [
        resources_permissions.user_can_list_importable_resources
    ]

    import_resource_permissions = [
        resources_permissions.user_can_list_importable_resources
    ]

    import_resource_serializer_class = resources_serializers.ImportResourceSerializer

    @extend_schema(
        summary="Import a resource",
        description="Imports a backend resource into the marketplace.",
        request=resources_serializers.ImportResourceSerializer,
        responses=resources_serializers.ResourceSerializer,
    )
    @action(detail=True, methods=["post"])
    def import_resource(self, request, uuid=None):
        import_resource_serializer = self.get_serializer(data=request.data)
        import_resource_serializer.is_valid(raise_exception=True)

        plan = import_resource_serializer.validated_data.get("plan", None)
        project = import_resource_serializer.validated_data["project"]
        backend_id = import_resource_serializer.validated_data["backend_id"]
        additional_details = (
            import_resource_serializer.validated_data.get("additional_details") or {}
        )

        offering: catalog_models.Offering = self.get_object()
        if not plugins.manager.can_import_resource(offering.type):
            raise rf_exceptions.ValidationError(
                "Current offering plugin does not support resource import"
            )
        resources_utils.validate_backend_id(backend_id, offering)

        marketplace_resource = plugins.manager.import_resource(
            offering, plan, project, backend_id, additional_details
        )
        resource_serializer = resources_serializers.ResourceSerializer(
            marketplace_resource, context=self.get_serializer_context()
        )

        return Response(data=resource_serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Check whether a user has an offering account",
        description=(
            "Checks whether a specified user has an offering account on this "
            "offering: a role on a project with a non-terminated resource of "
            "it. Roles held only on a resource or a resource project create no "
            "offering account and are not counted."
        ),
        request=None,
        parameters=[
            OpenApiParameter(
                name="username",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Username of the user to check.",
                required=True,
            ),
        ],
        filters=False,
    )
    @extend_schema(
        responses={
            status.HTTP_200_OK: resources_serializers.UserHasResourceAccessSerializer
        }
    )
    @action(detail=True, methods=["GET"])
    def user_has_resource_access(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        username = request.query_params.get("username")
        if username is None:
            raise rf_exceptions.ValidationError(
                _("Username is missing in query parameters.")
            )

        try:
            user = core_models.User.objects.get(username=username)
        except core_models.User.DoesNotExist:
            error_message = _("The user with username %s does not exist!" % username)
            logger.error(error_message)
            raise rf_exceptions.ValidationError(error_message)

        has_access = resources_utils.is_user_related_to_offering(offering, user)

        return Response(
            {"has_access": has_access},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="List a user's roles on the offering's resources",
        description=(
            "Active roles the user with the given civil number holds on the "
            "offering's non-terminated resources and their resource projects. "
            "Meant for an identity provider that turns them into group claims "
            "at login. Answers only when the offering exposes civil_number to "
            "the provider. Roles that are revoked, expired or switched off, and "
            "roles of deactivated users, are left out. When the offering "
            "enforces terms of service, roles of users who have not accepted "
            "them are left out too, except for staff and support callers, who "
            "bypass that filter. Call it as a dedicated user that is neither "
            "staff nor support and is an offering manager of the listed "
            "offerings. The civil number travels in the query string: mask the "
            "civil_number parameter in reverse proxy access logs."
        ),
        request=None,
        parameters=[
            OpenApiParameter(
                name="civil_number",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Civil number of the user.",
                required=True,
            ),
        ],
        responses={200: resources_serializers.UserResourceRoleSerializer(many=True)},
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def user_resource_roles(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        civil_number = request.query_params.get("civil_number")
        if not civil_number:
            raise rf_exceptions.ValidationError(
                _("civil_number is missing in query parameters.")
            )
        # The caller resolves a person by civil number, so it may only do that
        # for offerings whose provider was granted that attribute.
        if (
            "civil_number"
            not in catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                offering
            )
        ):
            raise rf_exceptions.PermissionDenied(
                _("The offering does not expose civil_number to its provider.")
            )

        # This runs on every login and token refresh, so the person's roles
        # are read first and only the scopes they point at are loaded.
        live_resources = resources_models.Resource.objects.filter(
            offering=offering
        ).exclude(state=resources_models.Resource.States.TERMINATED)
        live_resource_projects = (
            resource_projects_models.ResourceProject.available_objects.filter(
                resource__in=live_resources
            )
        )
        resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
        rp_ct = ContentType.objects.get_for_model(
            resource_projects_models.ResourceProject
        )
        # Only roles that grant access now, as Waldur's own permission checks
        # count them.
        roles = (
            UserRole.objects.filter(
                user__civil_number=civil_number,
                user__is_active=True,
                is_active=True,
                role__is_active=True,
            )
            .filter(Q(expiration_time=None) | Q(expiration_time__gte=timezone.now()))
            .filter(
                Q(content_type=resource_ct, object_id__in=live_resources.values("id"))
                | Q(
                    content_type=rp_ct,
                    object_id__in=live_resource_projects.values("id"),
                )
            )
            .select_related("role")
        )
        roles = list(
            accounts_utils.filter_user_roles_by_offering_consent(
                roles, request.user, offering
            )
        )

        resource_ids = {
            r.object_id for r in roles if r.content_type_id == resource_ct.id
        }
        rp_ids = {r.object_id for r in roles if r.content_type_id == rp_ct.id}
        resources_by_id = (
            {r.id: r for r in live_resources.filter(id__in=resource_ids)}
            if resource_ids
            else {}
        )
        rps_by_id = (
            {
                rp.id: rp
                for rp in live_resource_projects.filter(id__in=rp_ids).select_related(
                    "resource"
                )
            }
            if rp_ids
            else {}
        )

        rows = []
        for user_role in roles:
            if user_role.content_type_id == rp_ct.id:
                rp = rps_by_id.get(user_role.object_id)
                resource = rp.resource if rp else None
                scope_type = "resource_project"
            else:
                rp = None
                resource = resources_by_id.get(user_role.object_id)
                scope_type = "resource"
            if resource is None:
                # The scope went away between the two queries.
                continue
            rows.append(
                {
                    "scope_type": scope_type,
                    "role_name": user_role.role.name,
                    "resource_uuid": resource.uuid.hex,
                    "resource_backend_id": resource.backend_id or "",
                    "resource_project_uuid": rp.uuid.hex if rp else None,
                    "resource_project_backend_id": rp.backend_id if rp else None,
                }
            )
        return Response(
            resources_serializers.UserResourceRoleSerializer(rows, many=True).data
        )

    user_resource_roles_permissions = [catalog_permissions.is_offering_provider]

    @extend_schema(
        summary="Get customers for an offering",
        description="Returns a paginated list of customers who have resources for this offering.",
        responses=resources_provider_consumer_serializers.ProviderOfferingCustomerSerializer(
            many=True
        ),
    )
    @action(detail=True)
    def customers(self, request, uuid):
        offering: catalog_models.Offering = self.get_object()
        active_customers = catalog_utils.get_active_customers(request, self)
        customer_queryset = resources_utils.get_offering_customers(
            offering, active_customers
        )
        serializer_class = (
            resources_provider_consumer_serializers.ProviderOfferingCustomerSerializer
        )
        serializer = serializer_class(
            instance=customer_queryset, many=True, context=self.get_serializer_context()
        )
        page = self.paginate_queryset(serializer.data)
        return self.get_paginated_response(page)

    customers_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS,
                OFFERING_PROVIDER_SOURCES,
            )
        )
    ]

    @extend_schema(
        request=None,
        responses=structure_serializers.ProjectSerializer(many=True),
        filters=False,
        summary="List customer projects for an offering",
        description="Returns a paginated list of projects that have consumed resources of this offering.",
    )
    @action(detail=True, methods=["GET"])
    def list_customer_projects(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        project_ids = (
            resources_models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("project_id", flat=True)
        )
        projects = structure_models.Project.objects.filter(id__in=project_ids)
        projects = structure_serializers.ProjectSerializer.eager_load(projects, request)
        page = self.paginate_queryset(projects)

        serializer = structure_serializers.ProjectSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        responses=structure_serializers.UserSerializer(many=True),
        request=None,
        filters=False,
        summary="List customer users for an offering",
        description="Returns a paginated list of users who have access to resources of this offering.",
    )
    @action(detail=True, methods=["GET"])
    def list_customer_users(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        project_ids = (
            resources_models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("project_id", flat=True)
        )
        ctype = ContentType.objects.get_for_model(structure_models.Project)
        user_ids = get_user_ids(ctype, project_ids)

        # Filter users based on consent if enforcement is enabled globally and offering requires consent
        users = core_models.User.objects.filter(id__in=user_ids)

        if (
            config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
            and offering.has_terms_of_service()
        ):
            users = users.filter(
                offering_consents__offering=offering,
                offering_consents__revocation_date__isnull=True,
            )

        page = self.paginate_queryset(users)
        serializer = structure_serializers.UserSerializer(
            instance=page,
            many=True,
            context={"request": request, "view": self},
        )
        result = self.get_paginated_response(serializer.data)
        # Flush buffered GDPR data access logs as a single bulk INSERT
        entries = getattr(self, "_data_access_log_entries", None)
        if entries:
            bulk_log_user_data_access(entries, request.user, request)
            del self._data_access_log_entries
        return result

    list_customer_projects_permissions = list_customer_users_permissions = [
        structure_permissions.is_owner
    ]

    @extend_schema(
        summary="Check if backend_id is unique",
        description="Checks if the provided backend_id has been used in resources of this offering or all offerings of the same customer. Returns true if unique, false if already used.",
        request=resources_serializers.CheckUniqueBackendIDSerializer,
        responses={200: resources_serializers.CheckUniqueBackendIDResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def check_unique_backend_id(self, request, uuid=None):
        offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        backend_id = serializer.validated_data["backend_id"]
        check_all_offerings = serializer.validated_data.get(
            "check_all_offerings", False
        )
        use_offering_rules = serializer.validated_data.get("use_offering_rules", False)

        if use_offering_rules and backend_id:
            errors = []
            is_valid_format = None

            rules = offering.backend_id_rules or {}

            # Check format if rules are configured
            if rules.get("format", {}).get("regex"):
                try:
                    catalog_utils.validate_backend_id_format(backend_id, offering)
                    is_valid_format = True
                except rf_exceptions.ValidationError as e:
                    is_valid_format = False
                    errors.extend(self._extract_validation_errors(e))

            # Check uniqueness: use offering's scope if configured,
            # otherwise fall back to check_all_offerings toggle
            uniqueness_scope = rules.get("uniqueness", {}).get("scope")
            if uniqueness_scope:
                is_unique = True
                try:
                    resources_utils.validate_backend_id_uniqueness(backend_id, offering)
                except rf_exceptions.ValidationError as e:
                    is_unique = False
                    errors.extend(self._extract_validation_errors(e))
            else:
                if check_all_offerings:
                    resources_query = resources_models.Resource.objects.filter(
                        offering__customer=offering.customer,
                        backend_id=backend_id,
                    )
                else:
                    resources_query = resources_models.Resource.objects.filter(
                        offering=offering, backend_id=backend_id
                    )
                is_unique = not resources_query.exists()

            return Response(
                {
                    "is_unique": is_unique,
                    "is_valid_format": is_valid_format,
                    "errors": errors,
                }
            )

        # Original behavior (use_offering_rules=False)
        if check_all_offerings:
            resources_query = resources_models.Resource.objects.filter(
                offering__customer=offering.customer, backend_id=backend_id
            )
        else:
            resources_query = resources_models.Resource.objects.filter(
                offering=offering, backend_id=backend_id
            )

        # Include all resources regardless of state (including terminated)
        is_unique = not resources_query.exists()

        return Response({"is_unique": is_unique})

    check_unique_backend_id_serializer_class = (
        resources_serializers.CheckUniqueBackendIDSerializer
    )

    # The site agent calls this; its token carries OFFERING.MANAGE_AGENT, not
    # OFFERING.UPDATE.
    check_unique_backend_id_permissions = [
        any_permission(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING,
                ["*", "customer", "customer.serviceprovider"],
            ),
            permission_factory(
                PermissionEnum.MANAGE_OFFERING_AGENT,
                ["*", "customer"],
                binding_on_path=True,
            ),
        )
    ]


class GlobalCategoriesViewSet(views.APIView):
    # get counts what filter_for_service_consumer and filter_queryset_by_user_ip
    # leave. Change the two together.
    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user. It counts the resources the caller may see "
                "as a consumer: " + resources_filters.CONSUMER_ACCESS_VISIBILITY
            )
        ],
    }

    @extend_schema(
        summary="Get resource counts by category",
        description="""
        Returns a dictionary mapping marketplace category UUIDs to the count of active (non-terminated)
        resources the current user has access to within that category. This is primarily used for UI
        dashboards or sidebars to display the number of resources in each category filter.

        The counts can be further filtered by providing a `project_uuid` or `customer_uuid`.
        """,
        parameters=[
            OpenApiParameter(
                name="project_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter counts by resources within a specific project.",
                extensions={"x-waldur-operation-id": "projects_retrieve"},
            ),
            OpenApiParameter(
                name="customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter counts by resources within a specific customer.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
        ],
        responses={200: OpenApiTypes.OBJECT},
        examples=[
            OpenApiExample(
                name="Example of Category Resource Counts",
                summary="A dictionary of category UUIDs and their corresponding resource counts.",
                description="The keys are the UUIDs of the categories (in hex format), and the values are the number of non-terminated resources the user can see in that category.",
                value={
                    "a1b2c3d4e5f678901234567890abcdef": 5,
                    "b2c3d4e5f678901234567890abcdef12": 2,
                    "c3d4e5f678901234567890abcdef1234": 10,
                },
            )
        ],
    )
    def get(self, request):
        # We need to reset ordering to avoid extra GROUP BY created field.
        qs: ResourceQuerySet = resources_models.Resource.objects.all()
        resources = (
            qs.order_by()
            .filter_for_service_consumer(request.user)
            .exclude(state=ResourceStates.TERMINATED)
        )

        project_uuid = request.query_params.get("project_uuid")
        customer_uuid = request.query_params.get("customer_uuid")

        if project_uuid:
            resources = resources.filter(project__uuid=project_uuid)

        if customer_uuid:
            resources = resources.filter(project__customer__uuid=customer_uuid)

        resources = filter_queryset_by_user_ip(resources, request)

        qs = resources.values("offering__category__uuid").annotate(count=Count("*"))
        return Response(
            {row["offering__category__uuid"].hex: row["count"] for row in qs}
        )


@extend_schema_view(
    list=extend_schema(
        summary="List related customers for a service provider",
        description="""
        Returns a paginated list of customers who have consumed resources from a specific service provider.
        This endpoint helps a service provider identify all the organizations that are their clients within the platform.
        The service provider is identified by its own customer UUID.
        """,
        parameters=[
            OpenApiParameter(
                name="customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                required=True,
                description="The UUID of the service provider's customer profile.",
            ),
            OpenApiParameter(
                name="name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter related customers by name (case-insensitive partial match).",
            ),
        ],
    )
)
class RelatedCustomersViewSet(ListAPIView):
    serializer_class = structure_serializers.BasicCustomerSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.NameFilterSet
    queryset = structure_models.Customer.objects.all()  # used by OpenAPI introspector

    # What get_customer and get_queryset allow. Change them together.
    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user, for an organization whose list shows it to "
                "them (404 otherwise). It lists the organizations consuming that "
                "organization's offerings through resources the provider "
                "resource view shows the caller."
            )
        ]
    }

    def get_customer(self):
        if "customer_uuid" not in self.kwargs:
            raise rf_exceptions.ValidationError("Customer UUID is required.")
        customer_uuid = self.kwargs["customer_uuid"]
        if not is_uuid_like(customer_uuid):
            raise rf_exceptions.ValidationError("Customer UUID is invalid.")
        qs = filter_queryset_for_user(
            structure_models.Customer.objects.all(), self.request.user
        )
        return get_object_or_404(qs, uuid=customer_uuid)

    def get_queryset(self):
        customer = self.get_customer()
        qs = resources_models.Resource.objects.all()
        customer_ids = (
            qs.filter_for_service_provider(self.request.user)
            .filter(offering__customer=customer)
            .values_list("project__customer_id", flat=True)
            .distinct()
        )
        return structure_models.Customer.objects.filter(id__in=customer_ids)
