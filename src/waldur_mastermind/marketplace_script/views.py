from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import generics, status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core.views import ActionsViewSet, ReadOnlyActionsViewSet
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    SCRIPT_OFFERING,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.managers import ResourceQuerySet
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace_script import (
    executors as marketplace_script_executors,
)
from waldur_mastermind.marketplace_script import models as marketplace_script_models
from waldur_mastermind.marketplace_script import (
    serializers as marketplace_script_serializers,
)
from waldur_mastermind.marketplace_script.options import ScriptSecretOptions
from waldur_mastermind.marketplace_script.settings_groups import ScriptSettings

from . import tasks
from .serializers import DryRunSerializer, DryRunTypes
from .utils import ContainerExecutorMixin


class DryRunView(ActionsViewSet):
    queryset = catalog_models.Offering.objects.filter(type=SCRIPT_OFFERING)
    lookup_field = "uuid"
    serializer_class = catalog_serializers.PublicOfferingDetailsSerializer
    disabled_actions = [
        "retrieve",
        "list",
        "create",
        "update",
        "partial_update",
        "destroy",
    ]

    @extend_schema(
        request=DryRunSerializer,
        examples=[
            OpenApiExample(
                "Dry-run order example",
                summary="Create",
                value={
                    "plan": "http://127.0.0.1:8000/api/marketplace-plans/ed80e1047eeb4c9eb67f6e61b98977bc/",
                    "type": "Update",
                },
                request_only=True,
            )
        ],
    )
    @extend_schema(
        responses={
            status.HTTP_200_OK: marketplace_script_serializers.ScriptDryRunResponseSerializer
        }
    )
    @action(detail=True, methods=["post"])
    def run(self, request, *args, **kwargs):
        serializer = DryRunSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering: catalog_models.Offering = self.get_object()
        validated = serializer.validated_data
        order_type = DryRunTypes.get_type_display(validated["type"])
        script_language = ScriptSecretOptions.of(offering).language
        if not script_language:
            return Response(
                {
                    "Can not dry run the script. The script language is not set.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        project = structure_models.Project.objects.create(
            name="Dry-run project", customer=offering.customer
        )
        resource = resources_services.create_resource(
            project=project,
            offering=offering,
            plan=serializer.validated_data.get("plan"),
            attributes=serializer.validated_data["attributes"],
            name=serializer.validated_data["attributes"].get("name", "test-resource"),
            state=ResourceStates.CREATING,
        )
        # The script runs against a throwaway project; the order only carries
        # what the script reads, in the state a new order is in.
        order = orders_services.record_executed_order(
            project=project,
            offering=offering,
            resource=resource,
            created_by=request.user,
            type=validated["type"],
            plan=validated.get("plan"),
            attributes=validated.get("attributes", {}),
            state=OrderStates.PENDING_CONSUMER,
        )

        executor = ContainerExecutorMixin()
        executor.order = order
        executor.hook_type = order_type
        output = executor.send_request(request.user, dry_run=True)
        return Response({"output": output})

    @extend_schema(
        responses={
            status.HTTP_202_ACCEPTED: marketplace_script_serializers.ScriptAsyncDryRunResponseSerializer
        },
        request=DryRunSerializer,
    )
    @action(detail=True, methods=["post"])
    def async_run(self, request, *args, **kwargs):
        serializer = DryRunSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering: catalog_models.Offering = self.get_object()
        project = structure_models.Project.objects.create(
            name="Dry-run project", customer=offering.customer
        )
        attributes = serializer.validated_data.get("attributes", {})
        # is_mocked is a runtime property that is not persisted to the database.
        # It indicates that this is a temporary/fake resource object used for testing or preview purposes.
        # When is_mocked is True, we skip policy checks and other validations that would normally
        # be required for real resource creation.
        resource = resources_services.create_resource(
            project=project,
            offering=offering,
            plan=serializer.validated_data.get("plan"),
            attributes=attributes,
            name=attributes.get("name", "test-resource"),
            state=ResourceStates.CREATING,
            is_mocked=True,
        )
        # Executing, as the order a script runs for is; the executor below
        # runs it against the throwaway project.
        order = orders_services.record_executed_order(
            project=project,
            offering=offering,
            resource=resource,
            created_by=request.user,
            type=serializer.validated_data["type"],
            plan=serializer.validated_data.get("plan"),
            attributes=attributes,
            state=OrderStates.EXECUTING,
        )
        order_type = DryRunTypes.get_type_display(order.type)
        dry_run = marketplace_script_models.DryRun.objects.create(
            order=order,
            order_type=order_type,
            order_offering=order.offering,
            order_attributes=order.attributes,
            order_plan=order.plan,
        )
        transaction.on_commit(
            lambda: marketplace_script_executors.DryRunExecutor.execute(dry_run)
        )
        return Response({"uuid": dry_run.uuid.hex}, status=status.HTTP_202_ACCEPTED)

    run_permissions = async_run_permissions = [
        permission_factory(PermissionEnum.DRY_RUN_OFFERING_SCRIPT, ["*", "customer"])
    ]


class AsyncDryRunView(ReadOnlyActionsViewSet):
    queryset = marketplace_script_models.DryRun.objects.filter().order_by("-created")
    lookup_field = "uuid"
    filter_backends = (structure_filters.GenericRoleFilter,)
    serializer_class = DryRunSerializer


class PullMarketplaceScriptResourceView(generics.GenericAPIView):
    filter_backends = []
    # post looks the resource up with filter_for_service_consumer and answers
    # 404 for one the caller does not see.
    access_declarations = {
        "post": [
            access.custom(
                "The resource named in the request must be one the caller sees "
                "as a service consumer: " + ResourceQuerySet.CONSUMER_VISIBILITY
            )
        ]
    }

    @extend_schema(
        request=marketplace_script_serializers.PullMarketplaceScriptResourceSerializer,
        responses={202: None, 404: None, 429: None},
        description="Pull a marketplace script resource.",
        summary="""This view allows a user to trigger a pull operation for a marketplace script resource.
        The user must be a service consumer and have access to the resource.
        The pull operation is performed asynchronously using Celery.""",
    )
    def post(self, request, *args, **kwargs):
        serializer = (
            marketplace_script_serializers.PullMarketplaceScriptResourceSerializer(
                data=request.data
            )
        )
        serializer.is_valid(raise_exception=True)
        resource_uuid = serializer.validated_data["resource_uuid"]

        try:
            queryset: ResourceQuerySet = resources_models.Resource.objects.filter(
                uuid=resource_uuid
            )
        except ObjectDoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        allowed_resource = queryset.filter_for_service_consumer(request.user)
        if not allowed_resource:
            return Response(status=status.HTTP_404_NOT_FOUND)

        resource = allowed_resource.first()
        # Every pull starts a container or Job that calls the provider's
        # backend with the provider's credentials; a consumer must not be able
        # to start them in a loop.
        interval = ScriptSettings.load().script_pull_min_interval
        key = f"marketplace-script-pull:{resource.uuid.hex}"
        if interval and not cache.add(key, True, timeout=interval):
            raise rf_exceptions.Throttled(wait=interval)

        try:
            tasks.pull_resource.delay(resource.id)
        except Exception:
            # Not queued, so the next request must not be refused for it.
            cache.delete(key)
            raise
        return Response(
            {"detail": _("Pull operation was successfully scheduled.")},
            status=status.HTTP_202_ACCEPTED,
        )
