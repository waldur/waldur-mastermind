import logging

from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import (
    OpenApiExample,
    extend_schema,
    extend_schema_view,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import (
    status,
)
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.serializers import (
    StatusSerializer,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.marketplace import (
    models,
)
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.site_agent import filters as site_agent_filters
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

logger = logging.getLogger(__name__)


@extend_schema_view(
    list=extend_schema(
        summary="List integration statuses",
        description="Returns a paginated list of integration statuses for offerings. This is used to monitor the connectivity and health of backend agents (e.g., site agents) associated with offerings.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an integration status",
        description="Returns the details of a specific integration status, including the agent type, status, and last request timestamp.",
    ),
)
class IntegrationStatusViewSet(core_views.ReadOnlyActionsViewSet):
    """
    Provides read-only access to the integration status of backend agents for offerings.

    This viewset is used by service providers to monitor the health of their integrations.
    Each record represents the status of a specific agent (e.g., for order processing,
    usage reporting) for a particular offering. The status is automatically updated when
    the agent communicates with the marketplace API.
    """

    lookup_field = "uuid"
    queryset = models.IntegrationStatus.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = site_agent_filters.IntegrationStatusFilter
    serializer_class = site_agent_serializers.IntegrationStatusDetailsSerializer

    @access.shows(
        "Statuses of offerings where the caller holds "
        f"{PermissionEnum.UPDATE_OFFERING.value} on the offering, its "
        "organization or its service provider. Staff and support see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs

        # `filter_for_user` already covers offerings reachable through a customer,
        # project or direct offering role; narrow those to the ones the caller may
        # actually administer.
        offerings = [
            offering
            for offering in models.Offering.objects.all().filter_for_user(user)
            if catalog_utils.can_update_offering_in_any_scope(self.request, offering)
        ]
        return qs.filter(offering__in=offerings)


@extend_schema_view(
    list=extend_schema(
        summary="List backend resources",
        description="Returns a paginated list of backend resources that are available for import. This endpoint is typically used by site agents to see which resources they have reported.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a backend resource",
        description="Returns the details of a specific backend resource.",
    ),
    create=extend_schema(
        summary="Create a backend resource",
        description="Creates a new backend resource record. This is typically done by a site agent to report a resource that is available for import into the marketplace.",
        examples=[
            OpenApiExample(
                "Create a backend resource",
                summary="Example of creating a backend resource for a specific offering and project.",
                value={
                    "name": "my-backend-vm-123",
                    "project": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "offering": "b2c3d4e5-f678-9012-3456-7890abcdef12",
                    "backend_id": "vm-backend-uuid-5678",
                    "backend_metadata": {
                        "cpu_cores": 4,
                        "ram_gb": 8,
                        "storage_gb": 100,
                    },
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Delete a backend resource",
        description="Deletes a backend resource record. This is typically done when the resource is no longer available for import.",
    ),
)
class BackendResourceViewSet(core_views.ActionsViewSet):
    """
    Manage backend resources that are candidates for import into the marketplace.

    This viewset provides endpoints for site agents and administrators to manage the lifecycle
    of backend resources before they are imported as marketplace resources. It allows for the
    creation, listing, and deletion of these pre-import records. The `import_resource` action
    is a staff-only operation to convert a backend resource into a full marketplace resource.
    """

    lookup_field = "uuid"
    queryset = models.BackendResource.objects.all().order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = site_agent_filters.BackendResourceFilter
    serializer_class = site_agent_serializers.BackendResourceSerializer
    disabled_actions = ["update", "partial_update"]
    import_resource_serializer_class = (
        site_agent_serializers.BackendResourceImportSerializer
    )

    @access.describes(
        access.permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES,
            ["offering", "offering.customer"],
        )
    )
    def check_create_permissions(request, view, obj=None):
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering = serializer.validated_data.get("offering")

        if not offering:
            raise PermissionDenied()

        if has_permission_on_any_source(
            request,
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            return

        raise PermissionDenied()

    create_permissions = [check_create_permissions]

    # The list is scoped by GenericRoleFilter via BackendResource.Permissions.
    retrieve_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES,
            ["offering", "offering.customer"],
        )
    ]

    @extend_schema(
        summary="Import a backend resource (staff only)",
        description="""
        Converts a backend resource into a full marketplace resource. This action is restricted to staff users.
        Upon successful import, the original backend resource record is deleted. A fake order in the 'done'
        state is created to represent the import event.
        """,
        request=site_agent_serializers.BackendResourceImportSerializer,
        responses={status.HTTP_201_CREATED: resources_serializers.ResourceSerializer},
        examples=[
            OpenApiExample(
                "Import with a specific plan",
                summary="Importing a resource and assigning it to a specific plan.",
                value={"plan": "a1b2c3d4-e5f6-7890-1234-567890abcdef"},
            ),
            OpenApiExample(
                "Import without a plan (for private offerings)",
                summary="Importing a resource for a private offering where a plan is not required.",
                value={},
            ),
        ],
    )
    @action(detail=True, methods=["post"])
    def import_resource(self, request, uuid=None):
        import_resource_serializer = self.get_serializer(data=request.data)
        import_resource_serializer.is_valid(raise_exception=True)

        backend_resource = self.get_object()

        plan = import_resource_serializer.validated_data.get("plan", None)
        project = backend_resource.project
        offering = backend_resource.offering

        if not plan and offering.shared:
            raise rf_exceptions.ValidationError(
                {"plan": _("Plan is required when importing resources.")}
            )

        backend_id = backend_resource.backend_id
        catalog_utils.validate_backend_id(backend_id, offering)
        logger.info(
            "Importing the backend resource %s (%s)", backend_resource.name, backend_id
        )

        if models.Resource.objects.filter(
            offering=offering, backend_id=backend_id, state=ResourceStates.OK
        ).exists():
            raise rf_exceptions.ValidationError(
                _("Resource has been imported already.")
            )

        limits = backend_resource.backend_metadata.get("limits", {})
        resource = models.Resource(
            project=project,
            offering=offering,
            backend_id=backend_id,
            plan=plan,
            state=ResourceStates.OK,
            name=backend_resource.name,
            limits=limits,
        )
        resource.init_cost()
        resource.save()

        logger.info(
            "The backend resource %s (%s) has been imported, creating a fake order",
            backend_resource.name,
            backend_id,
        )

        order = models.Order(
            created=resource.created,
            created_by=request.user,
            resource=resource,
            offering=resource.offering,
            project=resource.project,
            limits=resource.limits,
            state=OrderStates.DONE,
            consumer_reviewed_by=request.user,
            provider_reviewed_by=request.user,
            consumer_reviewed_at=resource.created,
            provider_reviewed_at=resource.created,
        )
        order.save()

        logger.info(
            "The automatic order for resource %s (%s) has been created",
            resource.name,
            resource.backend_id,
        )

        logger.info(
            "Deleting BackendResource instance %s (%s) after succesful import",
            backend_resource.name,
            backend_resource.backend_id,
        )

        backend_resource.delete()

        resource_serializer = resources_serializers.ResourceSerializer(
            resource, context=self.get_serializer_context()
        )
        return Response(data=resource_serializer.data, status=status.HTTP_201_CREATED)

    import_resource_permissions = [structure_permissions.is_staff]


@extend_schema_view(
    list=extend_schema(
        summary="List backend resource requests",
        description="Returns a paginated list of requests for backend resources.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a backend resource request",
        description="Returns the details of a specific backend resource request.",
    ),
    create=extend_schema(
        summary="Create a backend resource request",
        description="Creates a new request to fetch a list of importable resources from a backend. This is typically used by staff to trigger a site agent to report available resources.",
        examples=[
            OpenApiExample(
                "Request resources for an offering",
                value={"offering": "a1b2c3d4-e5f6-7890-1234-567890abcdef"},
            )
        ],
    ),
)
class BackendResourceRequestViewSet(core_views.ActionsViewSet):
    """
    Manage requests for lists of importable backend resources.

    This viewset provides endpoints for creating and managing requests that are sent to site agents.
    After a request is created, an agent is expected to process it by creating `BackendResource`
    instances and updating the request's state through the available actions (`start_processing`, `set_done`, `set_erred`).
    """

    lookup_field = "uuid"
    queryset = models.BackendResourceRequest.objects.all().order_by("-created")
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = site_agent_filters.BackendResourceRequestFilter
    serializer_class = site_agent_serializers.BackendResourceReqSerializer
    disabled_actions = ["update", "partial_update", "destroy"]
    create_permissions = [structure_permissions.is_staff]

    def perform_create(self, serializer) -> None:
        serializer.save()
        request = serializer.instance
        site_agent_utils.publish_backend_resource_request(request)

    @extend_schema(
        summary="Start processing a request",
        description="Transitions the request state from 'Sent' to 'Processing'. This is used by a site agent to acknowledge that it has started fetching the resource list.",
        request=None,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def start_processing(self, request, uuid=None):
        resource_request = self.get_object()
        resource_request.start_processing()
        resource_request.save()

        return Response(
            {"status": _("Request state set to processing.")}, status=status.HTTP_200_OK
        )

    start_processing_validators = [
        core_validators.StateValidator(models.BackendResourceRequest.States.SENT)
    ]

    @extend_schema(
        summary="Mark a request as done",
        description="Transitions the request state from 'Processing' to 'Done'. This is used by a site agent to signal that it has successfully reported all available resources.",
        request=None,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_done(self, request, uuid=None):
        resource_request = self.get_object()

        resource_request.set_done()
        resource_request.save()

        return Response(
            {"status": _("Request state set to done.")}, status=status.HTTP_200_OK
        )

    set_done_validators = [
        core_validators.StateValidator(models.BackendResourceRequest.States.PROCESSING)
    ]

    @extend_schema(
        summary="Mark a request as erred",
        description="Transitions the request state to 'Erred'. This is used by a site agent to report a failure during the resource fetching process. An error message and traceback should be provided.",
        request=site_agent_serializers.BackendResourceRequestSetErredSerializer,
        responses={
            status.HTTP_200_OK: StatusSerializer,
        },
        examples=[
            OpenApiExample(
                "Report an error",
                value={
                    "error_message": "Failed to connect to the backend API.",
                    "error_traceback": "Traceback(...)",
                },
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def set_erred(self, request, uuid=None):
        resource_request = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Both fields are optional; an omitted one is stored empty.
        error_message = serializer.validated_data.get("error_message", "")
        error_traceback = serializer.validated_data.get("error_traceback", "")

        resource_request.set_erred()
        resource_request.error_message = error_message
        resource_request.error_traceback = error_traceback
        resource_request.save(
            update_fields=[
                "error_message",
                "error_traceback",
                "state",
                "finished",
                "modified",
            ]
        )

        return Response(
            {"status": _("Request state set to erred.")}, status=status.HTTP_200_OK
        )

    set_erred_serializer_class = (
        site_agent_serializers.BackendResourceRequestSetErredSerializer
    )

    start_processing_permissions = set_done_permissions = set_erred_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES,
            ["offering", "offering.customer"],
            binding_on_path=True,
        )
    ]
