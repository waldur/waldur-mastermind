import logging
import uuid
from typing import TYPE_CHECKING, Any, cast

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Q, QuerySet, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.utils.translation import gettext_lazy as _
from django_filters import utils as django_filters_utils
from django_filters.rest_framework.backends import DjangoFilterBackend
from drf_spectacular.plumbing import (
    OpenApiTypes,
    build_array_type,
    build_basic_type,
)
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import permissions as rf_permissions
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet

from waldur_core.core import access
from waldur_core.core import hooks as core_hooks
from waldur_core.core.models import User
from waldur_core.core.permissions import (
    ActionsPermission,
    IsAdminOrReadOnly,
    IsStaff,
    PATScopeAwareIsAdminUser,
    has_staff_access,
)
from waldur_core.core.serializers import get_localized_field_names
from waldur_core.core.utils import get_ip_address, is_uuid_like
from waldur_core.core.views import ActionsViewSet, count_action
from waldur_core.logging.enums import EventType
from waldur_core.permissions import handlers, hygiene
from waldur_core.permissions.filters import UserPermissionFilter
from waldur_core.permissions.utils import (
    add_user,
    delete_user,
    get_create_permission,
    get_delete_permission,
    get_permissions,
    get_role_customers,
    get_scope_customer,
    has_permission,
    has_scope_team_permission,
    update_user,
)

from . import enums, filters, models, serializers

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_framework.viewsets import GenericViewSet

    from waldur_core.core.views import UserRequest

    # The viewsets ``UserRoleMixin`` is added to.
    _ViewSetBase = GenericViewSet
else:
    _ViewSetBase = object

logger = logging.getLogger(__name__)


def _string_array_schema() -> dict[str, Any]:
    return build_array_type(cast("dict[str, Any]", build_basic_type(OpenApiTypes.STR)))


def get_role_permission_set(role) -> set[str]:
    return set(role.permissions.values_list("permission", flat=True))


def get_role_descriptions(role) -> dict[str, str | None]:
    """Snapshot the role's description in every configured language."""
    descriptions = {"description": role.description}
    for field in get_localized_field_names("description"):
        descriptions[field] = getattr(role, field)
    return descriptions


def get_role_definition_snapshot(role) -> dict:
    """Everything an update request can change about what the role means."""
    return {
        "permissions": get_role_permission_set(role),
        "name": role.name,
        "content_type": role.content_type,
        "is_active": role.is_active,
        "descriptions": get_role_descriptions(role),
    }


def log_role_activation(role, is_active: bool):
    """Record a role becoming (un)available for new grants."""
    if is_active:
        message = "Role {role_name} has been enabled. Initiated by: {initiated_by}."
        event_type = EventType.ROLE_ENABLED
    else:
        message = "Role {role_name} has been disabled. Initiated by: {initiated_by}."
        event_type = EventType.ROLE_DISABLED
    handlers.log_role_definition(role, message, event_type=event_type)


def log_role_definition_changed(role, before: dict):
    """Emit events for whatever the request actually changed.

    A request that resubmits the current definition is not audit-worthy, so the
    diff decides whether anything is recorded. ``is_active`` and the scope are
    writable here as well as through the dedicated actions, so they are diffed
    too — otherwise a role could be disabled or re-scoped through this endpoint
    with nothing in the audit trail.
    """
    after = get_role_definition_snapshot(role)

    if before["is_active"] != after["is_active"]:
        log_role_activation(role, after["is_active"])

    added = sorted(after["permissions"] - before["permissions"])
    removed = sorted(before["permissions"] - after["permissions"])

    changes = {}
    if before["name"] != after["name"]:
        changes["old_name"] = before["name"]
    if before["descriptions"] != after["descriptions"]:
        changes["old_descriptions"] = before["descriptions"]
        changes["new_descriptions"] = after["descriptions"]
    if before["content_type"] != after["content_type"]:
        changes["old_content_type"] = before["content_type"].model
        changes["new_content_type"] = after["content_type"].model

    if not added and not removed and not changes:
        return

    handlers.log_role_definition(
        role,
        "Role {role_name} has been updated. Initiated by: {initiated_by}.",
        event_type=EventType.ROLE_DEFINITION_UPDATED,
        added_permissions=added,
        removed_permissions=removed,
        **changes,
    )


def can_destroy_role(role):
    if role.is_system_role:
        raise ValidationError("Destroying of system role is not available.")
    if models.UserRole.objects.filter(is_active=True, role=role).exists():
        raise ValidationError("Role is still used.")


def validate_scope_not_soft_deleted(scope):
    """Validate that the scope is not a soft-deleted project."""
    if (
        scope._meta.model_name == "project"
        and hasattr(scope, "is_removed")
        and scope.is_removed
    ):
        raise ValidationError(
            {
                "non_field_errors": [
                    "Cannot manage team members for terminated projects."
                ]
            }
        )


@extend_schema_view(
    list=extend_schema(
        summary="List roles",
        description="Get a list of all available roles.",
    ),
    retrieve=extend_schema(
        summary="Get role details",
        description="Retrieve the details of a specific role by its UUID.",
    ),
    destroy=extend_schema(
        summary="Delete a role",
        description="Allows staff users to delete a custom role. System roles and roles that are currently in use cannot be deleted.",
    ),
)
class RoleViewSet(ActionsViewSet):
    if TYPE_CHECKING:
        request: Request  # Anonymous callers may read.

    queryset = models.Role.objects.select_related("content_type")
    serializer_class = serializers.RoleDetailsSerializer
    lookup_field = "uuid"
    permission_classes = [IsAdminOrReadOnly]
    filterset_class = filters.RoleFilter
    destroy_validators = [can_destroy_role]

    def get_queryset(self):
        # Sort/search operate on the displayed name (the description, falling
        # back to the machine name), so ordering by "name" groups roles the way
        # the UI shows them (e.g. an org clone next to the system role it copies).
        qs = (
            super()
            .get_queryset()
            .annotate(
                display_name=Lower(Coalesce(NullIf("description", Value("")), "name")),
                # Active assignment count, exposed for server-side ordering.
                assigned_users_count=Count(
                    "userrole", filter=Q(userrole__is_active=True)
                ),
            )
        )
        user = self.request.user
        if getattr(user, "is_authenticated", False) and (
            cast("User", user).is_staff or cast("User", user).is_support
        ):
            return qs
        # A non-staff user must not see other organizations' private roles (which
        # would leak the org's existence and role structure). Hide only
        # customer-scoped roles bound to an organization the user does not belong
        # to; public/system roles and offering-scoped roles stay visible (an
        # anonymous user sees the public roles, none of the org-private ones).
        customer_model = core_hooks.get_customer_model()
        if customer_model is None:
            return qs.none()
        project_model = core_hooks.get_project_model()
        customer_ids = set()
        if getattr(user, "is_authenticated", False):
            customer_ids.update(core_hooks.get_connected_customers(user))
            if project_model is not None:
                customer_ids.update(
                    project_model.objects.filter(
                        id__in=core_hooks.get_connected_projects(user)
                    ).values_list("customer_id", flat=True)
                )
        customer_ct = ContentType.objects.get_for_model(customer_model)
        customer_scoped = models.RoleAvailability.objects.filter(
            content_type=customer_ct
        ).values_list("role_id", flat=True)
        mine = models.RoleAvailability.objects.filter(
            content_type=customer_ct, object_id__in=customer_ids
        ).values_list("role_id", flat=True)
        return qs.exclude(Q(id__in=customer_scoped) & ~Q(id__in=mine)).distinct()

    def perform_destroy(self, instance: models.Role):
        # The role's organization binding and permission set are read before
        # the delete cascades them away.
        customers = get_role_customers(instance)
        customer = customers[0] if len(customers) == 1 else None
        permissions = sorted(get_role_permission_set(instance))
        super().perform_destroy(instance)
        handlers.log_role_definition(
            instance,
            "Role {role_name} has been deleted. Initiated by: {initiated_by}.",
            event_type=EventType.ROLE_DEFINITION_DELETED,
            customer=customer,
            permissions=permissions,
        )

    @extend_schema(
        summary="Create a new role",
        description="Allows staff users to create a new custom role with a specific set of permissions.",
        request=serializers.RoleModifySerializer,
        responses=serializers.RoleDetailsSerializer,
        examples=[
            OpenApiExample(
                "Create a project-level reviewer role",
                request_only=True,
                value={
                    "name": "PROJECT.REVIEWER",
                    "description": "Can view project.",
                    "content_type": "project",
                    "permissions": ["PROJECT.LIST"],
                },
            ),
            OpenApiExample(
                "Successful role creation response",
                response_only=True,
                status_codes=[status.HTTP_201_CREATED],
                value={
                    "uuid": "d8c2d5852d434937985392d24249b6d3",
                    "name": "PROJECT.REVIEWER",
                    "description": "Can view project.",
                    "permissions": ["PROJECT.LIST"],
                    "is_system_role": False,
                    "is_active": True,
                    "users_count": 0,
                    "content_type": "project",
                },
            ),
        ],
    )
    def create(self, request):
        serializer = serializers.RoleModifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        role: models.Role = serializer.save()
        handlers.log_role_definition(
            role,
            "Role {role_name} has been created. Initiated by: {initiated_by}.",
            event_type=EventType.ROLE_DEFINITION_CREATED,
            permissions=sorted(get_role_permission_set(role)),
            is_system_role=role.is_system_role,
        )
        serializer = serializers.RoleDetailsSerializer(instance=role)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Update a role",
        description="Allows staff users to update an existing role's name, description, content type, and permissions. The name of a system role cannot be changed.",
        request=serializers.RoleModifySerializer,
        responses=serializers.RoleDetailsSerializer,
        examples=[
            OpenApiExample(
                "Add a permission to a role",
                request_only=True,
                value={
                    "name": "PROJECT.REVIEWER",
                    "description": "Can view project and update metadata.",
                    "content_type": "project",
                    "permissions": ["PROJECT.LIST", "PROJECT.UPDATE_METADATA"],
                },
            ),
            OpenApiExample(
                "Successful role update response",
                response_only=True,
                status_codes=[status.HTTP_200_OK],
                value={
                    "uuid": "d8c2d5852d434937985392d24249b6d3",
                    "name": "PROJECT.REVIEWER",
                    "description": "Can view project and update metadata.",
                    "permissions": ["PROJECT.LIST", "PROJECT.UPDATE_METADATA"],
                    "is_system_role": False,
                    "is_active": True,
                    "users_count": 5,
                    "content_type": "project",
                },
            ),
        ],
    )
    def update(self, request, **kwargs):
        instance: models.Role = self.get_object()
        before = get_role_definition_snapshot(instance)
        serializer = serializers.RoleModifySerializer(instance, data=request.data)
        serializer.is_valid(raise_exception=True)
        role: models.Role = serializer.save()
        log_role_definition_changed(role, before)
        serializer = serializers.RoleDetailsSerializer(instance=role)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Update role descriptions",
        description="Allows staff users to update the multilingual descriptions of a role.",
        request=serializers.RoleDescriptionSerializer,
        responses=serializers.RoleDescriptionSerializer,
        examples=[
            OpenApiExample(
                "Update English and Estonian descriptions",
                value={
                    "description_en": "New English description",
                    "description_et": "Uus kirjeldus eesti keeles",
                },
            )
        ],
    )
    @action(detail=True, methods=["PUT"])
    def update_descriptions(self, request, uuid=None):
        instance: models.Role = self.get_object()
        before = get_role_definition_snapshot(instance)
        serializer = serializers.RoleDescriptionSerializer(instance, data=request.data)
        serializer.is_valid(raise_exception=True)
        role: models.Role = serializer.save()
        log_role_definition_changed(role, before)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Enable a role",
        description="Allows staff users to enable a role, making it available for assignment.",
        request=None,
        responses={200: OpenApiResponse(description="Role enabled successfully.")},
        examples=[
            OpenApiExample(
                "Successful role enable response",
                response_only=True,
                value={"detail": "The role PROJECT.REVIEWER has been enabled"},
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def enable(self, request, uuid=None):
        role: models.Role = self.get_object()
        message = f"The role {role.name} has been enabled"
        if not role.is_active:
            role.is_active = True
            role.save()
            logger.info(message)
            log_role_activation(role, True)
        return Response(
            {"detail": _(message)},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Disable a role",
        description="Allows staff users to disable a role, preventing it from being assigned further. Existing assignments are not affected.",
        request=None,
        responses={200: OpenApiResponse(description="Role disabled successfully.")},
        examples=[
            OpenApiExample(
                "Successful role disable response",
                response_only=True,
                value={"detail": "The role PROJECT.REVIEWER has been disabled"},
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def disable(self, request, uuid=None):
        role: models.Role = self.get_object()
        message = f"The role {role.name} has been disabled"
        if role.is_active:
            role.is_active = False
            role.save()
            logger.info(message)
            log_role_activation(role, False)
        return Response(
            {"detail": _(message)},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Clone a role into an organization",
        description="Staff-only. Creates an organization-private copy of this "
        "role (customer or project scope), bound to the given customer and "
        "usable only within that organization and its projects. Cloning the "
        "same template into the same organization twice is rejected.",
        request=serializers.RoleCloneSerializer,
        responses=serializers.RoleDetailsSerializer,
    )
    @action(detail=True, methods=["post"])
    def clone_to_customer(self, request, uuid=None):
        template: models.Role = self.get_object()
        serializer = serializers.RoleCloneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        role = serializers.clone_role_for_customer(
            template,
            serializer.validated_data["customer"],
            serializer.validated_data.get("description"),
            conceal_template=serializer.validated_data["conceal_template"],
        )
        customer = serializer.validated_data["customer"]
        logger.info(
            "Role %s cloned into customer %s as %s",
            template.name,
            customer.uuid.hex,
            role.name,
        )
        handlers.log_role_definition(
            role,
            "Role {template_name} has been cloned into {customer_name} as "
            "{role_name}. Initiated by: {initiated_by}.",
            event_type=EventType.ROLE_CLONED,
            customer=customer,
            template_name=template.name,
            template_uuid=template.uuid.hex,
            conceal_template=serializer.validated_data["conceal_template"],
        )
        return Response(
            serializers.RoleDetailsSerializer(role, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    clone_to_customer_serializer_class = serializers.RoleCloneSerializer

    @extend_schema(
        summary="Role hygiene report",
        description="Staff-only. Reports roles whose name is not a machine "
        "code, whose scope or organization binding is wrong, that are silently "
        "global, that carry permissions inert for their scope, or that can add "
        "people to a project but not grant the member role. Read-only.",
        responses=serializers.RoleHygieneReportSerializer,
    )
    # IsStaff rather than a local is_staff test: it also rejects a deactivated
    # staff account and a personal access token without the STAFF_ACCESS scope,
    # which a hand-rolled check silently lets through.
    @action(
        detail=False,
        methods=["get"],
        permission_classes=[rf_permissions.IsAuthenticated, IsStaff],
    )
    def hygiene_report(self, request):
        report = hygiene.build_report(models.Role.objects.all())
        return Response(report, status=status.HTTP_200_OK)


class CustomerRoleConcealmentViewSet(ActionsViewSet):
    """Staff-only management of per-organization role concealments (deny-list).

    Concealing a role hides it from the organization's role pickers and blocks
    new grants of it within the organization; existing grants are untouched.
    Deleting a concealment reveals the role again. A lockout guard refuses to
    conceal the last role that can grant access at its own scope.
    """

    if TYPE_CHECKING:
        request: Request  # Anonymous callers may read.

    queryset = models.CustomerRoleConcealment.objects.select_related(
        "role", "content_type"
    ).order_by("role__name")
    serializer_class = serializers.CustomerRoleConcealmentSerializer
    lookup_field = "uuid"
    permission_classes = [IsAdminOrReadOnly]
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.CustomerRoleConcealmentFilter
    disabled_actions = ["update", "partial_update"]

    def get_queryset(self):
        qs = super().get_queryset()
        if not has_staff_access(self.request):
            return qs.none()
        return qs


class RoleAvailabilityViewSet(ActionsViewSet):
    """Staff-only audit / cleanup view over RoleAvailability rows.

    Day-to-day binding management happens elsewhere — through
    OfferingProfile.add_role / remove_role for profile-managed catalogs,
    and through OfferingRoleViewSet for direct per-offering rows. This
    endpoint is for staff to audit the raw bindings (e.g. spot orphans
    left over from manual API calls) and to delete a row out-of-band when
    needed.
    """

    queryset = models.RoleAvailability.objects.select_related(
        "role", "content_type"
    ).order_by("role__name")
    serializer_class = serializers.RoleAvailabilityDetailsSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.RoleAvailabilityFilter
    disabled_actions = ["create", "update", "partial_update"]
    # Enforced by get_queryset: anyone else finds no binding to delete.
    access_declarations = {"destroy": [access.staff()]}

    @access.shows("Every binding to staff; none to anyone else.")
    def get_queryset(self):
        qs = super().get_queryset()
        if not has_staff_access(self.request):
            return qs.none()
        return qs


# Who _user_can_view_scope_team lets through. Change the two together.
TEAM_VIEW_ACCESS = access.custom(
    "Staff and support. Otherwise a caller with an active role on the scope "
    "itself, when the scope is neither an organization nor a project; with a "
    "role granting "
    f"{enums.TEAM_VIEW_PERMISSIONS[enums.TYPE_MAP['customer']].value} on the "
    "scope's organization; or with a role granting "
    f"{enums.TEAM_VIEW_PERMISSIONS[enums.TYPE_MAP['project']].value} on any "
    "project of that organization. For a resource or resource project, also a "
    f"caller with {enums.PermissionEnum.UPDATE_OFFERING.value} on its offering "
    "or on the offering's organization. A view may let in others who oversee "
    "the scope."
)


def _user_can_view_scope_team(user, scope) -> bool:
    """Authorise ``UserRoleMixin.list_users`` against a single scope.

    Returns True iff ``user`` is allowed to enumerate the membership and PII
    of users with roles on ``scope``. The check has two independent paths;
    either is sufficient.

    Consumer-side (any scope type)
        Staff / support, or a caller holding an active ``UserRole`` on the
        scope tree: the scope itself, its enclosing customer, or any project
        under that customer. A role held on a customer counts only if it
        grants ``CUSTOMER.VIEW_TEAM``, and one held on a project only if it
        grants ``PROJECT.VIEW_TEAM`` — so a zero-permission organization role
        (a reader or placeholder) does not expose the member list. A role
        held on the scope itself, when that scope is neither a customer nor a
        project (resource, offering, call, ...), needs no permission.
        Resolved in a single SQL EXISTS.

    Provider-side (only Resource / ResourceProject)
        A caller holding ``UPDATE_OFFERING`` on the offering selling this
        scope, on the offering's customer, or on that customer's service
        provider -- the sources the offering-update gate accepts. This covers
        ``OFFERING.MANAGER`` (offering-scoped), ``CUSTOMER.OWNER`` and
        ``SERVICE_PROVIDER.MANAGER`` (customer- or service-provider-scoped) on
        the provider side. Resolved in a single SQL EXISTS that mirrors the
        consumer-side query.

    Returns False for ``Project`` / ``Customer`` scopes that fail the
    consumer-side check (the provider-side branch is short-circuited via
    ``_get_offering_for_scope`` returning ``None``).
    """
    if not user or user.is_anonymous:
        return False
    if user.is_staff or user.is_support:
        return True

    # Consumer-side: UserRole on the scope, its customer, or any project
    # under that customer. Customer and project rows must carry the matching
    # view-team permission; rows on any other scope type need none.
    def grants_team_view(scope_type):
        return Q(
            role_id__in=models.RolePermission.objects.filter(
                permission=enums.TEAM_VIEW_PERMISSIONS[scope_type].value
            ).values("role_id")
        )

    customer_type = enums.TYPE_MAP["customer"]
    project_type = enums.TYPE_MAP["project"]
    scope_type = (scope._meta.app_label, scope._meta.model_name)
    q = Q(pk__in=[])
    if scope_type not in enums.TEAM_VIEW_PERMISSIONS:
        q |= Q(
            content_type__app_label=scope_type[0],
            content_type__model=scope_type[1],
            object_id=scope.id,
        )
    customer = get_scope_customer(scope)
    if customer is not None:
        q |= Q(
            grants_team_view(customer_type),
            content_type__app_label=customer_type[0],
            content_type__model=customer_type[1],
            object_id=customer.id,
        )
        project_model = core_hooks.get_project_model()
        if project_model is not None:
            q |= Q(
                grants_team_view(project_type),
                content_type__app_label=project_type[0],
                content_type__model=project_type[1],
                object_id__in=project_model.objects.filter(
                    customer_id=customer.id
                ).values_list("id", flat=True),
            )
    if models.UserRole.objects.filter(user=user, is_active=True).filter(q).exists():
        return True

    # Provider-side: caller manages the offering selling this scope.
    # Only Resource and ResourceProject scopes have an offering — Project
    # and Customer scopes fall through and the function returns False.
    # Accept UPDATE_OFFERING on the offering itself (OFFERING.MANAGER role),
    # on the offering's customer (CUSTOMER.OWNER / SERVICE_PROVIDER.MANAGER
    # roles) or on that customer's ServiceProvider, where
    # ServiceProviderViewSet.add_user grants a service provider manager --
    # the sources marketplace's OFFERING_ADMIN_SOURCES lets update the
    # offering. Folded into a single SQL EXISTS to mirror the consumer-side
    # query above.
    offering = _get_offering_for_scope(scope)
    if offering is None:
        return False
    offering_ct = ContentType.objects.get_for_model(type(offering))
    provider_q = Q(content_type=offering_ct, object_id=offering.id)
    if offering.customer_id:
        customer_model = core_hooks.get_customer_model()
        if customer_model is not None:
            customer_ct = ContentType.objects.get_for_model(customer_model)
            provider_q |= Q(content_type=customer_ct, object_id=offering.customer_id)
        # By app label, as waldur_core cannot import marketplace models.
        service_provider_model = apps.get_model("marketplace", "ServiceProvider")
        provider_q |= Q(
            content_type=ContentType.objects.get_for_model(service_provider_model),
            object_id__in=service_provider_model.objects.filter(
                customer_id=offering.customer_id
            ).values("id"),
        )
    return (
        models.UserRole.objects.filter(
            user=user,
            is_active=True,
            role__permissions__permission=enums.PermissionEnum.UPDATE_OFFERING.value,
        )
        .filter(provider_q)
        .exists()
    )


def _get_offering_for_scope(scope):
    """Return the marketplace.Offering that sells this scope, or None.

    For ``Resource`` the offering is direct; for ``ResourceProject`` it's
    one hop through ``resource``. Other scope types have no provider-side
    offering in the marketplace sense.

    Duck-typed on purpose — ``waldur_core.permissions`` cannot import from
    ``waldur_mastermind.marketplace`` without violating the core/mastermind
    layering. The assumption "any scope with a `.offering` attribute is a
    marketplace Resource (or with `.resource.offering`, a ResourceProject)"
    holds today; if a future scope type adds an unrelated `.offering`
    attribute, this gate would falsely accept its callers.
    """
    offering = getattr(scope, "offering", None)
    if offering is None:
        resource = getattr(scope, "resource", None)
        if resource is not None:
            offering = getattr(resource, "offering", None)
    return offering


class UserRoleMixin(_ViewSetBase):
    """Mixin to provide user role management functionality for viewsets."""

    # The actions check in their body, and the serializers they validate
    # with, so that they hold whatever permission classes the view runs.
    access_declarations = {
        "list_users": [TEAM_VIEW_ACCESS],
        "add_user": [serializers.GRANT_ROLE_ACCESS],
        "update_user": [serializers.UPDATE_ROLE_ACCESS],
        "delete_user": [serializers.REVOKE_ROLE_ACCESS],
    }

    def can_view_scope_team(self, user, scope) -> bool:
        """Authorise list_users / team listing for ``scope``.

        Override in a viewset to add scope-specific authorisation paths
        (e.g. a role held on a parent object the core walk does not reach).
        """
        return _user_can_view_scope_team(user, scope)

    def get_role_management_parents(self, scope) -> list:
        """Objects above ``scope``, other than its organization, on which the
        permission to grant, change or revoke roles in ``scope`` counts as if
        held on ``scope`` itself.

        None by default.
        """
        return []

    def can_manage_role_by_oversight(self, scope, role, request) -> bool:
        """Whether the requester may grant, update or revoke ``role`` in
        ``scope`` without the scope's team permission, because they oversee
        the scope.

        Refused everywhere by default.
        """
        return False

    @extend_schema(
        summary="List users and their roles in a scope",
        description="Retrieves a list of users who have a role within a specific scope (e.g., a project or an organization). The list can be filtered by user details or role.",
        parameters=[
            OpenApiParameter(
                name="user",
                type=uuid.UUID,
                location=OpenApiParameter.QUERY,
                description="User UUID",
                extensions={"x-waldur-operation-id": "users_retrieve"},
            ),
            OpenApiParameter(
                name="user_url",
                type=str,
                location=OpenApiParameter.QUERY,
                description="User URL",
            ),
            OpenApiParameter(
                name="username",
                type=str,
                location=OpenApiParameter.QUERY,
                description="User username",
            ),
            OpenApiParameter(
                name="full_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="User full name",
            ),
            OpenApiParameter(
                name="native_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="User native name",
            ),
            OpenApiParameter(
                name="user_slug",
                type=str,
                location=OpenApiParameter.QUERY,
                description="User slug",
            ),
            OpenApiParameter(
                name="role",
                type=_string_array_schema(),
                location=OpenApiParameter.QUERY,
                description="Role UUID or name. Repeat to filter by several roles.",
                extensions={"x-waldur-operation-id": "roles_retrieve"},
            ),
            OpenApiParameter(
                name="role_template",
                type=_string_array_schema(),
                location=OpenApiParameter.QUERY,
                description=(
                    "Role name. Matches that role and organization copies of it. "
                    "Repeat to match several. Omit to leave the role filter unchanged."
                ),
            ),
            OpenApiParameter(
                name="search_string",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Search string for user",
            ),
            OpenApiParameter(
                "field",
                _string_array_schema(),
                OpenApiParameter.QUERY,
                enum=serializers.UserRoleDetailsSerializer.Meta.fields,
                description="Fields to include in response",
            ),
            OpenApiParameter(
                "o",
                _string_array_schema(),
                OpenApiParameter.QUERY,
                enum=[
                    "username",
                    "full_name",
                    "native_name",
                    "email",
                    "expiration_time",
                    "created",
                    "role",
                ],
                description="Ordering fields",
            ),
        ],
        responses=serializers.UserRoleDetailsSerializer(many=True),
        filters=False,
        examples=[
            OpenApiExample(
                "Example user role list response",
                response_only=True,
                value=[
                    {
                        "uuid": "a7e6b0a29a434d2889273c5240217a26",
                        "created": "2023-10-26T10:00:00Z",
                        "expiration_time": "2024-12-31T23:59:59Z",
                        "role_name": "PROJECT.ADMIN",
                        "role_uuid": "d8c2d5852d434937985392d24249b6d3",
                        "user_email": "alice@example.com",
                        "user_full_name": "Alice Smith",
                        "user_username": "alice",
                        "user_uuid": "8f20242b638743b18a485f81ac685e13",
                        "user_image": None,
                        "created_by_full_name": "Bob Johnson",
                        "created_by_uuid": "b4e4c2f1a6f24a8d8e4c2f1a6f24a8d8",
                        "grant_reason": "",
                    }
                ],
            )
        ],
    )
    @count_action
    @action(detail=True, methods=["GET"])
    def list_users(self, request, uuid=None):
        scope = self.get_object()
        if not self.can_view_scope_team(request.user, scope):
            raise PermissionDenied(
                "You do not have permission to list team members of this scope."
            )
        self.validate_user_roles_query(scope, request)
        user_uuid = request.query_params.get("user")

        user = None
        if user_uuid and is_uuid_like(user_uuid):
            try:
                user = User.objects.get(uuid=user_uuid)
            except User.DoesNotExist:
                pass
        if hasattr(self, "get_user_roles_queryset"):
            queryset = cast(
                "Callable[..., QuerySet[models.UserRole]]",
                self.get_user_roles_queryset,
            )(scope, user)
        else:
            queryset = get_permissions(scope, user)

        kwargs = DjangoFilterBackend().get_filterset_kwargs(request, queryset, self)
        filterset = UserPermissionFilter(**kwargs)

        if not filterset.is_valid():
            raise django_filters_utils.translate_validation(filterset.errors)

        queryset = filterset.qs

        # A scope's Team tab may request several roles at once (e.g. the call
        # team lists both call managers and panel members), sent as a repeated
        # "role" query param. getlist honours all of them; a single value is
        # simply a list of one, so callers passing one role are unaffected.
        roles = request.query_params.getlist("role")
        # Separate from "role": that parameter is an exact row match. This one
        # also matches organization copies, so a caller can ask for
        # PROJECT.MANAGER without listing every copy. Callers that omit it are
        # unchanged.
        role_templates = request.query_params.getlist("role_template")
        search_string = request.query_params.get("search_string")
        if search_string:
            queryset = queryset.filter(
                Q(user__first_name__icontains=search_string)
                | Q(user__last_name__icontains=search_string)
                | Q(user__email__icontains=search_string)
                | Q(user__username__icontains=search_string)
            ).distinct()
        if roles:
            uuid_roles = [role for role in roles if is_uuid_like(role)]
            name_roles = [role for role in roles if not is_uuid_like(role)]
            role_query = Q()
            if uuid_roles:
                role_query |= Q(role__uuid__in=uuid_roles)
            if name_roles:
                role_query |= Q(role__name__in=name_roles)
            queryset = queryset.filter(role_query)
        if role_templates:
            queryset = queryset.filter(
                Q(role__name__in=role_templates)
                | Q(role__template__name__in=role_templates)
            )
        queryset = self.paginate_queryset(queryset)
        if request.method == "HEAD":
            # Count-only request (the `_count` companion): the X-Result-Count
            # header is set from the paginator, so skip serialising the page.
            return self.get_paginated_response([])
        serializer = self.get_list_users_serializer(queryset, scope)
        data = self.filter_user_roles_representation(serializer.data, scope, request)
        return self.get_paginated_response(data)

    def validate_user_roles_query(self, scope, request):
        """Hook for subclasses to refuse list_users query parameters the viewer
        may not use (e.g. searching by an attribute concealed from them).
        Default: every parameter is allowed."""

    def get_list_users_serializer(self, queryset, scope):
        """Hook for subclasses to serialise the list_users page with a richer
        serializer (e.g. adding the user attributes a service provider may
        see). Its schema must be declared on the subclass's list_users too.
        Default: the role details every scope's team listing returns."""
        return serializers.UserRoleDetailsSerializer(
            queryset, many=True, context={"request": self.request}
        )

    def can_see_grant_reasons(self, request, scope) -> bool:
        """Whether the viewer sees why other members' roles were granted.

        A grant's reason may name a contract or another private arrangement,
        so it is shown to those who manage the team -- staff, support, and
        holders of the scope's add-member permission on its organization, on
        the scope or on a management parent -- and not to everyone who may
        list the team. Override to admit more (e.g. those overseeing it).
        """
        user = request.user
        if user.is_staff or user.is_support:
            return True
        permission = get_create_permission(scope)
        return has_permission(
            request, permission, get_scope_customer(scope)
        ) or has_scope_team_permission(
            request, permission, scope, self.get_role_management_parents(scope)
        )

    def filter_user_roles_representation(self, data, scope, request):
        """Hook for subclasses to redact fields from the list_users payload
        (e.g. hide role expiration from reviewers); call super() first.
        Default: blank the reasons of other members' grants for a viewer who
        does not manage the team (see :meth:`can_see_grant_reasons`). Blank
        rather than dropped, so a hidden reason reads as no reason and the
        field keeps its schema."""
        own_uuid = request.user.uuid.hex
        others_with_reason = [
            item
            for item in data
            if item.get("grant_reason")
            and (
                item.get("user_uuid") is None
                or uuid.UUID(str(item["user_uuid"])).hex != own_uuid
            )
        ]
        # Most teams carry no reasons: then there is nothing to hide and no
        # need to look up the viewer's authority.
        if others_with_reason and not self.can_see_grant_reasons(request, scope):
            for item in others_with_reason:
                item["grant_reason"] = ""
        return data

    @extend_schema(
        summary="Grant a role to a user",
        description="Assigns a specific role to a user within the current scope. An optional expiration time for the role can be set, and an optional reason recording why it is granted (e.g. the signed contract it rests on), which is kept on the grant and in the audit event.",
        request=serializers.UserRoleCreateSerializer,
        responses={
            201: serializers.UserRoleExpirationTimeSerializer,
            400: OpenApiResponse(
                description="Validation error, for example when trying to add a user to a terminated project."
            ),
        },
        examples=[
            OpenApiExample(
                "Grant project admin role until end of year",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "PROJECT.ADMIN",
                    "expiration_time": "2024-12-31",
                },
            ),
            OpenApiExample(
                "Grant a call reviewer role with the contract it rests on",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "CALL.REVIEWER",
                    "reason": "Contract EHPC-2026-123 signed on 2026-12-01",
                },
            ),
            OpenApiExample(
                "Successful role grant response",
                response_only=True,
                status_codes=[201],
                value={"expiration_time": "2024-12-31T00:00:00Z"},
            ),
            OpenApiExample(
                "Example validation error",
                response_only=True,
                status_codes=[400],
                value={
                    "non_field_errors": [
                        "Cannot manage team members for terminated projects."
                    ]
                },
            ),
        ],
    )
    @action(detail=True, methods=["POST"])
    def add_user(self, request, uuid=None):
        scope = self.get_object()
        validate_scope_not_soft_deleted(scope)

        serializer = serializers.UserRoleCreateSerializer(
            data=request.data,
            context={"scope": scope, "request": request, "view": self},
        )
        serializer.is_valid(raise_exception=True)

        target_user = serializer.validated_data["user"]
        role = serializer.validated_data["role"]
        expiration_time = serializer.validated_data.get("expiration_time")
        reason = serializer.validated_data.get("reason")

        perm = add_user(
            scope,
            target_user,
            role,
            created_by=request.user,
            expiration_time=expiration_time,
            # Kept on the grant, out of the audit event: event feeds reach
            # members who may not see why others' roles were granted.
            grant_reason=reason or "",
        )
        return Response(
            status=status.HTTP_201_CREATED,
            data={"expiration_time": perm.expiration_time},
        )

    @extend_schema(
        summary="Update a user's role expiration",
        description="Updates the expiration time for a user's existing role in the current scope. This is useful for extending or shortening the duration of a permission. To make a role permanent, set expiration_time to null. An optional reason replaces the one stored on the grant (e.g. a renewed contract); without one the grant keeps its reason.",
        request=serializers.UserRoleUpdateSerializer,
        responses={200: serializers.UserRoleExpirationTimeSerializer},
        examples=[
            OpenApiExample(
                "Extend role until mid-2025",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "PROJECT.ADMIN",
                    "expiration_time": "2025-06-30",
                },
            ),
            OpenApiExample(
                "Make a role permanent",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "PROJECT.ADMIN",
                    "expiration_time": None,
                },
            ),
            OpenApiExample(
                "Record the contract a reviewer's access now rests on",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "CALL.REVIEWER",
                    "expiration_time": "2027-06-30",
                    "reason": "Contract EHPC-2027-045 signed on 2027-01-10",
                },
            ),
            OpenApiExample(
                "Successful role update response",
                response_only=True,
                status_codes=[200],
                value={"expiration_time": "2025-06-30T00:00:00Z"},
            ),
        ],
    )
    @action(detail=True, methods=["POST"])
    def update_user(self, request, uuid=None):
        scope = self.get_object()
        validate_scope_not_soft_deleted(scope)

        serializer = serializers.UserRoleUpdateSerializer(
            data=request.data,
            context={"scope": scope, "request": request, "view": self},
        )
        serializer.is_valid(raise_exception=True)

        target_user = serializer.validated_data["user"]
        role = serializer.validated_data["role"]
        expiration_time = serializer.validated_data.get("expiration_time")

        perm = update_user(
            scope,
            target_user,
            role,
            expiration_time=expiration_time,
            current_user=request.user,
            grant_reason=serializer.validated_data.get("reason"),
        )
        return Response(
            status=status.HTTP_200_OK, data={"expiration_time": perm.expiration_time}
        )

    @extend_schema(
        summary="Revoke a role from a user",
        description="Removes a specific role from a user within the current scope. This effectively revokes their permissions associated with that role.",
        request=serializers.UserRoleDeleteSerializer,
        responses={200: OpenApiResponse(description="Role revoked successfully.")},
        examples=[
            OpenApiExample(
                "Revoke project admin role from user",
                request_only=True,
                value={
                    "user": "8f20242b638743b18a485f81ac685e13",
                    "role": "PROJECT.ADMIN",
                },
            )
        ],
    )
    @action(detail=True, methods=["POST"])
    def delete_user(self, request, uuid=None):
        scope = self.get_object()
        validate_scope_not_soft_deleted(scope)

        serializer = serializers.UserRoleDeleteSerializer(
            data=request.data,
            context={"scope": scope, "request": request, "view": self},
        )
        # One transaction for check and write, so a guard that locks the scope
        # while validating (e.g. to keep a last holder) holds it until the
        # revocation is stored.
        with transaction.atomic():
            serializer.is_valid(raise_exception=True)

            target_user = serializer.validated_data["user"]
            role = serializer.validated_data["role"]

            delete_user(
                scope,
                target_user,
                role,
                request.user,
                reason="Manual user removal via delete_user API endpoint",
            )
        return Response(status=status.HTTP_200_OK)


class GlobalUserRoleViewSet(ActionsViewSet):
    """Staff assignments of site-wide roles.

    The site scope is one row, so this list is the whole site team.
    A role scoped to an organization or another object is rejected here;
    those grants stay on that object's add-user action.
    """

    queryset = models.UserRole.objects.all()
    serializer_class = serializers.UserRoleDetailsSerializer
    create_serializer_class = serializers.GlobalUserRoleCreateSerializer
    lookup_field = "uuid"
    permission_classes = (PATScopeAwareIsAdminUser,)
    disabled_actions = ["update", "partial_update"]

    def get_queryset(self):
        global_ct = ContentType.objects.get_by_natural_key(*enums.TYPE_MAP["global"])
        return (
            super()
            .get_queryset()
            .filter(content_type=global_ct, is_active=True)
            .select_related("user", "role", "created_by")
        )

    @extend_schema(
        summary="Grant a site-wide role",
        description=(
            "Staff assigns a global role to a user. The role's content type "
            "must be global. An optional expiration time can be set, and an "
            "optional reason, which is stored on the grant."
        ),
        request=serializers.GlobalUserRoleCreateSerializer,
        responses={201: serializers.UserRoleDetailsSerializer},
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        output = serializers.UserRoleDetailsSerializer(
            serializer.instance, context={"request": request}
        )
        return Response(output.data, status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        data = serializer.validated_data
        serializer.instance = add_user(
            data["scope"],
            data["user"],
            data["role"],
            created_by=self.request.user,
            expiration_time=data.get("expiration_time"),
            grant_reason=data.get("reason") or "",
        )

    def perform_destroy(self, instance):
        instance.revoke(
            self.request.user,
            reason="Manual user removal via global user role API",
        )


def _check_grant_permission(request, user_role, permission_getter):
    """Authorise revoke/restore of ``user_role`` mirroring the scope-based team
    management checks: the caller must hold the relevant permission on either
    the role's customer or the scope itself. Staff bypass via
    :func:`has_permission`."""
    scope = user_role.scope
    if scope is None:
        raise ValidationError("Role scope is not available.")
    permission = permission_getter(scope)
    customer = get_scope_customer(scope)
    if customer is not None and has_permission(request, permission, customer):
        return
    if has_permission(request, permission, scope):
        return
    raise PermissionDenied()


def _grant_permission_description(permissions):
    return access.custom(
        "Staff, or a holder of the team permission for the grant's scope "
        f"type ({permissions}, ...) on the scope or on its organization, among "
        "the grants the caller sees."
    )


@access.describes(
    _grant_permission_description(
        f"{enums.PermissionEnum.DELETE_CUSTOMER_PERMISSION.value}, "
        f"{enums.PermissionEnum.DELETE_PROJECT_PERMISSION.value}, "
        f"{enums.PermissionEnum.DELETE_OFFERING_PERMISSION.value}"
    ),
    needs_object=True,
)
def can_revoke_user_role(request, view, obj=None):
    if obj is not None:
        _check_grant_permission(request, obj, get_delete_permission)


@access.describes(
    _grant_permission_description(
        f"{enums.PermissionEnum.CREATE_CUSTOMER_PERMISSION.value}, "
        f"{enums.PermissionEnum.CREATE_PROJECT_PERMISSION.value}, "
        f"{enums.PermissionEnum.CREATE_OFFERING_PERMISSION.value}"
    ),
    needs_object=True,
)
def can_restore_user_role(request, view, obj=None):
    if obj is not None:
        _check_grant_permission(request, obj, get_create_permission)


def filter_user_permissions_by_ip_address(
    qs: QuerySet[models.UserRole], user_ip: str | None
):
    customer_model = core_hooks.get_customer_model()
    project_model = core_hooks.get_project_model()
    if customer_model is None or project_model is None:
        return qs.none()

    visible_customers_ids = core_hooks.filter_customer_by_ip_address(user_ip)
    invisible_customers_ids = customer_model.objects.exclude(
        id__in=visible_customers_ids
    ).values_list("id", flat=True)
    invisible_project_ids = project_model.objects.filter(
        customer_id__in=invisible_customers_ids
    ).values_list("id", flat=True)
    return qs.exclude(
        content_type=ContentType.objects.get_by_natural_key("structure", "customer"),
        object_id__in=invisible_customers_ids,
    ).exclude(
        content_type=ContentType.objects.get_by_natural_key("structure", "project"),
        object_id__in=invisible_project_ids,
    )


@extend_schema_view(
    list=extend_schema(
        summary="List user permissions",
        description="Get a list of all permissions for the current user. Staff and support users can view all user permissions. The list can be filtered by user, scope, role, etc. By default only active grants are returned; staff and support can pass show_inactive=true to include revoked grants (the full history).",
        parameters=[
            OpenApiParameter(
                "show_inactive",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Staff/support only. Include revoked (inactive) "
                "role grants in addition to active ones. Ignored for other "
                "users, who only ever see their own active roles.",
            ),
        ],
        examples=[
            OpenApiExample(
                "Example user permission list response",
                response_only=True,
                value=[
                    {
                        "user_uuid": "8f20242b638743b18a485f81ac685e13",
                        "user_name": "Alice Smith",
                        "user_slug": "alice-smith",
                        "created": "2023-10-26T10:00:00Z",
                        "expiration_time": "2024-12-31T23:59:59Z",
                        "created_by_full_name": "Bob Johnson",
                        "created_by_username": "bob",
                        "role_name": "PROJECT.ADMIN",
                        "role_description": "Project administrator with full control over the project.",
                        "role_uuid": "d8c2d5852d434937985392d24249b6d3",
                        "scope_type": "project",
                        "scope_uuid": "c81f33f1b4094a319e1fe1a3d5ca76a5",
                        "scope_name": "Cloud Storage Project",
                        "customer_uuid": "b7e4501a1c6a4f91807d79b932408c62",
                        "customer_name": "MegaCorp",
                    }
                ],
            )
        ],
    ),
    retrieve=extend_schema(
        summary="Get permission details",
        description="Retrieve the details of a specific user permission grant by its UUID.",
        examples=[
            OpenApiExample(
                "Example user permission detail response",
                response_only=True,
                value={
                    "user_uuid": "8f20242b638743b18a485f81ac685e13",
                    "user_name": "Alice Smith",
                    "user_slug": "alice-smith",
                    "created": "2023-10-26T10:00:00Z",
                    "expiration_time": "2024-12-31T23:59:59Z",
                    "created_by_full_name": "Bob Johnson",
                    "created_by_username": "bob",
                    "role_name": "PROJECT.ADMIN",
                    "role_description": "Project administrator with full control over the project.",
                    "role_uuid": "d8c2d5852d434937985392d24249b6d3",
                    "scope_type": "project",
                    "scope_uuid": "c81f33f1b4094a319e1fe1a3d5ca76a5",
                    "scope_name": "Cloud Storage Project",
                    "customer_uuid": "b7e4501a1c6a4f91807d79b932408c62",
                    "customer_name": "MegaCorp",
                },
            )
        ],
    ),
)
class UserPermissionViewSet(ReadOnlyModelViewSet):
    if TYPE_CHECKING:
        # View requires authentication; narrow DRF Request to UserRequest.
        request: UserRequest  # ty: ignore[incompatible-mutable-override]

    queryset = models.UserRole.objects.select_related(
        "user", "role", "created_by", "revoked_by"
    )
    serializer_class = serializers.PermissionSerializer
    lookup_field = "uuid"
    permission_classes = (rf_permissions.IsAuthenticated, ActionsPermission)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.UserPermissionFilter
    revoke_permissions = [can_revoke_user_role]
    restore_permissions = [can_restore_user_role]

    @access.shows(
        "Every grant to staff and support, the list only active ones unless "
        "show_inactive=true. Anyone else sees their own active grants, except "
        "those on an organization, or a project of one, that limits portal "
        "access to networks the caller's address is outside, or whose address "
        "cannot be determined."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            # In the list, revoked (inactive) grants are hidden by default to
            # preserve the historical behaviour of this endpoint; opt in to the
            # full history (active + revoked) with show_inactive=true, and the
            # is_active filterset param can narrow it further if needed. Detail
            # lookups (retrieve plus the revoke/restore actions) always operate
            # on the full set so a revoked grant can be fetched and restored.
            show_inactive = self.request.query_params.get("show_inactive") == "true"
            if self.action == "list" and not show_inactive:
                qs = qs.filter(is_active=True)
            return qs
        # Other users only ever see their own currently active roles.
        qs = qs.filter(user=user, is_active=True).distinct()
        # None, an address that could not be determined, is outside every
        # subnet rather than exempt from them.
        return filter_user_permissions_by_ip_address(qs, get_ip_address(self.request))

    @extend_schema(
        summary="Revoke a user role",
        description="Revokes a specific user role grant, deactivating the "
        "associated permissions immediately.",
        request=serializers.UserRolePermissionActionSerializer,
        responses={200: OpenApiResponse(description="Role revoked successfully.")},
    )
    @action(detail=True, methods=["post"])
    def revoke(self, request, uuid=None):
        user_role = self.get_object()
        serializer = serializers.UserRolePermissionActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not user_role.is_active:
            raise ValidationError("Role is already revoked.")
        reason = (
            serializer.validated_data.get("reason") or "Manual role removal via API"
        )
        user_role.revoke(current_user=request.user, reason=reason)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="Restore a revoked user role",
        description="Restores a previously revoked user role grant, "
        "reinstating the associated permissions immediately. Restoring a "
        "role whose scope (e.g. a project) has been soft-deleted is not "
        "allowed. reason says why it is restored, for the audit event; "
        "grant_reason, when given, replaces the reason stored on the grant, "
        "which otherwise keeps the one it was first made for.",
        request=serializers.UserRoleRestoreSerializer,
        responses={200: OpenApiResponse(description="Role restored successfully.")},
    )
    @action(detail=True, methods=["post"])
    def restore(self, request, uuid=None):
        user_role = self.get_object()
        serializer = serializers.UserRoleRestoreSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validate_scope_not_soft_deleted(user_role.scope)
        if user_role.is_active:
            raise ValidationError("Role is already active.")
        # A revoked grant may have been superseded by a fresh grant of the
        # same role on the same scope (add_user always creates a new row).
        # Restoring the old one would leave two active grants for the same
        # (user, role, scope), so refuse when an equivalent is already active.
        if models.UserRole.objects.filter(
            user=user_role.user,
            role=user_role.role,
            content_type=user_role.content_type,
            object_id=user_role.object_id,
            is_active=True,
        ).exists():
            raise ValidationError("An active grant for this role already exists.")
        user_role.restore(
            current_user=request.user,
            reason=serializer.validated_data.get("reason")
            or "Manual role restore via API",
            grant_reason=serializer.validated_data.get("grant_reason"),
        )
        return Response(status=status.HTTP_200_OK)
