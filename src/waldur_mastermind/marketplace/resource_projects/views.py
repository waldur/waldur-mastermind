import datetime
import logging

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from django_fsm import TransitionNotAllowed
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import exceptions as rf_exceptions
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import views as core_views
from waldur_core.core.models import User
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.serializers import StatusSerializer
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import (
    add_user,
    has_permission,
    permission_factory,
)
from waldur_core.permissions.views import UserRoleMixin
from waldur_core.users import log as user_log
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import Invitation
from waldur_core.users.utils import get_invitation_duplicates
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.managers import (
    ResourceQuerySet,
    get_user_resource_project_ids,
)
from waldur_mastermind.marketplace.resources import models as resources_models

from . import filters, log, models, serializers

logger = logging.getLogger(__name__)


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
        if force:
            if not has_staff_access(self.request):
                raise PermissionDenied(
                    "Force-delete (?force=true) requires staff permissions."
                )
            log.log_resource_project_removed(instance)
            instance.delete(soft=False)
        else:
            instance.delete(soft=True, terminated_by=self.request.user)
            log.log_resource_project_removed(instance)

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
        rp_ct = ContentType.objects.get_for_model(rp)
        if not rp.is_removed:
            raise rf_exceptions.ValidationError(
                "Resource project is not soft-deleted; nothing to recover."
            )
        if rp.resource.state in (
            ResourceStates.TERMINATING,
            ResourceStates.TERMINATED,
        ):
            raise rf_exceptions.ValidationError(
                "Cannot recover: the parent resource is being or has been terminated."
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        restore_team_members = serializer.validated_data["restore_team_members"]
        send_invitations = serializer.validated_data[
            "send_invitations_to_previous_members"
        ]
        if (restore_team_members or send_invitations) and not rp.termination_metadata:
            raise rf_exceptions.ValidationError(
                "This resource project was soft-deleted before metadata was "
                "captured. Only bare recovery is available; team-member "
                "restoration and invitations require a soft-delete performed "
                "after the recovery feature shipped."
            )

        with transaction.atomic():
            try:
                rp.is_removed = False
                rp.removed_date = None
                rp.removed_by = None
                rp.save(update_fields=["is_removed", "removed_date", "removed_by"])
            except IntegrityError:
                raise rf_exceptions.ValidationError(
                    "Cannot recover: another resource project with the same "
                    "name already exists on this resource."
                )

            restored_user_roles: list[UserRole] = []
            sent_invitations: list[Invitation] = []
            user_roles_data = (rp.termination_metadata or {}).get("user_roles", [])

            if restore_team_members:
                for role_data in user_roles_data:
                    if role_data.get("is_restored"):
                        continue
                    user = User.objects.filter(
                        username=role_data["user_username"]
                    ).first()
                    if not user or not user.is_active:
                        continue
                    role = Role.objects.filter(
                        name=role_data["role_name"], content_type=rp_ct
                    ).first()
                    if role is None:
                        continue
                    expiration_time = (
                        datetime.datetime.fromisoformat(
                            role_data["original_expiration_time"]
                        )
                        if role_data.get("original_expiration_time")
                        else None
                    )
                    if expiration_time and expiration_time < timezone.now():
                        continue
                    if UserRole.objects.filter(
                        user=user,
                        role=role,
                        content_type=rp_ct,
                        object_id=rp.id,
                        is_active=True,
                    ).exists():
                        continue
                    user_role = add_user(
                        scope=rp,
                        user=user,
                        role=role,
                        created_by=request.user,
                        expiration_time=expiration_time,
                    )
                    restored_user_roles.append(user_role)
                    role_data["is_restored"] = True
                    role_data["restored_at"] = timezone.now().isoformat()
                    role_data["restored_by"] = request.user.username
            elif send_invitations:
                for role_data in user_roles_data:
                    if role_data.get("invitation_sent"):
                        continue
                    role = Role.objects.filter(
                        name=role_data["role_name"], content_type=rp_ct
                    ).first()
                    if role is None:
                        continue
                    email = role_data.get("user_email")
                    if not email:
                        continue
                    duplicates = get_invitation_duplicates(
                        rp, [{"email": email, "role": role}]
                    )
                    if duplicates:
                        existing_uuid = duplicates[0]["existing_invitation_uuid"]
                        role_data["invitation_sent"] = True
                        role_data["invitation_sent_at"] = timezone.now().isoformat()
                        role_data["invitation_sent_by"] = request.user.username
                        role_data["existing_invitation_uuid"] = str(existing_uuid)
                        existing = Invitation.objects.filter(uuid=existing_uuid).first()
                        if existing is not None:
                            sent_invitations.append(existing)
                        continue
                    invitation = Invitation.objects.create(
                        email=email,
                        role=role,
                        scope=rp,
                        customer=rp.customer,
                        created_by=request.user,
                        state=InvitationState.PENDING,
                    )
                    user_log.log_invitation_created(invitation, request.user)
                    sent_invitations.append(invitation)
                    role_data["invitation_sent"] = True
                    role_data["invitation_sent_at"] = timezone.now().isoformat()
                    role_data["invitation_sent_by"] = request.user.username
                    role_data["invitation_uuid"] = str(invitation.uuid)

            if restore_team_members or send_invitations:
                rp.save(update_fields=["termination_metadata"])

        logger.info(
            "%s recovered resource project %s (restored=%d, invited=%d)",
            request.user.full_name,
            rp.uuid,
            len(restored_user_roles),
            len(sent_invitations),
        )
        log.log_resource_project_recovered(rp)

        body = serializers.ResourceProjectSerializer(
            rp, context={"request": request}
        ).data
        body["recovery_info"] = {
            "restored_users_count": len(restored_user_roles),
            "sent_invitations_count": len(sent_invitations),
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
        project.backend_id = serializer.validated_data["backend_id"]
        project.save(update_fields=["backend_id"])
        return Response({"status": "backend_id updated"}, status=status.HTTP_200_OK)

    @extend_schema(request=None, responses={200: StatusSerializer})
    @action(detail=True, methods=["post"])
    def set_state_ok(self, request, uuid=None):
        project = self.get_object()
        try:
            project.set_state_ok()
        except TransitionNotAllowed as exc:
            raise ValidationError(
                f"Cannot transition resource project from {project.get_state_display()} to OK."
            ) from exc
        # Clear any prior error_message so a stale failure doesn't
        # linger after recovery.
        project.error_message = ""
        project.save(update_fields=["state", "error_message"])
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
        project.error_message = serializer.validated_data["error_message"]
        try:
            project.set_state_erred()
        except TransitionNotAllowed as exc:
            raise ValidationError(
                f"Cannot transition resource project from {project.get_state_display()} to Erred."
            ) from exc
        project.save(update_fields=["state", "error_message"])
        return Response({"status": "state set to Erred"}, status=status.HTTP_200_OK)

    set_backend_id_serializer_class = serializers.ResourceProjectBackendIdSerializer
    set_state_erred_serializer_class = serializers.ResourceProjectErrorMessageSerializer
