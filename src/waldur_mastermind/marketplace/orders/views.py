import logging
from typing import cast

from django.db import transaction
from django.db.models import (
    Q,
    Subquery,
)
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from django_fsm import TransitionNotAllowed
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import (
    status,
)
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.permissions import (
    has_staff_access,
    has_staff_or_support_read_access,
    has_support_access,
)
from waldur_core.core.serializers import (
    StatusSerializer,
)
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    permission_factory,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace import permissions as marketplace_permissions
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog.options import k8s_sites
from waldur_mastermind.marketplace.catalog.views import (
    ORDER_PROVIDER_SOURCES,
    BaseMarketplaceView,
    ConnectedOfferingDetailsMixin,
    readable_by_support,
)
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    SITE_AGENT_OFFERING,
    SUPPORT_OFFERING,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.managers import (
    ORDERS_VISIBLE_TO_USER,
    filter_orders_for_user,
)
from waldur_mastermind.marketplace.orders import callbacks as orders_callbacks
from waldur_mastermind.marketplace.orders import filters as orders_filters
from waldur_mastermind.marketplace.orders import log as orders_log
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_approval, order_flow_description
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import serializers as orders_serializers
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import limits as resources_limits
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_references
from waldur_mastermind.marketplace.resources.views import (
    CONNECTED_RESOURCE_ACCESS,
    ConnectedResourceDetailsMixin,
)
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

logger = logging.getLogger(__name__)


class OfferingTypeValidator:
    def __init__(self, *valid_types):
        self.valid_types = valid_types

    def __call__(self, order: orders_models.Order):
        if order.offering.type not in self.valid_types:
            raise rf_exceptions.MethodNotAllowed(
                _(
                    "The order's offering with %s type does not support this action"
                    % order.offering.type
                )
            )


def _validate_offering_supports_retry(order: orders_models.Order):
    if not plugins.manager.supports_order_retry(order.offering.type):
        raise rf_exceptions.MethodNotAllowed(
            _("Retry is not supported for offerings of type %s" % order.offering.type)
        )


_RESOURCE_FAILURE_EVENTS = {
    OrderTypes.CREATE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        "Resource {resource_name} creation has failed.",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
        "Resource {resource_name} update has failed.",
    ),
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        "Resource {resource_name} deletion has failed.",
    ),
}


def _emit_resource_failure_event(order, resource):
    event_info = _RESOURCE_FAILURE_EVENTS.get(order.type)
    if event_info:
        event_type, message = event_info
        event_context = {"resource": resource}
        # The reason otherwise lives only on the order, so a resource's activity
        # log read "deletion has failed" and the consumer had to open the order
        # to learn it was, say, a backend refusing to remove a user that still
        # owns buckets. The activity log is where people look first, and unlike
        # the resource's own error_message it keeps one entry per attempt.
        if order.error_message:
            message = f"{message.rstrip('.')}: {{error_message}}"
            event_context["error_message"] = order.error_message
        event_logger.emit(
            message,
            event_type=event_type,
            event_context=event_context,
            scopes=resources_log.get_resource_scopes(resource),
            level="error",
        )


@extend_schema_view(
    list=extend_schema(
        summary="List orders",
        description="Returns a paginated list of orders accessible to the current user. Orders are visible to service consumers (project/customer members with appropriate permissions) and service providers.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an order",
        description="Returns the details of a specific order.",
    ),
    create=extend_schema(
        summary="Create an order",
        description="Creates a new order to provision a resource. The order will be placed in a pending state and may require approval depending on the offering and user permissions.",
        request=orders_serializers.OrderCreateSerializer,
        responses={201: orders_serializers.OrderDetailsSerializer},
        examples=[
            OpenApiExample(
                name="Create a resource from a public offering",
                summary="Example of creating a new resource.",
                value={
                    "offering": "http://testserver/api/marketplace-public-offerings/a1b2c3d4e5f678901234567890abcdef/",
                    "project": "http://testserver/api/projects/b2c3d4e5f678901234567890abcdef12/",
                    "plan": "http://testserver/api/marketplace-public-offerings/a1b2c3d4e5f678901234567890abcdef/plans/c3d4e5f678901234567890abcdef1234/",
                    "attributes": {
                        "name": "My New Virtual Machine",
                        "cores": 2,
                        "ram_gb": 4,
                        "storage_gb": 50,
                    },
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Delete a pending order",
        description="Deletes an order that is still in a pending state (e.g., `pending-consumer` or `pending-provider`). Executing or completed orders cannot be deleted.",
    ),
)
class OrderViewSet(
    FacetsMixin,
    ConnectedResourceDetailsMixin,
    ConnectedOfferingDetailsMixin,
    BaseMarketplaceView,
):
    queryset = orders_serializers.OrderDetailsSerializer.eager_load(
        orders_models.Order.objects.all()
    )
    filter_backends = (DjangoFilterBackend,)
    serializer_class = orders_serializers.OrderDetailsSerializer
    create_serializer_class = orders_serializers.OrderCreateSerializer
    update_serializer_class = orders_serializers.OrderUpdateSerializer
    partial_update_serializer_class = orders_serializers.OrderUpdateSerializer
    filterset_class = orders_filters.OrderFilter
    facet_fields = orders_filters.ORDER_FACETS
    disabled_actions = []

    def get_serializer_class(self):
        if self.action in ["create"]:
            return self.create_serializer_class
        if self.action in ["update"]:
            return self.update_serializer_class
        if self.action in ["partial_update"]:
            return self.partial_update_serializer_class
        if self.action == "approve_by_provider":
            return self.approve_by_provider_serializer_class
        return super().get_serializer_class()

    # Read actions that look the order up as retrieve does.
    access_filtered_actions = ("offering", "resource")

    access_declarations = {
        "dashboard_my_orders": [
            access.owned("The caller's own orders awaiting approval or processing.")
        ],
        "resource": [CONNECTED_RESOURCE_ACCESS],
    }

    @access.shows(ORDERS_VISIBLE_TO_USER)
    def get_queryset(self):
        """
        Orders are available to both service provider and service consumer,
        except an order whose resource network rules hide from the consumer.
        """
        user = self.request.user
        if user.is_staff or user.is_support:
            return self.queryset

        # Use a subquery to find matching order IDs to avoid
        # SELECT DISTINCT across all select_related columns (Fixes PUHURI-PORTALS-ETK)
        # An order is hidden with its resource: the network rules that hide the
        # resource from the consumer resource view hide its orders too (#1001).
        orders = orders_filters.filter_orders_by_resource_visibility(
            filter_orders_for_user(orders_models.Order.objects.all(), user),
            self.request,
        )
        order_ids = Subquery(orders.values("id"))
        return self.queryset.filter(id__in=order_ids)

    @extend_schema(
        summary="List current user's unfinished orders",
        description=(
            "Returns the orders created by the current user that are still "
            "pending approval or being processed, newest first. Scoped to the "
            "requesting user only, so requesters can track their orders even "
            "without list permissions on the project or organization. "
            "Paginated: the exact total is in the X-Result-Count header."
        ),
        responses={200: orders_serializers.DashboardMyOrderSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="dashboard-my-orders")
    def dashboard_my_orders(self, request):
        orders = (
            orders_filters.filter_orders_by_resource_visibility(
                orders_models.Order.objects.filter(
                    created_by=request.user,
                    state__in=OrderStates.PENDING_STATES,
                ),
                request,
            )
            .select_related("offering", "resource", "project", "project__customer")
            .order_by("-created", "id")
        )
        # The queryset is built here rather than taken from get_queryset, so
        # the viewset's filterset is not applied on its own; without this the
        # `query` term the dashboard's search box sends was accepted and
        # ignored, and the box narrowed nothing.
        orders = self.filter_queryset(orders)
        # Paginated rather than sliced to DASHBOARD_LIST_LIMIT: PAGE_SIZE is
        # also 10, so the page the dashboard renders is unchanged, but the
        # client now learns how many orders there really are instead of
        # presenting the first ten as the whole set.
        page = self.paginate_queryset(orders)
        if request.method == "HEAD":
            # Count-only request (the `_count` companion): the X-Result-Count
            # header is set from the paginator, so skip serialising the page.
            return self.get_paginated_response([])
        payload = [
            {
                "uuid": order.uuid,
                "offering_uuid": order.offering.uuid,
                "offering_name": order.offering.name,
                "resource_uuid": order.resource.uuid,
                "resource_name": order.resource.name,
                "project_uuid": order.project.uuid,
                "project_name": order.project.name,
                "customer_uuid": order.project.customer.uuid,
                "customer_name": order.project.customer.name,
                "state": order.get_state_display(),
                "type": order.get_type_display().lower(),
                "created": order.created,
            }
            for order in page
        ]
        serializer = orders_serializers.DashboardMyOrderSerializer(payload, many=True)
        return self.get_paginated_response(serializer.data)

    approve_by_consumer_validators = [
        structure_utils.check_customer_blocked_or_archived,
        structure_utils.check_project_end_date,
        core_validators.StateValidator(
            OrderStates.PENDING_CONSUMER, state_enum=OrderStates
        ),
    ]

    @access.describes(
        access.custom(
            "Staff and support. Otherwise who holds "
            f"{PermissionEnum.CREATE_ORDER.value} on the order's project, its "
            "organization or site-wide and, for an offering restricted to "
            "designated roles, holds one of them in the project or its "
            "organization."
        )
    )
    @staticmethod
    def check_create_permissions(request, view, obj=None):
        if has_support_access(request):
            return
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.validated_data.get("project")
        offering = serializer.validated_data.get("offering")
        if project and offering:
            orders_permissions.check_offering_restriction(request, project, offering)
        if project and marketplace_permissions.has_project_permission(
            request, PermissionEnum.CREATE_ORDER, project
        ):
            return
        raise rf_exceptions.PermissionDenied()

    create_permissions = [check_create_permissions]

    approve_by_consumer_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ["project", "project.customer"],
        )
    ]

    update_permissions = partial_update_permissions = approve_by_consumer_permissions
    update_validators = partial_update_validators = approve_by_consumer_validators

    def list(self, request, *args, **kwargs):
        site_agent_utils.refresh_integration_agent_status(
            request, site_agent_models.IntegrationStatus.AgentTypes.ORDER_PROCESSING
        )
        site_agent_utils.refresh_integration_agent_status(
            request, site_agent_models.IntegrationStatus.AgentTypes.EVENT_PROCESSING
        )
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        # RetrieveModelMixin.retrieve, keeping the object for its offering
        # rather than looking it up a second time.
        order = self.get_object()
        if site_agent_utils.is_site_agent_request(request):
            for agent_type in (
                site_agent_models.IntegrationStatus.AgentTypes.ORDER_PROCESSING,
                site_agent_models.IntegrationStatus.AgentTypes.EVENT_PROCESSING,
            ):
                site_agent_utils.refresh_integration_agent_status(
                    request, agent_type, offering=order.offering
                )
        return Response(self.get_serializer(order).data)

    @extend_schema(
        summary="Approve an order (consumer)",
        description="Approves a pending order from the consumer's side (e.g., project manager, customer owner). This transitions the order to the next state, which could be pending provider approval or executing.",
        request=None,
        responses=orders_serializers.OrderInfoResponseSerializer,
    )
    @action(detail=True, methods=["post"])
    def approve_by_consumer(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        if (
            order.type != OrderTypes.TERMINATE
            and order.offering.plugin_options.get("require_purchase_order_upload")
            and not order.attachment
        ):
            raise rf_exceptions.ValidationError(
                _("Purchase order is required for approval.")
            )

        with transaction.atomic():
            order = (
                orders_models.Order.objects.select_for_update(of=("self",))
                .select_related("project", "offering", "plan")
                .get(pk=order.pk)
            )
            if order.state != OrderStates.PENDING_CONSUMER:
                raise rf_exceptions.ValidationError(
                    _("Order is not pending consumer review.")
                )
            order.review_by_consumer(request.user)
            outcome = order_approval.transition_order_from_consumer_approval(
                order, request.user
            )

        messages = {
            "pending_project": "Order is pending project activation.",
            "pending_provider": "Order is pending provider approval.",
            "pending_start_date": "Order is pending start date.",
            "executing": "Order has been approved and is being processed.",
        }
        response_serializer = orders_serializers.OrderInfoResponseSerializer(
            {"detail": messages[outcome]}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    approve_by_provider_validators = [
        structure_utils.check_customer_blocked_or_archived,
        core_validators.StateValidator(
            OrderStates.PENDING_PROVIDER, state_enum=OrderStates
        ),
    ]

    # A site agent runs as OFFERING.MANAGER (offering-scoped role), and every
    # order of a site-agent offering waits for provider approval, so accept the
    # offering scope alongside the owning customer and its ServiceProvider.
    # This applies to every offering type: OFFERING.MANAGER already carried
    # ORDER.APPROVE, so any offering manager may review provider orders through
    # the API. Homeport does not surface this to offering managers yet:
    # filter_can_approve_as_provider matches organization and ServiceProvider
    # roles only.
    approve_by_provider_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]
    approve_by_provider_serializer_class = (
        orders_serializers.OrderApproveByProviderSerializer
    )

    @extend_schema(
        summary="Approve an order (provider)",
        description="Approves a pending order from the provider's side. This typically transitions the order to the executing state.",
        responses={
            200: orders_serializers.OrderInfoResponseSerializer,
            409: OpenApiResponse(
                description="Order is no longer pending provider review."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def approve_by_provider(self, request, uuid=None):
        order = self._lock_order_pending_provider()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attributes = serializer.validated_data.get("attributes")
        if order.type == OrderTypes.CREATE:
            # Whatever path stored the order's cluster, it reaches the
            # provider only once checked against the order's project.
            k8s_sites.check_k8s_clusters(
                (order.offering.options or {}).get("options"),
                {**(order.attributes or {}), **(attributes or {})},
                order.project,
                # Requirements the provider set since the order was placed do
                # not hold it back; whose VPCs and flavors it uses still does.
                enforce_limits=False,
            )
            # The resources the order refers to must still be there, in a
            # state the input accepts; a value no check described yet (an
            # imported order) is stored described.
            options = (order.offering.options or {}).get("options")
            checked = option_references.check_resource_references(
                options,
                {**(order.attributes or {}), **(attributes or {})},
                order.project,
                provider=order.offering.customer,
            )
            described = {
                name: checked[name]
                for name in option_references.get_resource_reference_options(options)
                if name in checked
                and checked[name] != (order.attributes or {}).get(name)
            }
            if described:
                attributes = {**(attributes or {}), **described}
        if attributes:
            order.attributes.update(
                orders_utils.keep_renewal_order_attributes(order, attributes)
            )
            update_fields = ["attributes"]
            if order.type == OrderTypes.CREATE:
                # The provider may have changed an input that limits are
                # derived from; the limits, and so the price, follow it.
                limits = catalog_limits.apply_derived_limits(
                    order.limits or {},
                    order.offering,
                    order.attributes,
                    plan=order.plan,
                )
                if limits != (order.limits or {}):
                    resources_limits.validate_limits(
                        limits, order.offering, is_creation=True, plan=order.plan
                    )
                    order.limits = limits
                    order.init_cost()
                    update_fields += ["limits", "cost"]
                # The resource took its options and attributes from the order
                # when it was placed; they follow the provider's change.
                orders_utils.copy_order_options_to_resource(order)
                orders_utils.copy_order_attributes_to_resource(order)
            elif (
                order.type == OrderTypes.UPDATE
                and "old_limits" in order.attributes
                and order.attributes.get("new_options")
                and order.resource
            ):
                # The same for a changed formula input on an existing resource.
                limits = resources_limits.validate_limits(
                    order.limits or {},
                    order.offering,
                    order.resource,
                    plan=order.plan,
                    attributes=catalog_limits.derived_limit_inputs(
                        order.resource, order.attributes["new_options"]
                    ),
                    fallback=order.resource.limits,
                )
                if limits != (order.limits or {}):
                    order.limits = limits
                    order.init_cost()
                    update_fields += ["limits", "cost", "old_cost"]
            order.save(update_fields=update_fields)
        order.review_by_provider(request.user)

        # After provider approval, check for the order's own start_date
        if (
            orders_utils.next_order_state(order, provider_reviewed=True)
            == OrderStates.PENDING_START_DATE
        ):
            order.state = OrderStates.PENDING_START_DATE
            order.save(update_fields=["state"])
            logger.info(
                "Order %s (%s) is pending start date %s after provider approval.",
                order,
                order.id,
                order.start_date,
            )
            response_serializer = orders_serializers.OrderInfoResponseSerializer(
                {"detail": "Order is pending start date."}
            )
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        order.set_state_executing()
        order.save(update_fields=["state"])
        logger.info(
            "Processing order %s (%s) after provider approval, resource %s",
            order,
            order.id,
            order.resource,
        )
        orders_tasks.process_order_on_commit(order, request.user)
        response_serializer = orders_serializers.OrderInfoResponseSerializer(
            {"detail": "Order has been approved and is being processed."}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    def _lock_order_pending_provider(self) -> orders_models.Order:
        """Lock the order row and re-check its state.

        The state validator runs before the row is locked, so a person and a
        polling site agent reviewing at the same moment could both pass it and
        approve (or approve and reject) the same order.

        The callers' @transaction.atomic is only a savepoint by default:
        ActionsViewSet.dispatch already runs in a transaction while
        WALDUR_CORE.USE_ATOMIC_TRANSACTION is True. It keeps the row lock
        meaningful when an operator turns that setting off.
        """
        order = self.get_object()
        order = orders_models.Order.objects.select_for_update().get(pk=order.pk)
        if order.state != OrderStates.PENDING_PROVIDER:
            raise IncorrectStateException(
                _("Order is no longer pending provider review.")
            )
        return order

    def _check_provider_consumer_messaging_enabled(order):
        if not order.offering.plugin_options.get("enable_provider_consumer_messaging"):
            raise IncorrectStateException(
                _("Provider-consumer messaging is not enabled for this offering.")
            )

    set_provider_info_validators = [
        structure_utils.check_customer_blocked_or_archived,
        core_validators.StateValidator(
            OrderStates.PENDING_PROVIDER, state_enum=OrderStates
        ),
        _check_provider_consumer_messaging_enabled,
    ]

    # Whoever may approve a pending order may also message the consumer about
    # it, so follow approve_by_provider's offering scope.
    set_provider_info_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]
    set_provider_info_serializer_class = orders_serializers.OrderProviderInfoSerializer

    @extend_schema(
        summary="Set provider info on order",
        description="Allows a service provider to send a message with an optional URL and file attachment to the consumer on a pending order.",
        responses=orders_serializers.OrderInfoResponseSerializer,
    )
    @action(detail=True, methods=["post"])
    def set_provider_info(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        update_fields = []
        for field in (
            "provider_message",
            "provider_message_url",
            "provider_message_attachment",
        ):
            if field in serializer.validated_data:
                value = serializer.validated_data[field]
                if (
                    field == "provider_message_attachment"
                    and order.provider_message_attachment
                ):
                    order.provider_message_attachment.delete(save=False)
                setattr(order, field, value)
                update_fields.append(field)

        if update_fields:
            order.save(update_fields=update_fields)

        transaction.on_commit(
            lambda: orders_tasks.notify_consumer_about_provider_info.delay(
                order.uuid.hex
            )
        )

        response_serializer = orders_serializers.OrderInfoResponseSerializer(
            {"detail": "Provider info has been saved."}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    set_consumer_info_validators = [
        structure_utils.check_customer_blocked_or_archived,
        core_validators.StateValidator(
            OrderStates.PENDING_PROVIDER, state_enum=OrderStates
        ),
        _check_provider_consumer_messaging_enabled,
    ]

    set_consumer_info_permissions = [
        permission_factory(
            PermissionEnum.SET_CONSUMER_ORDER_INFO,
            ["project", "project.customer"],
        )
    ]
    set_consumer_info_serializer_class = orders_serializers.OrderConsumerInfoSerializer

    @extend_schema(
        summary="Set consumer info on order",
        description="Allows a consumer to respond to a provider's message with an optional message and file attachment on a pending order.",
        responses=orders_serializers.OrderInfoResponseSerializer,
    )
    @action(detail=True, methods=["post"])
    def set_consumer_info(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        update_fields = []
        for field in ("consumer_message", "consumer_message_attachment"):
            if field in serializer.validated_data:
                value = serializer.validated_data[field]
                if (
                    field == "consumer_message_attachment"
                    and order.consumer_message_attachment
                ):
                    order.consumer_message_attachment.delete(save=False)
                setattr(order, field, value)
                update_fields.append(field)

        if update_fields:
            order.save(update_fields=update_fields)

        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_consumer_info.delay(
                order.uuid.hex
            )
        )

        response_serializer = orders_serializers.OrderInfoResponseSerializer(
            {"detail": "Consumer info has been saved."}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    reject_by_consumer_validators = [
        structure_utils.check_customer_blocked_or_archived,
        core_validators.StateValidator(
            OrderStates.PENDING_CONSUMER, state_enum=OrderStates
        ),
    ]

    reject_by_consumer_permissions = [
        orders_permissions.user_can_reject_order_as_consumer
    ]

    reject_by_consumer_serializer_class = orders_serializers.OrderErrorDetailsSerializer

    @extend_schema(
        summary="Reject an order (consumer)",
        description="Rejects a pending order from the consumer's side. This moves the order to the 'rejected' state.",
        request=orders_serializers.OrderErrorDetailsSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def reject_by_consumer(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if orders_permissions.order_should_not_be_reviewed_by_consumer(order):
            raise rf_exceptions.ValidationError(
                "Review of order by consumer is not required."
            )
        if order.consumer_reviewed_by:
            raise rf_exceptions.ValidationError(
                "Order is already reviewed by consumer."
            )
        order.error_message = serializer.validated_data.get("error_message", "")
        order.error_traceback = serializer.validated_data.get("error_traceback", "")
        order.consumer_rejection_comment = serializer.validated_data.get(
            "consumer_rejection_comment", ""
        )
        order.review_by_consumer(request.user)
        order.reject()
        order.save()
        return Response(status=status.HTTP_200_OK)

    reject_by_provider_validators = [
        structure_utils.check_customer_blocked_or_archived,
        core_validators.StateValidator(
            OrderStates.PENDING_PROVIDER, state_enum=OrderStates
        ),
    ]

    reject_by_provider_permissions = [
        permission_factory(
            PermissionEnum.REJECT_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    reject_by_provider_serializer_class = (
        orders_serializers.OrderProviderRejectionSerializer
    )

    @extend_schema(
        summary="Reject an order (provider)",
        description="Rejects a pending order from the provider's side. This moves the order to the 'rejected' state.",
        request=orders_serializers.OrderProviderRejectionSerializer,
        responses={
            200: None,
            409: OpenApiResponse(
                description="Order is no longer pending provider review."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def reject_by_provider(self, request, uuid=None):
        order = self._lock_order_pending_provider()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order.provider_rejection_comment = serializer.validated_data.get(
            "provider_rejection_comment", ""
        )
        order.review_by_provider(request.user)
        order.reject()
        order.save()
        return Response(status=status.HTTP_200_OK)

    cancel_permissions = [
        permission_factory(
            PermissionEnum.CANCEL_ORDER,
            ["project", "project.customer"],
        )
    ]

    cancel_validators = [
        core_validators.StateValidator(
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.PENDING_START_DATE,
            OrderStates.EXECUTING,
            state_enum=OrderStates,
        ),
        OfferingTypeValidator(BASIC_OFFERING, SUPPORT_OFFERING),
    ]

    @extend_schema(
        summary="Cancel an order",
        description="Cancels an order. This is typically only possible for certain offering types (e.g., basic support) and in specific states (pending or executing).",
        request=None,
        responses={202: None},
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        order.cancel()
        order.save(update_fields=["state"])
        return Response(status=status.HTTP_202_ACCEPTED)

    set_state_executing_validators = [
        core_validators.StateValidator(
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.ERRED,
            state_enum=OrderStates,
        ),
        OfferingTypeValidator(SITE_AGENT_OFFERING),
    ]

    set_state_executing_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Set order state to executing (agent)",
        description="Used by external agents (e.g., site agent) to manually transition the order state to 'executing'. This is only applicable for specific offering types.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_state_executing(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        order.set_state_executing()
        order.save(update_fields=["state"])
        return Response(status=status.HTTP_200_OK)

    set_state_done_validators = [
        core_validators.StateValidator(
            OrderStates.EXECUTING,
            state_enum=OrderStates,
        ),
        OfferingTypeValidator(SITE_AGENT_OFFERING, BASIC_OFFERING, SUPPORT_OFFERING),
    ]

    set_state_done_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Set order state to done (agent)",
        description="Used by external agents (e.g., site agent) to manually transition the order state to 'done'. This is only applicable for specific offering types.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_state_done(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        # Lock the resource so no concurrent write lands between completing the
        # order and moving the resource. The block is only a savepoint by
        # default: ActionsViewSet.dispatch already runs in a transaction while
        # WALDUR_CORE.USE_ATOMIC_TRANSACTION is True. It keeps the two steps one
        # commit, and the lock meaningful, when an operator turns that off.
        with transaction.atomic():
            if order.resource_id:
                order.resource = (
                    resources_models.Resource.objects.select_for_update().get(
                        pk=order.resource_id
                    )
                )
            orders_callbacks.sync_order_state(order, OrderStates.DONE)
        return Response(status=status.HTTP_200_OK)

    set_state_erred_validators = [
        OfferingTypeValidator(SITE_AGENT_OFFERING),
    ]

    set_state_erred_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Set order state to erred (agent)",
        description="Used by external agents to report a failure during order processing. An error message and traceback can be provided. Only an unfinished order (pending or executing) can be marked as erred.",
        request=orders_serializers.OrderErrorDetailsSerializer,
        responses={
            200: None,
            409: OpenApiResponse(
                description="Order is already finished (done, erred, canceled or rejected)."
            ),
        },
        examples=[
            OpenApiExample(
                "Report an error",
                value={
                    "error_message": "Failed to connect to the backend.",
                    "error_traceback": "Traceback(...)",
                },
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def set_state_erred(self, request, uuid=None):
        order: orders_models.Order = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            # Lock and re-check: Order.set_state_erred accepts any source state,
            # so a late or racing report would otherwise reopen a finished order
            # and move its resource as if the order had just failed.
            order = orders_models.Order.objects.select_for_update().get(pk=order.pk)
            if order.state not in OrderStates.PENDING_STATES:
                raise IncorrectStateException(
                    _("Order is already finished and cannot be marked as erred.")
                )
            order.set_state_erred()
            # Both fields are optional; an omitted one is stored empty.
            order.error_message = serializer.validated_data.get("error_message", "")
            order.error_traceback = serializer.validated_data.get("error_traceback", "")
            order.save(update_fields=["state", "error_message", "error_traceback"])

            resource = order.resource
            if resource:
                resource = resources_models.Resource.objects.select_for_update().get(
                    pk=resource.pk
                )
                if order.type == OrderTypes.TERMINATE:
                    # A resource terminated by another path stays terminated:
                    # one failed attempt to remove it must not bring it back.
                    if resource.state not in (
                        ResourceStates.OK,
                        ResourceStates.TERMINATED,
                    ):
                        resource.set_state_ok()
                        resource.save(update_fields=["state"])
                else:
                    # update_resource_state_on_order_rejection_error_or_cancellation
                    # already ran as a side effect of order.save() above and may have
                    # resolved a failed Create order to Terminated (when the resource
                    # never got a backend_id, i.e. nothing was ever provisioned).
                    # Don't clobber that decision back to Erred.
                    if resource.state not in (
                        ResourceStates.ERRED,
                        ResourceStates.TERMINATED,
                    ):
                        resource.set_state_erred()
                        resource.save(update_fields=["state"])

                _emit_resource_failure_event(order, resource)

        return Response(status=status.HTTP_200_OK)

    set_state_erred_serializer_class = orders_serializers.OrderErrorDetailsSerializer

    retry_validators = [
        core_validators.StateValidator(OrderStates.ERRED, state_enum=OrderStates),
        _validate_offering_supports_retry,
    ]

    retry_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Retry an erred order",
        description="Resets an erred order and its resource back to an active state so that the order can be reprocessed.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def retry(self, request, uuid=None):
        order: orders_models.Order = self.get_object()

        with transaction.atomic():
            order = orders_models.Order.objects.select_for_update().get(pk=order.pk)

            if order.state != OrderStates.ERRED:
                raise rf_exceptions.ValidationError(
                    _("Order must be in erred state to retry.")
                )

            resource = order.resource
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )

            try:
                if order.type == OrderTypes.CREATE:
                    resource.set_state_creating()
                elif order.type == OrderTypes.UPDATE:
                    resource.set_state_updating()
                elif order.type == OrderTypes.TERMINATE:
                    resource.set_state_terminating()
                else:
                    raise rf_exceptions.ValidationError(
                        _("Retry is not supported for %(type)s orders.")
                        % {"type": order.get_type_display()}
                    )
            except TransitionNotAllowed:
                raise rf_exceptions.ValidationError(
                    _(
                        "Cannot retry: resource state %(state)s does not allow transition."
                    )
                    % {"state": resource.get_state_display()}
                )

            resource.error_message = ""
            resource.error_traceback = ""
            resource.save(update_fields=["state", "error_message", "error_traceback"])

            order.set_state_executing()
            order.error_message = ""
            order.error_traceback = ""
            order.completed_at = None
            order.save(
                update_fields=[
                    "state",
                    "error_message",
                    "error_traceback",
                    "completed_at",
                ]
            )

        orders_tasks.process_order_on_commit(order, request.user)

        return Response(status=status.HTTP_200_OK)

    destroy_permissions = [
        permission_factory(
            PermissionEnum.DESTROY_ORDER,
            ["project", "project.customer"],
        )
    ]

    destroy_validators = [
        core_validators.StateValidator(
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            state_enum=OrderStates,
        ),
        structure_utils.check_customer_blocked_or_archived,
    ]

    unlink_permissions = [structure_permissions.is_staff]

    @extend_schema(
        summary="Unlink an order (staff only)",
        description="Forcefully deletes an order from the database without affecting the backend resource. This is a staff-only administrative action used to clean up stuck or invalid orders.",
        request=None,
        responses={204: None, 403: None},
    )
    @action(detail=True, methods=["post"])
    def unlink(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        logger.info("Starting unlink for order %s", order.uuid)
        event_logger.emit(
            "Order {order_uuid} for resource {resource_name} has been unlinked. Type: {type}",
            event_type=EventType.MARKETPLACE_ORDER_UNLINKED,
            event_context={
                "order": order,
                "type": order.get_type_display(),
                "resource_name": order.resource.name,
            },
            scopes=orders_log.get_order_scopes(order),
        )
        try:
            order.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            logger.error(
                "Error unlinking the order. Error: %s",
                str(e),
            )

    @extend_schema(
        summary="Update order attachment",
        description="Allows uploading or replacing a file attachment (e.g., a purchase order) for a pending order.",
        request=orders_serializers.OrderAttachmentSerializer,
        responses={200: orders_serializers.OrderAttachmentSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
    )
    def update_attachment(self, request, uuid=None):
        order: orders_models.Order = self.get_object()
        serializer = self.get_serializer(order, data=request.data)
        serializer.is_valid(raise_exception=True)

        # If an old file exists, delete it before saving the new one
        if order.attachment:
            order.attachment.delete(save=False)

        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete order attachment",
        description="Allows deleting an attachment from a pending order.",
        request=None,
        responses={204: None},
    )
    @action(
        detail=True,
        methods=["POST"],
    )
    def delete_attachment(self, request, uuid=None):
        order: orders_models.Order = self.get_object()

        if not order.attachment:
            return Response(status=status.HTTP_404_NOT_FOUND)

        order.attachment.delete(save=False)  # Delete file from storage
        order.attachment = None
        order.save(update_fields=["attachment"])

        return Response(status=status.HTTP_204_NO_CONTENT)

    update_attachment_serializer_class = orders_serializers.OrderAttachmentSerializer

    attachment_validators = [
        core_validators.StateValidator(
            OrderStates.PENDING_PROJECT,
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            state_enum=OrderStates,
        ),
    ]

    update_attachment_validators = attachment_validators
    delete_attachment_validators = attachment_validators

    # The attachment is the purchase order approve_by_consumer may require, so
    # only those who may place the order change it: seeing the order is not
    # enough (read-only roles and the provider side see it too).
    attachment_permissions = [
        permission_factory(
            PermissionEnum.CREATE_ORDER,
            ["project", "project.customer"],
        )
    ]

    update_attachment_permissions = attachment_permissions
    delete_attachment_permissions = attachment_permissions

    @extend_schema(
        summary="Set order backend ID",
        description="Allows a service provider or staff to set or update the backend ID associated with an order. This is useful for linking the order to an external system's identifier.",
        request=orders_serializers.OrderBackendIDSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
        examples=[
            OpenApiExample(
                "Success",
                value={"status": "Order backend_id has been changed."},
                response_only=True,
            )
        ],
    )
    @action(detail=True, methods=["POST"])
    def set_backend_id(self, request, uuid=None):
        order = cast(orders_models.Order, self.get_object())
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_backend_id = serializer.validated_data["backend_id"]
        old_backend_id = order.backend_id
        if new_backend_id != old_backend_id:
            order.backend_id = serializer.validated_data["backend_id"]
            order.save(update_fields=["backend_id"])
            logger.info(
                "%s has changed order %s backend_id from %s to %s",
                request.user.full_name,
                order.uuid.hex,
                old_backend_id,
                new_backend_id,
            )

            return Response(
                {"status": _("Order backend_id has been changed.")},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"status": _("Order backend_id is not changed.")},
                status=status.HTTP_200_OK,
            )

    set_backend_id_permissions = [
        permission_factory(
            PermissionEnum.SET_RESOURCE_BACKEND_ID,
            ORDER_PROVIDER_SOURCES,
            binding_on_path=True,
        )
    ]

    set_backend_id_serializer_class = orders_serializers.OrderBackendIDSerializer

    set_backend_id_validators = [
        structure_utils.check_customer_blocked_or_archived,
    ]


class ProjectOrderAutoApprovalViewSet(core_views.ActionsViewSet):
    """Per-project auto-approval rule for marketplace orders.

    Owners and project managers with APPROVE_ORDER on the project (or its
    customer) may CRUD the rule; staff users may also CRUD even when they
    do not hold APPROVE_ORDER on the scope.
    """

    queryset = orders_models.ProjectOrderAutoApproval.objects.select_related(
        "project", "project__customer", "created_by", "modified_by"
    ).order_by("-created")
    serializer_class = orders_serializers.ProjectOrderAutoApprovalSerializer
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = orders_filters.ProjectOrderAutoApprovalFilter
    lookup_field = "uuid"

    # The project named in the request, as update and destroy check the rule's.
    @access.describes(
        access.permission(PermissionEnum.APPROVE_ORDER, ["project", "project.customer"])
    )
    @staticmethod
    def check_create_permissions(request, view, obj=None):
        # Staff alone are exempt, as on update: global support only reads.
        if has_staff_access(request):
            return
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.validated_data.get("project")
        if project is None:
            raise rf_exceptions.PermissionDenied()
        if has_permission(
            request, PermissionEnum.APPROVE_ORDER, project
        ) or has_permission(request, PermissionEnum.APPROVE_ORDER, project.customer):
            return
        raise rf_exceptions.PermissionDenied()

    create_permissions = [check_create_permissions]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.APPROVE_ORDER, ["project", "project.customer"]
        )
    ]


class CustomerOrderAutoApprovalViewSet(core_views.ActionsViewSet):
    """An organization's auto-approval rule for marketplace orders.

    It applies to each of the organization's projects that has no rule of its
    own. Those with APPROVE_ORDER on the organization, and staff, may change
    it; anyone with a role in the organization or one of its projects may read
    it, as the order form tells them whether an order will be auto-approved.
    """

    queryset = orders_models.CustomerOrderAutoApproval.objects.select_related(
        "customer", "created_by", "modified_by"
    ).order_by("-created")
    serializer_class = orders_serializers.CustomerOrderAutoApprovalSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = orders_filters.CustomerOrderAutoApprovalFilter
    lookup_field = "uuid"

    @access.shows(
        "Staff and support see every rule, a personal access token only with "
        "the matching scope; anyone else sees the rules of the organizations "
        "they hold a role in, directly or through one of its projects."
    )
    def get_queryset(self):
        queryset = super().get_queryset()
        if has_staff_or_support_read_access(self.request):
            return queryset
        user = self.request.user
        return queryset.filter(
            Q(customer__in=get_connected_customers(user))
            | Q(customer__projects__in=get_connected_projects(user))
        ).distinct()

    # The organization named in the request, as update and destroy check the
    # rule's.
    @access.describes(access.permission(PermissionEnum.APPROVE_ORDER, ["customer"]))
    @staticmethod
    def check_create_permissions(request, view, obj=None):
        # Staff alone are exempt, as on update: global support only reads.
        if has_staff_access(request):
            return
        # Only the organization is resolved here, not the whole request: the
        # serializer's checks (a rule already exists, the organization is
        # blocked) would otherwise answer someone who may not see either.
        try:
            customer = (
                view.get_serializer()
                .fields["customer"]
                .to_internal_value(request.data.get("customer"))
            )
        except rf_exceptions.ValidationError:
            raise rf_exceptions.PermissionDenied()
        if has_permission(request, PermissionEnum.APPROVE_ORDER, customer):
            return
        raise rf_exceptions.PermissionDenied()

    create_permissions = [check_create_permissions]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.APPROVE_ORDER, ["customer"])
    ]


class ProviderOfferingOrdersMixin:
    """Orders placed for a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="List orders for an offering",
        description="Returns a paginated list of orders associated with a specific offering.",
        responses=orders_serializers.OrderDetailsSerializer(many=True),
        filters=True,
    )
    @action(detail=True, methods=["get"], filter_backends=[])
    def orders(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        queryset = orders_models.Order.objects.filter(offering=offering)
        filterset = orders_filters.OrderFilter(request.query_params, queryset=queryset)
        queryset = filterset.qs
        # Paginate queryset
        page = self.paginate_queryset(queryset)
        serializer = orders_serializers.OrderDetailsSerializer(
            page, many=True, context=self.get_serializer_context()
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Retrieve a specific order for an offering",
        description="Returns details of a specific order associated with an offering.",
        responses=orders_serializers.OrderDetailsSerializer,
    )
    def order_detail(self, request, uuid=None, order_uuid=None):
        offering: catalog_models.Offering = self.get_object()
        try:
            order = orders_models.Order.objects.get(offering=offering, uuid=order_uuid)
        except orders_models.Order.DoesNotExist:
            error_message = _("The order with uuid %s does not exist!" % order_uuid)
            logger.error(error_message)
            return Response(status=status.HTTP_404_NOT_FOUND)
        serializer = orders_serializers.OrderDetailsSerializer(
            order, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    @extend_schema(
        summary="Describe how orders for the offering move from placement to done",
        description="For one kind of order and one kind of orderer: the steps an "
        "order goes through, who acts at each, the rules that decide whether a "
        "review step runs and the settings each rule reads. Review steps are "
        "decided by the same rules that route real orders. A fact that depends on "
        "the order, such as an attached purchase order, is drawn as a branch. "
        "With `with_stats`, how many of the offering's orders are in each state "
        "and how long each step has taken.",
        parameters=[orders_serializers.OrderFlowQuerySerializer],
        responses={200: orders_serializers.OrderFlowDescriptionSerializer},
    )
    @action(detail=True, methods=["get"])
    def order_flow_description(self, request, uuid=None):
        offering = self.get_object()
        query = orders_serializers.OrderFlowQuerySerializer(
            data=request.query_params, context={"offering": offering}
        )
        query.is_valid(raise_exception=True)
        description = order_flow_description.describe(
            offering,
            order_kind=query.validated_data["order_kind"],
            orderer_kind=query.validated_data["orderer"],
            role=query.validated_data.get("role"),
            with_stats=query.validated_data["with_stats"],
        )
        return Response(
            orders_serializers.OrderFlowDescriptionSerializer(description).data
        )

    order_flow_description_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING_INTEGRATION,
                catalog_permissions.OFFERING_ADMIN_SOURCES,
            )
        )
    ]
