import logging
from typing import TYPE_CHECKING

from django.http import HttpResponse
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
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
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from waldur_core.core import access
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.permissions import support_or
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
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_checks
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import resource_checks
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.shared.permissions import any_permission
from waldur_mastermind.marketplace.site_agent import (
    agent_import_serializers,
    consistency,
)
from waldur_mastermind.marketplace.site_agent import filters as site_agent_filters
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

logger = logging.getLogger(__name__)

_AgentTypes = site_agent_models.IntegrationStatus.AgentTypes

# The integrations a request to each polled endpoint stands for. Listing
# resources is how several agent modes talk to Waldur; a retrieve is how the
# event agent fetches the order or resource an event is about.
POLLED_AGENT_TYPES = {
    ("orders", "list"): (
        _AgentTypes.ORDER_PROCESSING,
        _AgentTypes.EVENT_PROCESSING,
    ),
    ("orders", "retrieve"): (
        _AgentTypes.ORDER_PROCESSING,
        _AgentTypes.EVENT_PROCESSING,
    ),
    ("resources", "list"): (
        _AgentTypes.USAGE_REPORTING,
        _AgentTypes.RESOURCE_SYNC,
        _AgentTypes.EVENT_PROCESSING,
    ),
    ("resources", "retrieve"): (
        _AgentTypes.RESOURCE_SYNC,
        _AgentTypes.EVENT_PROCESSING,
    ),
}


if TYPE_CHECKING:
    # What the mixins below are mixed into.
    _ViewSetHost = GenericViewSet
else:
    _ViewSetHost = object


class IntegrationPollMixin(_ViewSetHost):
    """Record site-agent and GLAuth endpoint polls against ``IntegrationStatus``.

    Mixed into the marketplace viewsets that agents poll (orders, resources,
    provider offerings, provider resources) in the app shell so ``orders``,
    ``resources`` and ``posix`` stay ignorant of site agents.

    Captures the object fetched by ``get_object()`` (avoiding a second lookup)
    and stamps ``IntegrationStatus`` in ``finalize_response()`` only when the
    response succeeded (HTTP 200), without overriding ``list``, ``retrieve`` or
    ``@action`` methods so DRF routing and ``@extend_schema_view`` stay intact.
    """

    integration_poll_endpoint: str | None = None
    integration_poll_glauth: bool = False

    def get_object(self):
        obj = super().get_object()
        self._polled_object = obj
        return obj

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            self._record_integration_poll(request)
        return response

    def _record_integration_poll(self, request):
        action_name = getattr(self, "action", None)
        if self.integration_poll_glauth and action_name in (
            "glauth_users_config",
            "glauth_tree",
        ):
            polled = getattr(self, "_polled_object", None)
            if polled is not None:
                offering = (
                    polled
                    if isinstance(polled, catalog_models.Offering)
                    else polled.offering
                )
                site_agent_utils.stamp_glauth_integration_status(offering, request)
            return

        if self.integration_poll_endpoint is None or action_name not in (
            "list",
            "retrieve",
        ):
            return

        offering = None
        if action_name == "retrieve":
            polled = getattr(self, "_polled_object", None)
            if polled is None:
                return
            offering = polled.offering

        for agent_type in POLLED_AGENT_TYPES[
            (self.integration_poll_endpoint, action_name)
        ]:
            site_agent_utils.refresh_integration_agent_status(
                request, agent_type, offering=offering
            )


class OrderSiteAgentMixin(IntegrationPollMixin):
    """Track site-agent order list/retrieve polls on ``/api/marketplace-orders/``."""

    integration_poll_endpoint = "orders"


class ConsumerResourceSiteAgentMixin(IntegrationPollMixin):
    """Track site-agent resource list/retrieve polls on ``/api/marketplace-resources/``."""

    integration_poll_endpoint = "resources"


class ProviderResourceSiteAgentMixin(IntegrationPollMixin):
    """Track site-agent resource and GLAuth polls on ``/api/marketplace-provider-resources/``."""

    integration_poll_endpoint = "resources"
    integration_poll_glauth = True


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
    queryset = site_agent_models.IntegrationStatus.objects.all()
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
            for offering in catalog_models.Offering.objects.all().filter_for_user(user)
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
    queryset = site_agent_models.BackendResource.objects.all().order_by("-created")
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
    def check_create_permissions(request: Request, view, obj=None):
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
        resource_checks.check_backend_id(backend_id, offering)
        logger.info(
            "Importing the backend resource %s (%s)", backend_resource.name, backend_id
        )

        if resources_models.Resource.objects.filter(
            offering=offering, backend_id=backend_id, state=ResourceStates.OK
        ).exists():
            raise rf_exceptions.ValidationError(
                _("Resource has been imported already.")
            )

        limits = backend_resource.backend_metadata.get("limits", {})
        resource = resources_models.Resource(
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

        orders_services.record_executed_order(
            project=resource.project,
            offering=resource.offering,
            resource=resource,
            created_by=request.user,
            created=resource.created,
            limits=resource.limits,
            consumer_reviewed_by=request.user,
            provider_reviewed_by=request.user,
            consumer_reviewed_at=resource.created,
            provider_reviewed_at=resource.created,
        )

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
    queryset = site_agent_models.BackendResourceRequest.objects.all().order_by(
        "-created"
    )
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
        core_validators.StateValidator(
            site_agent_models.BackendResourceRequest.States.SENT
        )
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
        core_validators.StateValidator(
            site_agent_models.BackendResourceRequest.States.PROCESSING
        )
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


# Who may read an offering's site_agent_config: who may update the offering's
# integration, or the site agent itself, whose token carries
# OFFERING.MANAGE_AGENT and loads it at startup (waldur/waldur-site-agent#80).
# Nothing secret is returned. ServiceProviderViewSet applies the same checks
# per offering, so the two endpoints cannot disagree.
OFFERING_SITE_AGENT_CONFIG_PERMISSIONS = [
    any_permission(
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        ),
        permission_factory(
            PermissionEnum.MANAGE_OFFERING_AGENT,
            ["*", "customer"],
            binding_on_path=True,
        ),
    )
]


# Who may read the site agent configuration of a service provider's offerings:
# who may generate its configuration file reads every offering; anyone else
# only the offerings whose own site_agent_config they may read, such as a site
# agent whose token is bound to them.
SITE_AGENT_CONFIG_ACCESS = access.custom(
    "SERVICE_PROVIDER.GET_API_SECRET_CODE on the organization for every site "
    "agent offering; otherwise the offerings whose own site_agent_config the "
    "caller may read, refused when there is none."
)


class ProviderOfferingSiteAgentMixin(IntegrationPollMixin):
    """Site agent configuration and synchronisation of a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    integration_poll_glauth = True

    @extend_schema(
        summary="Site agent configuration of an offering",
        description=(
            "The configuration a site agent loads for this offering: the offering "
            "block that generate_site_agent_config writes, from the same build, "
            "without the Waldur API URL, token and offering UUID the agent needs to "
            "make this call. No secret is included, not even as a placeholder: each "
            "secret the offering's backends declare is listed in secrets, for the "
            "agent to take from its own configuration. version changes when, and "
            "only when, offering does. Site agent offerings only."
        ),
        responses={
            status.HTTP_200_OK: site_agent_serializers.SiteAgentOfferingConfigSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The offering is not a site agent offering."
            ),
        },
    )
    @action(detail=True, methods=["get"])
    def site_agent_config(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings have a site agent configuration.")
            )
        # Returned as built rather than through the serializer, which only
        # describes it: offering must stay the generator's block key for key.
        provider = hooks.site_agent.get()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(provider.offering_agent_config(offering))

    site_agent_config_permissions = OFFERING_SITE_AGENT_CONFIG_PERMISSIONS

    @extend_schema(
        summary="Import a site agent configuration file into the agent configuration",
        description=(
            "Reads one offering block of an existing site agent configuration "
            "file (YAML) into this offering's agent configuration: role backends "
            "(backend_type fills the three agent roles when the block sets none), "
            "event and agent settings, backend_settings and the agent-only fields "
            "of backend_components. Secrets, including ${VARIABLE} placeholders, "
            "are left out and listed in dropped_secrets: they stay on the agent "
            "host. A ${VARIABLE} placeholder of a setting that is not secret is "
            "left out and listed in unresolved; values gives such settings, or "
            "ones the file lacks, their values. How the agent reaches Waldur and other keys Waldur does not "
            "hold are listed in ignored. Component fields the offering's "
            "components hold are not imported; where they differ they are listed "
            "in component_differences. The block is chosen by offering_index, "
            "else the one whose waldur_offering_uuid is this offering, else the "
            "only one; otherwise the 400 on offering_index lists the file's "
            "offerings. With dry_run (the default) nothing is saved, and a "
            "configuration that could not be saved is still previewed, with "
            "the reasons in errors; otherwise the configuration is saved as update_integration saves it, with "
            "the same validation, permission check and change record. By "
            "choice the import also sets component fields the file holds "
            "(apply_components, as update_offering_component would, with its "
            "permission) and creates or updates the offering's SLURM periodic "
            "usage policy from policy_settings (apply_policy, as that policy's "
            "own endpoint would); everything is saved together or not at all. "
            "Site agent offerings only."
        ),
        request=agent_import_serializers.AgentConfigurationImportSerializer,
        responses={
            status.HTTP_200_OK: agent_import_serializers.AgentConfigurationImportResultSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The file cannot be read, no single offering of it "
                "is chosen, a value cannot be given, or (when not a dry run) the "
                "configuration it gives is not valid."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    def import_agent_configuration(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings have an agent configuration.")
            )
        serializer = agent_import_serializers.AgentConfigurationImportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        provider = hooks.site_agent.get()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(
            agent_import_serializers.AgentConfigurationImportResultSerializer(
                provider.import_agent_configuration(
                    request, self, offering, serializer.validated_data
                )
            ).data
        )

    import_agent_configuration_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    import_agent_configuration_validators = [
        offering_checks.check_offering_editable,
        structure_utils.check_customer_blocked_or_archived,
    ]

    import_agent_configuration_serializer_class = (
        agent_import_serializers.AgentConfigurationImportSerializer
    )

    @extend_schema(
        summary="Check a site agent offering against the consistency rules",
        description=(
            "Rules that span the site agent's plugins, applied per role from the "
            "offering's agent configuration: SLURM components are TRES names, "
            "DWDI compute reporting has a node component, a node component "
            "SLURM limits and DWDI reports sets unit_factor_reporting, the "
            "offering's backend ID equals SLURM's cluster_name, every backend's "
            "required settings are set, and every active plan prices every "
            "component. Errors first. Site agent offerings only."
        ),
        responses={
            status.HTTP_200_OK: site_agent_serializers.OfferingConfigurationFindingSerializer(
                many=True
            ),
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The offering is not a site agent offering."
            ),
        },
        filters=False,
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def check_configuration(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings are checked against these rules.")
            )
        findings = consistency.check_offering(offering)
        return Response(
            site_agent_serializers.OfferingConfigurationFindingSerializer(
                findings, many=True
            ).data
        )

    check_configuration_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    @extend_schema(
        summary="Synchronize offering resources",
        description="Requests connected site agents to run a full reconciliation "
        "of all resources belonging to this offering: recreate missing backend "
        "accounts, restore user associations and re-apply resource limits. "
        "Useful when the provider backend has lost state, e.g. a wiped SLURM database.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def sync_resources(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={
                    "detail": _(
                        "Only site-agent based offerings support resource synchronization."
                    )
                },
            )
        if not site_agent_utils.publish_offering_resources_sync_request(
            offering, request.user
        ):
            return Response(
                status=status.HTTP_409_CONFLICT,
                data={
                    "detail": _(
                        "No site agent of this offering takes resource "
                        "synchronization requests."
                    )
                },
            )
        return Response(
            status=status.HTTP_202_ACCEPTED,
            data={"status": _("Resource synchronization has been requested.")},
        )

    # Support may ask for one too: it changes no configuration, it only has
    # the agents reconcile what they hold, as delivery problems call for.
    sync_resources_permissions = [
        support_or(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING_INTEGRATION,
                catalog_permissions.OFFERING_ADMIN_SOURCES,
            )
        )
    ]

    sync_resources_validators = [
        core_validators.StateValidator(OfferingStates.ACTIVE, OfferingStates.PAUSED),
    ]


class ServiceProviderSiteAgentMixin(_ViewSetHost):
    """Site agent configuration of a service provider's offerings.

    Its actions are served under /api/marketplace-service-providers/: the
    composition root, waldur_mastermind.marketplace.service_providers, mixes
    it into ServiceProviderViewSet, so the service provider is looked up as
    for every other action there.
    """

    access_declarations = {
        "site_agent_config": [SITE_AGENT_CONFIG_ACCESS],
    }

    @extend_schema(
        summary="Generate site agent configuration",
        description=(
            "Generates a YAML configuration file for waldur-site-agent based on "
            "selected site agent offerings. The configuration includes offering "
            "details, the agent roles, event and backend settings, components, and "
            "optionally SLURM periodic usage policy settings. Secrets are never "
            "included: each is left as a placeholder (secret_format) and listed in "
            "the header; site_agent_config_secrets lists them as data. With "
            "configuration_source 'waldur' each offering holds only how to reach "
            "Waldur and the secret placeholders, and the agent reads the rest from "
            "site_agent_config."
        ),
        request=site_agent_serializers.SiteAgentConfigGenerationSerializer,
        responses={
            status.HTTP_200_OK: OpenApiTypes.BINARY,
        },
    )
    @action(detail=True, methods=["POST"])
    def generate_site_agent_config(self, request, uuid=None):
        """Generate site agent configuration YAML for site agent offerings."""
        generated = self._generate_site_agent_config(request)
        return HttpResponse(
            generated.yaml_content(), content_type="text/plain; charset=utf-8"
        )

    generate_site_agent_config_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_API_SECRET_CODE,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List the secrets of a generated site agent configuration",
        description=(
            "The secrets the operator adds to the configuration that "
            "generate_site_agent_config returns for the same request: the Waldur "
            "API token of each offering and the secret settings of its backends, "
            "with where each goes and whether the file holds a placeholder for it."
        ),
        request=site_agent_serializers.SiteAgentConfigGenerationSerializer,
        responses={
            status.HTTP_200_OK: site_agent_serializers.SiteAgentConfigSecretSerializer(
                many=True
            )
        },
    )
    @action(detail=True, methods=["POST"])
    def site_agent_config_secrets(self, request, uuid=None):
        generated = self._generate_site_agent_config(request)
        return Response(
            site_agent_serializers.SiteAgentConfigSecretSerializer(
                generated.secrets, many=True
            ).data
        )

    site_agent_config_secrets_permissions = generate_site_agent_config_permissions

    @extend_schema(
        summary="Site agent configuration of the service provider's offerings",
        description=(
            "For each site agent offering of the service provider that the "
            "filters select, the block the offering's own site_agent_config "
            "returns: its configuration without secrets, the backend secrets "
            "the agent keeps in its own configuration, and the version. "
            "backend_id matches exactly and backend_id_startswith by prefix, "
            "such as every offering of one cluster; archived offerings are left "
            "out of those. Without filters, every site agent offering. Who may "
            "generate the provider's configuration file gets every offering; "
            "anyone else, such as a site agent whose token is bound to some of "
            "the offerings, only those whose own site_agent_config they may "
            "read."
        ),
        parameters=[site_agent_serializers.SiteAgentConfigQuerySerializer],
        responses={
            status.HTTP_200_OK: site_agent_serializers.ProviderSiteAgentOfferingConfigSerializer(
                many=True
            )
        },
        filters=False,
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def site_agent_config(self, request, uuid=None):
        service_provider: catalog_models.ServiceProvider = self.get_object()
        may_generate = self._may_generate_site_agent_config(request, service_provider)
        # Access is decided before the query is read, so that how a query is
        # answered cannot tell a stranger which offerings the provider has.
        if not may_generate and not any(
            self._offerings_with_readable_agent_config(
                request,
                site_agent_serializers.select_site_agent_offerings(service_provider),
            )
        ):
            raise PermissionDenied()
        query = site_agent_serializers.SiteAgentConfigQuerySerializer(
            data={
                **request.query_params.dict(),
                "offering_uuid": request.query_params.getlist("offering_uuid"),
            },
            context={"request": request, "service_provider": service_provider},
        )
        query.is_valid(raise_exception=True)
        offerings = query.context["validated_offerings"]
        if not may_generate:
            offerings = list(
                self._offerings_with_readable_agent_config(request, offerings)
            )
        provider = hooks.site_agent.get()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(
            [
                {
                    "offering_uuid": str(offering.uuid),
                    "offering_name": offering.name,
                    **provider.offering_agent_config(offering),
                }
                for offering in offerings
            ]
        )

    @classmethod
    def _may_generate_site_agent_config(cls, request, service_provider) -> bool:
        try:
            for check in cls.generate_site_agent_config_permissions:
                check(request, None, service_provider)
        except PermissionDenied:
            return False
        return True

    @staticmethod
    def _offerings_with_readable_agent_config(request, offerings):
        """The offerings whose own site_agent_config the caller may read, one
        at a time, so that a caller who needs only the first stops there: the
        same checks as that endpoint, so the two cannot disagree."""
        for offering in offerings:
            try:
                for check in OFFERING_SITE_AGENT_CONFIG_PERMISSIONS:
                    check(request, None, offering)
            except PermissionDenied:
                continue
            yield offering

    def _generate_site_agent_config(self, request):
        service_provider: catalog_models.ServiceProvider = self.get_object()

        serializer = site_agent_serializers.SiteAgentConfigGenerationSerializer(
            data=request.data,
            context={"request": request, "service_provider": service_provider},
        )
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data
        provider = hooks.site_agent.get()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )

        waldur_api_url = validated_data.get(
            "waldur_api_url"
        ) or request.build_absolute_uri("/api/")
        return provider.generate_agent_config(
            serializer.context.get("validated_offerings", []),
            validated_data,
            waldur_api_url,
        )
