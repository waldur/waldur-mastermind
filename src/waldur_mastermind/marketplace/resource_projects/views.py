from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import views as core_views
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.serializers import StatusSerializer
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    permission_factory,
)
from waldur_core.permissions.views import UserRoleMixin
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.managers import (
    ResourceQuerySet,
    get_user_resource_project_ids,
)
from waldur_mastermind.marketplace.resources import models as resources_models

from . import filters, log, models, serializers, services


class ConsumerResourceProjectViewSet(UserRoleMixin, core_views.ActionsViewSet):
    """
    Manage sub-projects within a resource (consumer perspective).

    Resource projects represent sub-entities (e.g. Rancher projects within a cluster).
    Enabled per-offering via the ``enable_resource_projects`` plugin option.

    Filter by resource using ``?resource_uuid={uuid}`` query parameter.
    """

    queryset = models.ResourceProject.available_objects.all().select_related("resource")
    serializer_class = serializers.ResourceProjectSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.ResourceProjectFilter

    def _include_removed(self):
        return self.request.query_params.get("include_removed", "").lower() in (
            "true",
            "1",
            "yes",
        )

    # Checked in perform_create, on the resource the request names. Change the
    # two together.
    access_declarations = {
        "create": [
            access.permission(
                PermissionEnum.UPDATE_RESOURCE,
                ["resource.project", "resource.project.customer"],
            )
        ],
    }

    @access.shows(
        "All resource projects of resources in projects and organizations "
        "where the caller holds a role, and of resources they hold a role on "
        "directly. A caller who reaches a resource only through roles on its "
        "resource projects sees just those resource projects, not their "
        f"siblings. Staff, support and holders of "
        f"{PermissionEnum.LIST_RESOURCES.value} site-wide see all."
    )
    def get_queryset(self):
        # The recover action operates on soft-deleted rows by definition, and
        # `?include_removed=true` lets a "show removed" UI list them. In both
        # cases we switch from available_objects to the all-rows manager.
        if self.action == "recover" or self._include_removed():
            qs = models.ResourceProject.objects.all().select_related("resource")
        else:
            qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        Resource = resources_models.Resource
        # A role on a resource project makes its resource visible, but not
        # the resource's other resource projects: those belong to other
        # teams. Only a role on the resource or above shows all of them.
        resources = Resource.objects.all().filter_for_user(
            user, via_resource_projects=False
        )
        return qs.filter(
            Q(resource__in=resources) | Q(id__in=get_user_resource_project_ids(user))
        ).distinct()

    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE,
            ["resource.project", "resource.project.customer"],
        )
    ]

    def get_role_management_parents(self, scope):
        # Project managers run the teams of their project's resource projects.
        # A role on the resource itself does not reach them.
        return [scope.resource.project]

    def perform_create(self, serializer):
        resource = serializer.validated_data["resource"]
        if not has_permission(
            self.request,
            PermissionEnum.UPDATE_RESOURCE,
            resource.project,
        ) and not has_permission(
            self.request,
            PermissionEnum.UPDATE_RESOURCE,
            resource.project.customer,
        ):
            raise PermissionDenied()
        resource_project = serializer.save(created_by=self.request.user)
        log.log_resource_project_created(resource_project)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="force",
                type=bool,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Staff-only: when true, hard-delete the resource project "
                    "instead of soft-deleting it."
                ),
            ),
        ],
    )
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance: models.ResourceProject):
        force = self.request.query_params.get("force", "").lower() in (
            "true",
            "1",
            "yes",
        )
        if force and not has_staff_access(self.request):
            raise PermissionDenied(
                "Force-delete (?force=true) requires staff permissions."
            )
        services.delete_resource_project(
            resource_project=instance,
            actor=self.request.user,
            force=force,
        )

    @extend_schema(
        request=serializers.ResourceProjectRecoverySerializer,
        responses=serializers.ResourceProjectSerializer,
        summary="Recover a soft-deleted resource project",
        description=(
            "Flips is_removed back to False on a previously soft-deleted "
            "resource project. Optionally restores the team members captured "
            "at soft-delete time, or sends them new invitations. "
            "Pass ?include_removed=true on the lookup so the soft-deleted "
            "row can be resolved."
        ),
    )
    @action(detail=True, methods=["post"])
    def recover(self, request, uuid=None):
        # get_queryset() returns the all-rows manager for `recover`, so the
        # standard DRF lookup correctly resolves the soft-deleted row.
        rp: models.ResourceProject = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = services.recover_resource_project(
            resource_project=rp,
            actor=request.user,
            restore_team_members=serializer.validated_data["restore_team_members"],
            send_invitations_to_previous_members=serializer.validated_data[
                "send_invitations_to_previous_members"
            ],
        )

        body = serializers.ResourceProjectSerializer(
            result.resource_project, context={"request": request}
        ).data
        body["recovery_info"] = {
            "restored_users_count": result.restored_users_count,
            "sent_invitations_count": result.sent_invitations_count,
        }
        return Response(body, status=status.HTTP_200_OK)

    recover_serializer_class = serializers.ResourceProjectRecoverySerializer
    recover_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE,
            ["resource.project", "resource.project.customer"],
        )
    ]


@extend_schema_view(
    list_users=extend_schema(
        responses=accounts_serializers.ProviderUserRoleDetailsSerializer(many=True)
    )
)
class ProviderResourceProjectViewSet(UserRoleMixin, core_views.ActionsViewSet):
    """
    Manage sub-projects within a resource (provider perspective).

    Provides state management actions for provisioning workflow.
    Filter by resource using ``?resource={uuid}`` query parameter.
    """

    queryset = models.ResourceProject.available_objects.all().select_related("resource")
    serializer_class = serializers.ResourceProjectSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.ResourceProjectFilter
    disabled_actions = ["create", "destroy"]
    unsafe_methods_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            # Offering-scoped roles (e.g. a site agent running as
            # OFFERING.MANAGER) manage sub-project state, so accept the
            # offering scope alongside the owning customer.
            ["resource.offering", "resource.offering.customer"],
        )
    ]

    @access.shows(
        "Resource projects of resources that the provider resource view shows: "
        f"{ResourceQuerySet.PROVIDER_VISIBILITY}"
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        Resource = resources_models.Resource
        provider_resources = Resource.objects.all().filter_for_service_provider(user)
        return qs.filter(resource__in=provider_resources)

    def get_user_roles_queryset(self, scope, user=None):
        # list_users would otherwise return every grant on the resource project,
        # including users who have not accepted the offering's terms.
        return accounts_utils.user_roles_for_provider_caller(
            self.request.user, scope, scope.resource.offering, user
        )

    def get_list_users_serializer(self, queryset, scope):
        return accounts_serializers.ProviderUserRoleDetailsSerializer(
            queryset,
            many=True,
            context={"request": self.request, "offering": scope.resource.offering},
        )

    @extend_schema(responses={status.HTTP_200_OK: StatusSerializer})
    @action(detail=True, methods=["post"])
    def set_backend_id(self, request, uuid=None):
        project = self.get_object()
        serializer = serializers.ResourceProjectBackendIdSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.set_resource_project_backend_id(
            resource_project=project,
            backend_id=serializer.validated_data["backend_id"],
        )
        return Response({"status": "backend_id updated"}, status=status.HTTP_200_OK)

    @extend_schema(request=None, responses={200: StatusSerializer})
    @action(detail=True, methods=["post"])
    def set_state_ok(self, request, uuid=None):
        project = self.get_object()
        services.mark_resource_project_ok(resource_project=project)
        return Response({"status": "state set to OK"}, status=status.HTTP_200_OK)

    @extend_schema(responses={status.HTTP_200_OK: StatusSerializer})
    @action(detail=True, methods=["post"])
    def set_state_erred(self, request, uuid=None):
        project = self.get_object()
        # Validate via the per-action serializer so the OpenAPI schema
        # advertises the optional ``error_message`` field (the SDK
        # generator wires it into a typed body model). Reading
        # request.data.get(...) directly works at runtime but produces
        # an SDK with the unrelated ResourceProjectRequest as the body
        # type, forcing callers to smuggle the field via additional
        # properties.
        serializer = serializers.ResourceProjectErrorMessageSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        services.mark_resource_project_erred(
            resource_project=project,
            error_message=serializer.validated_data["error_message"],
        )
        return Response({"status": "state set to Erred"}, status=status.HTTP_200_OK)

    set_backend_id_serializer_class = serializers.ResourceProjectBackendIdSerializer
    set_state_erred_serializer_class = serializers.ResourceProjectErrorMessageSerializer
