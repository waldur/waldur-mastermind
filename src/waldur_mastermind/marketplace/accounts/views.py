import logging
import traceback

import httpx
from cryptography.fernet import InvalidToken
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
)
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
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
    mixins,
    status,
)
from rest_framework import permissions as rf_permissions
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.mixins import ReviewerChecklistMixin, UserChecklistMixin
from waldur_core.configuration import config
from waldur_core.core import access, encryption, reauthentication
from waldur_core.core import models as core_models
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.auth_utils import is_pat_auth
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.permissions import has_support_access
from waldur_core.core.serializers import StatusSerializer
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers,
    get_connected_customers_by_permission,
    get_connected_projects,
    get_connected_projects_by_permission,
    get_visible_users,
)
from waldur_mastermind.marketplace import utils
from waldur_mastermind.marketplace.accounts import filters as accounts_filters
from waldur_mastermind.marketplace.accounts import log as accounts_log
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import provider_accounts
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import (
    service_accounts as accounts_service_accounts,
)
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts import warnings as account_warnings
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog.permissions import (
    OFFERING_SEEN_ACCESS,
    SERVICE_PROVIDER_SOURCES,
    on_url_service_provider,
)
from waldur_mastermind.marketplace.catalog.views import SERVICE_PROVIDER_UUID
from waldur_mastermind.marketplace.enums import (
    CourseAccountState,
    OfferingStates,
    OfferingUserStates,
    ResourceStates,
    RobotAccountStates,
    ServiceAccountState,
)
from waldur_mastermind.marketplace.filter_mixins import OFFERING_USER_FACETS
from waldur_mastermind.marketplace.managers import (
    get_connected_offerings,
    get_connected_serviceproviders,
)
from waldur_mastermind.marketplace.posix import glauth as posix_glauth
from waldur_mastermind.marketplace.posix import (
    ids as posix_ids,
)
from waldur_mastermind.marketplace.posix import (
    maintenance as posix_maintenance,
)
from waldur_mastermind.marketplace.posix import project_groups
from waldur_mastermind.marketplace.posix import serializers as posix_serializers
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    provider_consumer_queries as resources_provider_consumer_queries,
)


def validate_offering_username_generation_policy(offering):
    service_provider_policy = utils.UsernameGenerationPolicy.SERVICE_PROVIDER.value
    if (
        offering.resolve_account_setting("username_generation_policy")
        == service_provider_policy
    ):
        raise rf_exceptions.ValidationError(
            _(
                f"Invalid generation policy service_provider_policy {service_provider_policy}"
            )
        )


logger = logging.getLogger(__name__)


# What get_allowed_offering_users_for_user leaves, as OfferingUsersViewSet
# calls it. Change the two together.
OFFERING_USERS_VISIBLE_TO_USER = (
    "On offerings that let the service provider create offering accounts: the "
    "caller's own accounts; every account on offerings of organizations and "
    "service providers where the caller holds a role, and on offerings they "
    "hold a role on; and accounts of users who hold a role in an organization "
    "or project the caller can see, on offerings of organizations where the "
    "caller holds a role on the organization or one of its projects, or of "
    "those organizations' organization groups. Identity managers also see the "
    "accounts of users active in the ISDs they manage. List and retrieve hide "
    "other users' accounts on offerings with active terms of service that the "
    "user has not accepted when ENFORCE_USER_CONSENT_FOR_OFFERINGS is on, and "
    "those of users with an incomplete profile when "
    "ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS is on. Staff and support see "
    "all, without that hiding."
)


# Actions that read offering accounts, to which the consent and profile
# completeness rules apply: an account they hide must stay hidden from every
# read, not only from list and retrieve. Writes are not narrowed, so that a
# service provider can still move a hidden account through its lifecycle.
OFFERING_USER_READ_ACTIONS = (
    "list",
    "retrieve",
    "posix_groups",
    "posix_allocations",
    "posix_identities",
)


def get_allowed_offering_users_for_user(
    request_user, include_consent_filtering=False, action=None
):
    """
    Get the queryset of OfferingUsers that the current user is allowed to see.
    This implements the shared permission logic used by both OfferingUsersViewSet
    and OfferingUserChecklistCompletionsViewSet.

    Args:
        request_user: The current user making the request
        include_consent_filtering: Whether to apply consent filtering
        action: The action being performed (for consent filtering)
    """
    queryset = accounts_models.OfferingUser.objects.all()

    if request_user.is_staff or request_user.is_support:
        # Staff and support users see all OfferingUsers without any filtering
        return queryset

    visible_users = get_visible_users(request_user)
    managed_customers = get_connected_customers(request_user)
    managed_projects = get_connected_projects(request_user)
    nested_customers = structure_models.Project.objects.filter(
        id__in=managed_projects
    ).values_list("customer_id", flat=True)
    visible_customers = managed_customers.union(nested_customers)
    visible_organization_groups = structure_models.Customer.objects.filter(
        id__in=visible_customers
    ).values_list("organization_groups__id", flat=True)
    # Resolve M2M-via-organization_groups to a flat set of offering ids so that
    # the outer query does not need a LEFT JOIN on
    # marketplace_offering_organization_groups (which forces SELECT DISTINCT
    # over the wide OfferingUser/Offering/User column set).
    offerings_via_organization_groups = catalog_models.Offering.objects.filter(
        organization_groups__in=visible_organization_groups
    ).values("id")

    # Build base visibility conditions
    managed_offerings = get_connected_offerings(request_user)
    # A service provider manager holds their role on the ServiceProvider, not
    # on its customer, so managed_customers misses them. Resolved to customer
    # ids so the outer query needs no join through the reverse one-to-one.
    managed_provider_customers = catalog_models.ServiceProvider.objects.filter(
        id__in=get_connected_serviceproviders(request_user)
    ).values("customer_id")

    base_visibility_q = (
        Q(user=request_user)
        | (
            # service provider can see all records related to managed offerings
            # but only for users with active consent
            (Q(offering__customer__in=managed_customers) | Q(user__in=visible_users))
            & (
                # only offerings managed by customer where the current user has a role
                Q(offering__customer__id__in=visible_customers)
                |
                # only offerings from organization_groups including the current user's customers
                Q(offering__id__in=offerings_via_organization_groups)
            )
        )
        | (
            # offering managers can see all offering users on offerings they manage
            Q(offering__id__in=managed_offerings)
        )
        | Q(offering__customer_id__in=managed_provider_customers)
    )

    # Identity managers can see OfferingUsers whose linked user's active_isds
    # overlap with the manager's managed_isds (mirrors event delivery logic)
    if request_user.is_identity_manager and request_user.managed_isds:
        identity_manager_q = Q()
        for isd in request_user.managed_isds:
            identity_manager_q |= Q(user__active_isds__contains=[isd])
        base_visibility_q = base_visibility_q | identity_manager_q

    queryset = queryset.filter(
        # Exclude offerings with disabled OfferingUsers feature
        Q(offering__plugin_options__service_provider_can_create_offering_user=True)
        & base_visibility_q
    ).distinct()

    if (
        include_consent_filtering
        and config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
        and action in OFFERING_USER_READ_ACTIONS
    ):
        # Show if offering has no terms of service or user has active consent
        queryset = queryset.filter(
            Q(user=request_user)
            | ~Q(offering__terms_of_service_configs__is_active=True)
            | Q(
                user__offering_consents__offering=F("offering"),
                user__offering_consents__revocation_date__isnull=True,
            )
        )

    if (
        config.ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS
        and action in OFFERING_USER_READ_ACTIONS
    ):
        incomplete_q = accounts_utils.build_incomplete_profile_q()
        # Exclude incomplete profiles, but NOT for user's own records
        queryset = queryset.exclude(~Q(user=request_user) & incomplete_q)

    return queryset


def refuse_deletion_ack_on_live_account(offering_user):
    """A deletion acknowledgement for an account that has since come back is a 409.

    The member may regain access while the provider is still tearing the
    account down: the row is restored to a live state, and the provider's
    ``set_deleting`` / ``set_deleted`` then arrives for a deletion that no
    longer stands. Accepting it would end a live account deleted; a 400 would
    read as a malformed request. A conflict tells the provider to re-read the
    account and re-enable rather than remove it.

    Only OK counts -- the state a restored account lands in. An acknowledgement
    against a creation-phase state (including a provider-named account that a
    restore asked for again) is refused as an ordinary invalid transition (400).
    """
    if offering_user.state == OfferingUserStates.OK:
        raise IncorrectStateException(
            _(
                "The account was restored after its deletion was requested and is "
                "live again; the deletion no longer stands. Re-read the account "
                "and keep it enabled."
            )
        )


def validate_offering_user_state_transition(valid_states, target_state_name):
    """Create a validator for offering user state transitions that returns HTTP 400."""

    def validator(offering_user):
        if offering_user.state not in valid_states:
            states_names = dict(OfferingUserStates.CHOICES)
            valid_states_names = [str(states_names[state]) for state in valid_states]
            raise ValidationError(
                {
                    "detail": f"Cannot transition to {target_state_name} from current state: {offering_user.state}. "
                    f"Valid states for operation: {', '.join(valid_states_names)}."
                }
            )

    return validator


@extend_schema_view(
    list=extend_schema(
        summary="List offering users",
        description="Returns a paginated list of users associated with offerings. The visibility of users depends on the role of the authenticated user. Staff and support can see all users. Service providers can see users of their offerings if the user has consented. Regular users can only see their own offering-user records.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an offering user",
        description="Returns the details of a specific offering-user link. Visibility follows the same rules as the list view.",
    ),
    create=extend_schema(
        summary="Create an offering user",
        description="Associates a user with a specific offering, creating an offering-specific user account. This is typically done by a service provider.",
        request=accounts_serializers.OfferingUserSerializer,
        responses={201: accounts_serializers.OfferingUserSerializer},
        examples=[
            OpenApiExample(
                "Create an offering user link",
                value={
                    "offering": "http://testserver/api/marketplace-provider-offerings/a1b2c3d4e5f678901234567890abcdef/",
                    "user": "http://testserver/api/users/b2c3d4e5f678901234567890abcdef12/",
                    "username": "johndoe_hpc",
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Delete an offering user",
        description="Removes the association between a user and an offering. This action may trigger backend cleanup processes depending on the offering type.",
    ),
)
class OfferingUsersViewSet(
    FacetsMixin,
    UserChecklistMixin,
    ReviewerChecklistMixin,
    core_views.ActionsViewSet,
):
    queryset = accounts_models.OfferingUser.objects.all()
    serializer_class = accounts_serializers.OfferingUserSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.OfferingUserFilter
    facet_fields = OFFERING_USER_FACETS

    def perform_update(self, serializer):
        instance: accounts_models.OfferingUser = serializer.instance

        old_username = instance.username
        new_username = serializer.validated_data.get("username", old_username)

        serializer.save()

        if "username" in serializer.validated_data and old_username != new_username:
            # The home directory is derived from the username (homedir_prefix +
            # username). Under the service_provider username policy the account
            # is materialised before a username exists and therefore carries no
            # homeDir at all, so derive it now that the provider has assigned
            # one. An explicit per-user override (a homeDir that no longer
            # matches the derived pattern) is left untouched.
            backend_metadata = instance.backend_metadata or {}
            prefix = instance.offering.resolve_account_setting(
                "homedir_prefix", "/home/"
            )
            current_home = backend_metadata.get("homeDir")
            if new_username and current_home in (None, f"{prefix}{old_username}"):
                backend_metadata["homeDir"] = f"{prefix}{new_username}"
                instance.backend_metadata = backend_metadata
                instance.save(update_fields=["backend_metadata"])
            logger.info(
                "OfferingUser username update via API: offering_user_uuid=%s offering_uuid=%s old_username=%r new_username=%r source_user_uuid=%s",
                instance.uuid.hex,
                instance.offering.uuid.hex,
                old_username,
                new_username,
                getattr(self.request.user, "uuid", None) and self.request.user.uuid.hex,
            )

    @extend_schema(
        summary="Set POSIX attributes for an offering user",
        description=(
            "Override the login shell, home directory, UID and/or primary GID "
            "for a single offering user, taking precedence over the "
            "offering-level defaults / the range allocator. This is the "
            "programmatic equivalent of the 'Edit POSIX attributes' dialog. "
            "The accepted fields are 'login_shell', 'home_directory', "
            "'uidnumber' and 'primarygroup'; all are optional, but at least "
            "one must be provided.\n\n"
            "A UID or primary GID re-points the allocation ledger and must "
            "fall within the POSIX ID pool resolved for the offering: a value "
            "outside that pool's range is rejected with 400, as is a value "
            "already held by another active identity (another account, a "
            "robot account or a group) and any override on an offering for "
            "which no pool resolves. The action is all-or-nothing - a "
            "conflict on the second identifier rolls back the change made for "
            "the first.\n\n"
            "A UID or primary GID belongs to the user within the pool, not to "
            "this single account, so the pin applies across every offering of "
            "the provider that resolves to the same pool. An offering with its "
            "own pool is unaffected.\n\n"
            "The response 'warnings' list carries only non-fatal advisories "
            "about values that were accepted: the reserved POSIX ids 65534 "
            "and 65535, and values of 2^31 or above, which may break software "
            "using signed 32-bit ids."
        ),
        request=posix_serializers.OfferingUserPosixAttributesSerializer,
        responses={200: posix_serializers.OfferingUserPosixUpdateResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_posix_attributes(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = posix_serializers.OfferingUserPosixAttributesSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        warnings = []
        shared_changes = []
        pinned_namespaces = []
        posix_id_overrides = (
            ("uidnumber", posix_ids.UID, "UID"),
            ("primarygroup", posix_ids.GID, "primary GID"),
        )
        # One transaction so a conflict on the second identifier rolls back the
        # identity change made for the first — the action is all-or-nothing.
        with transaction.atomic():
            backend_metadata = offering_user.backend_metadata or {}
            if "login_shell" in data:
                backend_metadata["loginShell"] = data["login_shell"]
            if "home_directory" in data:
                backend_metadata["homeDir"] = data["home_directory"]

            for field, namespace, label in posix_id_overrides:
                if data.get(field) is None:
                    continue
                value = data[field]
                try:
                    posix_ids.set_value(
                        offering_user, namespace, value, offering_user.offering
                    )
                except posix_ids.PosixIdValueConflict:
                    raise rf_exceptions.ValidationError(
                        {
                            field: _(
                                "%(value)s is already allocated to another account."
                            )
                            % {"value": value}
                        }
                    )
                except DjangoValidationError as exc:
                    raise rf_exceptions.ValidationError({field: exc.messages[0]})
                backend_metadata[field] = value
                warnings.extend(posix_ids.posix_value_advisories(label, value))
                pinned_namespaces.append(namespace)

            # On a backed account these columns are a cache of the provider
            # account, which owns them: the parent is written first and pushed
            # back down. Writing the child first would diverge it from its
            # parent, which the model refuses -- so the write-through below
            # would never have run.
            if offering_user.is_provider_backed:
                parent = offering_user.service_provider_account
                parent.backend_metadata = dict(backend_metadata)
                parent.save(update_fields=["backend_metadata"])
                accounts_utils.propagate_provider_account(parent)
                offering_user.refresh_from_db()
            else:
                offering_user.backend_metadata = backend_metadata
                offering_user.save(update_fields=["backend_metadata"])

            if pinned_namespaces:
                # The pin lands on the user's identity in the pool, which every
                # account of theirs on an offering resolving there shares. Push
                # the new value into those accounts' projections too, or the
                # ledger and their directory entries drift apart.
                pool = posix_ids.resolve(offering_user.offering)
                shared_changes = posix_maintenance.project_shared_values(
                    offering_user, pool
                )

        posix_maintenance.emit_change_events(shared_changes)

        # Echo the just-persisted values from backend_metadata (the source the
        # allocator/GLAuth read). Building the response from the action's input
        # serializer would re-read non-existent model attributes and report null.
        return Response(
            posix_serializers.OfferingUserPosixUpdateResponseSerializer(
                {
                    "uidnumber": backend_metadata.get("uidnumber"),
                    "primarygroup": backend_metadata.get("primarygroup"),
                    "warnings": warnings,
                }
            ).data
        )

    set_posix_attributes_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
        )
    ]
    set_posix_attributes_serializer_class = (
        posix_serializers.OfferingUserPosixAttributesSerializer
    )

    @extend_schema(
        summary="List project group GIDs an offering user belongs to",
        description=(
            "Returns the project group GIDs (shared GIDs that appear in the "
            "user's GLAuth otherGroups) for this offering user."
        ),
        responses={200: posix_serializers.OfferingUserPosixGroupSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def posix_groups(self, request, uuid=None):
        offering_user = self.get_object()
        rows = posix_glauth.get_offering_user_posix_groups(
            offering_user, viewer=request.user
        )
        serializer = posix_serializers.OfferingUserPosixGroupSerializer(rows, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="List POSIX UID/GID allocations of an offering user",
        description=(
            "Returns the user's POSIX identifiers (UID, primary GID) and, for "
            "each, the POSIX ID pool that tracks it plus the user's other "
            "offerings that resolve to the same pool and therefore carry the "
            "very same value. The pool fields are null when the value is not "
            "tracked by a pool."
        ),
        responses={
            200: posix_serializers.OfferingUserPosixAllocationSerializer(many=True)
        },
    )
    @action(detail=True, methods=["get"])
    def posix_allocations(self, request, uuid=None):
        offering_user = self.get_object()
        # Name only the sharing offerings whose accounts the caller sees.
        rows = posix_glauth.get_offering_user_posix_allocations(
            offering_user, visible_accounts=self.get_queryset()
        )
        serializer = posix_serializers.OfferingUserPosixAllocationSerializer(
            rows, many=True
        )
        return Response(serializer.data)

    @extend_schema(
        summary="List a user's POSIX identities across all their offerings",
        description=(
            "Consolidated view of one user's POSIX identifiers (UID, primary "
            "GID and project group GIDs), one row per pool and namespace: a "
            "UID allocated once for the user is reported once, listing every "
            "offering that uses it. An offering with its own pool yields its "
            "own row. Scoped to the offering users the requester is allowed to "
            "see."
        ),
        parameters=[
            OpenApiParameter(
                "user_uuid",
                OpenApiTypes.UUID,
                OpenApiParameter.QUERY,
                required=True,
            ),
        ],
        responses={200: posix_serializers.UserPosixIdentitySerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def posix_identities(self, request):
        user_uuid = request.query_params.get("user_uuid")
        if not user_uuid:
            raise rf_exceptions.ValidationError(
                {"user_uuid": _("This query parameter is required.")}
            )
        offering_users = (
            self.filter_queryset(self.get_queryset())
            .filter(user__uuid=user_uuid)
            .select_related("offering", "user")
        )
        rows = posix_glauth.get_user_posix_identities(
            offering_users, viewer=request.user
        )
        serializer = posix_serializers.UserPosixIdentitySerializer(rows, many=True)
        return Response(serializer.data)

    def _offering_user_or_service_provider_permission(request, view, obj=None):
        """
        Allow access to:
        1. The offering user themselves (user == obj.user)
        2. Service provider staff with UPDATE_OFFERING_USER permission
        """
        # For the initial has_permission check (obj=None), allow all authenticated users
        # The real permission check will happen in has_object_permission with the actual object
        if not obj:
            if not request.user.is_authenticated:
                raise rf_exceptions.PermissionDenied("Authentication required")
            return

        # Check if the current user is the offering user themselves
        if request.user == obj.user:
            return

        # Check if user has service provider permission (customer or offering scope)
        if has_permission(
            request, PermissionEnum.UPDATE_OFFERING_USER, obj.offering.customer
        ) or has_permission(request, PermissionEnum.UPDATE_OFFERING_USER, obj.offering):
            return

        raise rf_exceptions.PermissionDenied()

    # User checklist permissions (for offering users filling in checklists)
    checklist_permissions = [_offering_user_or_service_provider_permission]
    completion_status_permissions = [_offering_user_or_service_provider_permission]
    submit_answers_permissions = [_offering_user_or_service_provider_permission]

    # Reviewer checklist permissions (for service providers reviewing compliance)
    checklist_review_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
            binding_on_path=True,
        )
    ]
    completion_review_status_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
            binding_on_path=True,
        )
    ]

    def get_checklist_completion(self, obj):
        """Get checklist completion for the given OfferingUser.

        Returns:
            ChecklistCompletion instance or None
        """
        # Get the compliance checklist for this offering
        checklist = obj.offering.compliance_checklist
        if not checklist:
            return None

        try:
            # Get the completion for the checklist
            content_type = ContentType.objects.get_for_model(obj)
            completion = checklist_models.ChecklistCompletion.objects.get(
                scope_content_type=content_type,
                scope_object_id=obj.id,
                checklist=checklist,
            )
            return completion
        except checklist_models.ChecklistCompletion.DoesNotExist:
            return None

    @access.describes(
        access.permission(PermissionEnum.DELETE_OFFERING_USER, ["offering.customer"]),
        needs_object=True,
    )
    def can_delete_offering_user(request, view, obj=None):
        if obj is not None and not has_permission(
            request, PermissionEnum.DELETE_OFFERING_USER, obj.offering.customer
        ):
            raise PermissionDenied(_("You do not have permission to delete this user."))

    destroy_permissions = [can_delete_offering_user]

    access_declarations = {
        "create": [accounts_serializers.CREATES_OFFERING_USER],
        "update": [accounts_serializers.UPDATES_OFFERING_USER],
        "partial_update": [accounts_serializers.UPDATES_OFFERING_USER],
        "update_restricted": [accounts_serializers.UPDATES_OFFERING_USER],
        "profile_field_warnings": [access.owned("The caller's own offering accounts.")],
        "posix_allocations": [
            access.custom(
                "An offering account the caller sees, as retrieve does. Lists "
                "the account owner's other offerings that share its POSIX pool "
                "among the accounts the caller sees."
            )
        ],
    }

    # UserChecklistMixin's checklist_template needs get_parent_object_for_checklist,
    # which this view does not implement: it failed for every caller.
    disabled_actions = ["checklist_template"]

    # Read actions that look their accounts up as retrieve and list do.
    # posix_allocations declares its own access: it also names the offerings
    # sharing the account's POSIX pool, from the accounts the caller sees.
    access_filtered_actions = ("posix_groups", "posix_identities")

    @access.shows(OFFERING_USERS_VISIBLE_TO_USER)
    def get_queryset(self):
        current_user = self.request.user
        if current_user.is_staff or current_user.is_support:
            # Staff and support users see all OfferingUsers without any filtering
            queryset = super().get_queryset()
        else:
            queryset = get_allowed_offering_users_for_user(
                self.request.user,
                include_consent_filtering=True,
                action=self.action,
            )
        return self._optimize_for_serialization(queryset)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["_sees_account_warnings"] = self._account_warning_visibility
        return context

    @cached_property
    def _account_warning_visibility(self) -> dict:
        """Per-offering answer of who sees warnings, shared with the serializer."""
        return {}

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        requested = self.request.query_params.getlist("field")
        # A client that names its fields without warnings (the site agent's
        # syncs, say) does not pay for them.
        wants_warnings = not requested or "warnings" in requested
        if self.action == "list" and page is not None and wants_warnings:
            # One query for the page's warnings, only for rows the caller may see
            # them on; the serializer falls back to a query per row otherwise.
            account_warnings.attach_account_warnings(
                offering_user
                for offering_user in page
                if account_warnings.sees_account_warnings(
                    self.request,
                    offering_user.offering,
                    self._account_warning_visibility,
                )
            )
        return page

    def _optimize_for_serialization(self, queryset):
        """Preload what OfferingUserSerializer reads for every row."""
        completion_exists = checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=ContentType.objects.get_for_model(
                accounts_models.OfferingUser
            ),
            scope_object_id=OuterRef("pk"),
            checklist=OuterRef("offering__compliance_checklist"),
        )
        return (
            queryset.select_related(
                "offering__compliance_checklist",
                "offering__user_attribute_config",
                "user",
                "offering__customer",
                "service_provider_account",
            )
            .prefetch_related(
                "offering__user_consents", "offering__terms_of_service_configs"
            )
            # Populates the fast path in
            # OfferingUserSerializer.get_has_compliance_checklist, which
            # otherwise costs one existence query per row. An offering with no
            # compliance checklist matches nothing, which is the False the
            # serializer returns for that case anyway.
            .annotate(_compliance_completion_exists=Exists(completion_exists))
        )

    @extend_schema(
        summary="Update restriction status",
        description="Allows a service provider to mark an offering user as restricted or unrestricted. A restricted user may have limited access to the resource.",
        request=accounts_serializers.OfferingUserUpdateRestrictionSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_restricted(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserUpdateRestrictionSerializer(
            data=request.data, context={"request": request}, instance=offering_user
        )
        serializer.is_valid(raise_exception=True)
        offering_user.is_restricted = serializer.validated_data["is_restricted"]
        offering_user.save(update_fields=["is_restricted"])
        event_logger.emit(
            f"Restriction status for user {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} has been set to {event_logger.literal(offering_user.is_restricted)}.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED,
            event_context={"offering_user": offering_user},
        )
        return Response(status=status.HTTP_200_OK)

    set_pending_additional_validation_permissions = (
        set_validation_complete_permissions
    ) = set_pending_account_linking_permissions = begin_creating_permissions = (
        set_ok_permissions
    ) = set_error_creating_permissions = set_error_deleting_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Begin creation process",
        description="Transitions the offering user state from 'Requested' or 'Error Creating' to 'Creating'. This is typically used by an agent to signal that the creation process has started.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def begin_creating(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.begin_creating()
        offering_user.save(update_fields=["state"])

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} creation has begun.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        return Response(status=status.HTTP_200_OK)

    begin_creating_validators = [
        validate_offering_user_state_transition(
            [OfferingUserStates.CREATION_REQUESTED, OfferingUserStates.ERROR_CREATING],
            "CREATING",
        )
    ]

    @extend_schema(
        summary="Set state to Pending Additional Validation",
        description="Transitions the state to 'Pending Additional Validation' and allows a service provider to add a comment and a URL for the user to follow.",
        request=accounts_serializers.OfferingUserStateTransitionSerializer,
        responses={200: None},
        examples=[
            OpenApiExample(
                "Request additional validation",
                value={
                    "comment": "Please upload a valid ID to complete the verification.",
                    "comment_url": "https://example.com/upload-id",
                },
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def set_pending_additional_validation(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserStateTransitionSerializer(
            data=request.data, context={"request": request}, instance=offering_user
        )
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")
        comment_url = serializer.validated_data.get("comment_url")
        offering_user.set_pending_additional_validation(
            comment=comment, comment_url=comment_url
        )
        offering_user.save(
            update_fields=[
                "state",
                "service_provider_comment",
                "service_provider_comment_url",
            ]
        )
        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} set to pending additional validation.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        return Response(status=status.HTTP_200_OK)

    set_pending_additional_validation_validators = [
        validate_offering_user_state_transition(
            [
                OfferingUserStates.CREATING,
                OfferingUserStates.ERROR_CREATING,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
            ],
            "PENDING_ADDITIONAL_VALIDATION",
        )
    ]

    @extend_schema(
        summary="Set state to Pending Account Linking",
        description="Transitions the state to 'Pending Account Linking' and allows a service provider to add a comment and a URL to guide the user.",
        request=accounts_serializers.OfferingUserStateTransitionSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_pending_account_linking(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserStateTransitionSerializer(
            data=request.data, context={"request": request}, instance=offering_user
        )
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")
        comment_url = serializer.validated_data.get("comment_url")
        offering_user.set_pending_account_linking(
            comment=comment, comment_url=comment_url
        )
        offering_user.save(
            update_fields=[
                "state",
                "service_provider_comment",
                "service_provider_comment_url",
            ]
        )
        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} set to pending account linking.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED,
            event_context={"offering_user": offering_user},
        )
        return Response(status=status.HTTP_200_OK)

    set_pending_account_linking_validators = [
        validate_offering_user_state_transition(
            [
                OfferingUserStates.CREATING,
                OfferingUserStates.ERROR_CREATING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            ],
            "PENDING_ACCOUNT_LINKING",
        )
    ]

    @extend_schema(
        summary="Set state to Validation Complete",
        description="Transitions the state from a pending validation state to 'OK', indicating that the user has completed the required steps. This clears any service provider comments.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_validation_complete(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_validation_complete()
        offering_user.save(
            update_fields=[
                "state",
                "service_provider_comment",
                "service_provider_comment_url",
            ]
        )
        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} validation completed.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.info(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} validation completed by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_validation_complete_validators = [
        validate_offering_user_state_transition(
            [
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            ],
            "VALIDATION_COMPLETE",
        )
    ]

    @extend_schema(
        summary="Set state to OK",
        description="Manually sets the offering user state to 'OK'. This can be used to recover from an error state or to complete a manual creation process. This clears any service provider comments.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_ok(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_ok()
        offering_user.save(update_fields=["state"])

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} set to OK.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.info(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} set to OK by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_ok_validators = [
        validate_offering_user_state_transition(
            [
                OfferingUserStates.CREATION_REQUESTED,
                OfferingUserStates.CREATING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.ERROR_CREATING,
                OfferingUserStates.ERROR_DELETING,
            ],
            "OK",
        )
    ]

    @extend_schema(
        summary="Set state to Error Creating",
        description="Manually moves the offering user into the 'Error Creating' state. This is typically used by an agent to report a failure during the creation process.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_error_creating(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_error_creating()
        offering_user.save(update_fields=["state"])

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} set to error creating state.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.warning(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} set to ERROR_CREATING by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_error_creating_validators = [
        validate_offering_user_state_transition(
            [
                OfferingUserStates.CREATION_REQUESTED,
                OfferingUserStates.CREATING,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            ],
            "ERROR_CREATING",
        )
    ]

    @extend_schema(
        summary="Set state to Error Deleting",
        description="Manually moves the offering user into the 'Error Deleting' state. This is typically used by an agent to report a failure during the deletion process.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_error_deleting(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_error_deleting()
        offering_user.save(update_fields=["state"])

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} set to error deleting state.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.warning(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} set to ERROR_DELETING by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_error_deleting_validators = [
        refuse_deletion_ack_on_live_account,
        validate_offering_user_state_transition(
            [OfferingUserStates.DELETION_REQUESTED, OfferingUserStates.DELETING],
            "ERROR_DELETING",
        ),
    ]

    @extend_schema(
        summary="Set state to Deleted",
        description="Transitions the offering user to the 'Deleted' state, marking the successful completion of the deletion process.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_deleted(self, request, uuid=None):
        """Action to mark an offering user as successfully deleted."""
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_deleted()
        offering_user.save(update_fields=["state"])

        # The provider account outlives its offering associations, so releasing
        # it is a second stage that only runs once nothing live still reads
        # through it. Wiring it only to the role-lost task left the agent's own
        # teardown path leaving accounts in OK with no readers.
        if offering_user.is_provider_backed:
            accounts_tasks.request_provider_account_deletion_for_user(
                offering_user.user
            )

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} marked as deleted.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.info(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} set to DELETED by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_deleted_validators = [
        refuse_deletion_ack_on_live_account,
        validate_offering_user_state_transition(
            [OfferingUserStates.DELETING], "DELETED"
        ),
    ]

    set_deleted_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
        )
    ]

    @extend_schema(
        summary="Request deletion of an offering user",
        description="Initiates the deletion process for an offering user account by transitioning it to the 'Deletion Requested' state.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def request_deletion(self, request, uuid=None):
        """Action to request deletion of an offering user account."""
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.request_deletion()
        offering_user.save(update_fields=["state"])

        # The provider account outlives its offering associations, so releasing
        # it is a second stage that only runs once nothing live still reads
        # through it. Wiring it only to the role-lost task left the agent's own
        # teardown path leaving accounts in OK with no readers.
        if offering_user.is_provider_backed:
            accounts_tasks.request_provider_account_deletion_for_user(
                offering_user.user
            )

        event_logger.emit(
            f"Deletion requested for user {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)}.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.info(
            f"Deletion requested for user {offering_user.user.username} in offering {offering_user.offering.name} by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    request_deletion_validators = [
        validate_offering_user_state_transition(
            [OfferingUserStates.OK], "DELETION_REQUESTED"
        )
    ]

    request_deletion_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
        )
    ]

    @extend_schema(
        summary="Begin deletion process",
        description="Transitions the offering user to the 'Deleting' state. This is typically used by an agent to signal that the deletion process has started.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_deleting(self, request, uuid=None):
        """Action to begin the deletion process for an offering user."""
        offering_user: accounts_models.OfferingUser = self.get_object()
        offering_user.set_deleting()
        offering_user.save(update_fields=["state"])

        event_logger.emit(
            f"User {event_logger.literal(offering_user.user)} in offering "
            f"{event_logger.literal(offering_user.offering.name)} deletion process started.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": offering_user},
        )
        logger.info(
            f"User {offering_user.user.username} in offering {offering_user.offering.name} set to DELETING by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    set_deleting_validators = [
        refuse_deletion_ack_on_live_account,
        validate_offering_user_state_transition(
            [
                OfferingUserStates.DELETION_REQUESTED,
                OfferingUserStates.ERROR_DELETING,
            ],
            "DELETING",
        ),
    ]

    set_deleting_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Update service provider comments",
        description="Allows a service provider to update the `service_provider_comment` and `service_provider_comment_url` fields for an offering user. This is often used to provide feedback or instructions during a pending state.",
        request=accounts_serializers.OfferingUserServiceProviderCommentSerializer,
        responses=accounts_serializers.OfferingUserServiceProviderCommentSerializer,
    )
    @action(detail=True, methods=["patch"])
    def update_comments(self, request, uuid=None):
        """Action for service providers to update comment and comment URL fields."""
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserServiceProviderCommentSerializer(
            offering_user, data=request.data, context={"request": request}, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        logger.info(
            f"Service provider comments updated for user {offering_user.user.username} in offering {offering_user.offering.name} by {request.user.username}."
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _check_update_comments_state(request, view, obj=None):
        """Check if offering user is in valid state for updating comments."""
        offering_user = obj or view.get_object()
        allowed_states = [
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.OK,
            OfferingUserStates.DELETION_REQUESTED,
            OfferingUserStates.DELETING,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.ERROR_DELETING,
        ]
        if offering_user.state not in allowed_states:
            raise PermissionDenied(
                f"Cannot update comments for offering user in state: {offering_user.get_state_display()}"
            )

    update_comments_permissions = [_check_update_comments_state]

    @extend_schema(
        summary="Set the user's initial password",
        description=(
            "Stores the password the site agent created the user's account with "
            "at the backend (e.g. an Open WebUI chat account), so the user can "
            "reveal it in Waldur instead of being sent it. Stored encrypted; "
            "replaces any value stored before. Only the user reveals it. It is "
            "the initial password: a change the user makes at the backend never "
            "reaches Waldur. Wiped when the offering user is deleted or its "
            "username changes. Refused with 409 for a deleted offering user, and "
            "when `username` is given and the offering user no longer has it."
        ),
        request=accounts_serializers.OfferingUserSetInitialPasswordSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_initial_password(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserSetInitialPasswordSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        derived_for = serializer.validated_data.get("username")
        ciphertext = encryption.encrypt_value(serializer.validated_data["password"])
        # Locked, so a store and a wipe (deletion, username change) on the same
        # row run one after the other rather than interleaved.
        with transaction.atomic():
            offering_user = (
                accounts_models.OfferingUser.objects.select_for_update().get(
                    pk=offering_user.pk
                )
            )
            if offering_user.state == OfferingUserStates.DELETED:
                raise IncorrectStateException(
                    "An initial password cannot be stored for a deleted offering user."
                )
            # The agent read the username before sending; if it has changed since,
            # the password is for an account the offering user no longer has.
            if derived_for is not None and derived_for != offering_user.username:
                raise IncorrectStateException(
                    "The offering user's username has changed since the password "
                    "was created; it is for another account."
                )
            offering_user.initial_password_ciphertext = ciphertext
            offering_user.save(update_fields=["initial_password_ciphertext"])

        event_logger.emit(
            f"Initial password of user {event_logger.literal(offering_user.user)} "
            f"in offering {event_logger.literal(offering_user.offering.name)} "
            "has been set.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_SET,
            event_context={"offering_user": offering_user},
        )
        return Response(status=status.HTTP_200_OK)

    set_initial_password_serializer_class = (
        accounts_serializers.OfferingUserSetInitialPasswordSerializer
    )
    set_initial_password_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
        )
    ]

    @extend_schema(
        summary="Clear the user's initial password",
        description=(
            "Removes the stored initial password, e.g. a wrong value or one for an "
            "account that was replaced. Succeeds when none is stored. The site "
            "agent stores the password again on its next pass if it still holds "
            "the account it created."
        ),
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def clear_initial_password(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        cleared = (
            accounts_models.OfferingUser.objects.filter(pk=offering_user.pk)
            .exclude(initial_password_ciphertext="")
            .update(initial_password_ciphertext="")
        )
        if cleared:
            event_logger.emit(
                f"Initial password of user {event_logger.literal(offering_user.user)} "
                f"in offering {event_logger.literal(offering_user.offering.name)} "
                "has been cleared.",
                event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_CLEARED,
                event_context={"offering_user": offering_user},
            )
        return Response(status=status.HTTP_200_OK)

    clear_initial_password_permissions = set_initial_password_permissions

    @access.describes(
        access.custom(
            "The offering user's own user alone, signed in as themselves. Staff, "
            "support and service providers are no exception, nor is staff "
            "impersonating the user. A personal access token never reveals it, "
            "whatever its scopes."
        ),
        needs_object=True,
    )
    def _can_reveal_initial_password(request, view, obj=None):
        if not obj:
            return
        # A personal access token is a script's credential, not trusted with a
        # live secret, as with an API key's reveal. Staff impersonating the user
        # are refused too: the password is the user's own login at the backend,
        # where whatever is done with it is attributed to the user, as with the
        # Matrix recovery key. An OIDC access token is admitted, as for an API
        # key's reveal, because HomePort may sign in with one.
        if is_pat_auth(request.auth):
            raise PermissionDenied(
                "An initial password cannot be revealed with a personal access token."
            )
        if getattr(request.user, "impersonator", None):
            raise PermissionDenied(
                "An initial password cannot be revealed while impersonating the user."
            )
        if obj.user_id != request.user.id:
            raise PermissionDenied("Only the user can reveal their initial password.")

    @extend_schema(
        summary="Reveal the user's initial password",
        description=(
            "Returns the password the site agent created the user's account with "
            "at the backend. Revealed only to the user it belongs to, signed in "
            "as themselves: refused with 403 to anyone else, to staff "
            "impersonating the user, and to a personal access token. Signed in "
            "with the API token or a session, the request needs a "
            "re-authentication grant for reveal_initial_password in "
            "X-Reauthentication-Grant, or gets a 401 challenge; a user who signs "
            "in only through an identity provider, with no method to "
            "re-authenticate with, reveals without one, as does an OIDC access "
            "token. Audit-logged. It is the initial password: once the user "
            "changes it at the backend, it no longer works."
        ),
        request=None,
        responses={
            200: accounts_serializers.OfferingUserInitialPasswordSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    # POST, because a reveal is not a safe read: it writes an audit event and
    # hands out a live secret, which prefetchers, link scanners and cross-site
    # requests must not be able to trigger.
    @action(detail=True, methods=["post"])
    def reveal_initial_password(self, request, uuid=None):
        offering_user: accounts_models.OfferingUser = self.get_object()
        if not offering_user.initial_password_ciphertext:
            raise IncorrectStateException("No initial password is stored.")
        # The password works outside Waldur, so holding the API token is not
        # enough to take it. A reveal that fails leaves the grant unused.
        with reauthentication.guarded_reveal(
            request, ReauthenticationAction.REVEAL_INITIAL_PASSWORD
        ):
            try:
                password = encryption.decrypt_value(
                    offering_user.initial_password_ciphertext
                )
            except InvalidToken:
                raise IncorrectStateException(
                    "The stored initial password cannot be decrypted with the "
                    "configured encryption keys; check FIELD_ENCRYPTION_KEY and "
                    "FIELD_ENCRYPTION_KEY_FALLBACKS."
                )
            accounts_log.log_offering_user_initial_password_revealed(
                offering_user, request.user
            )
        response = Response(
            accounts_serializers.OfferingUserInitialPasswordSerializer(
                {"password": password}
            ).data
        )
        # The body carries a live secret; no cache may retain it.
        response["Cache-Control"] = "no-store"
        return response

    reveal_initial_password_permissions = [_can_reveal_initial_password]

    @extend_schema(
        summary="Update runtime state",
        description=(
            "Allows a service provider to set the operational/access state of an offering user. "
            "Unlike the lifecycle state, this can be updated at any time (except when the account is Deleted). "
            "Use this to signal access blockers such as pending Terms of Use acceptance or "
            "pending account linking (e.g. MyAccessID). "
            "Optionally include service_provider_comment and service_provider_comment_url "
            "to explain the change to the user in the same request."
        ),
        request=accounts_serializers.OfferingUserUpdateRuntimeStateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_runtime_state(self, request, uuid=None):
        """Action for service providers to update the runtime/operational state."""
        offering_user: accounts_models.OfferingUser = self.get_object()
        serializer = accounts_serializers.OfferingUserUpdateRuntimeStateSerializer(
            data=request.data, context={"request": request}, instance=offering_user
        )
        serializer.is_valid(raise_exception=True)
        offering_user.runtime_state = serializer.validated_data["runtime_state"]
        update_fields = ["runtime_state"]
        if "service_provider_comment" in serializer.validated_data:
            offering_user.service_provider_comment = serializer.validated_data[
                "service_provider_comment"
            ]
            update_fields.append("service_provider_comment")
        if "service_provider_comment_url" in serializer.validated_data:
            offering_user.service_provider_comment_url = serializer.validated_data[
                "service_provider_comment_url"
            ]
            update_fields.append("service_provider_comment_url")
        offering_user.save(update_fields=update_fields)

        logger.info(
            f"Runtime state for user {offering_user.user.username} in offering "
            f"{offering_user.offering.name} set to {offering_user.runtime_state} "
            f"by {request.user.username}."
        )
        return Response(status=status.HTTP_200_OK)

    update_runtime_state_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["offering.customer", "offering"],
            binding_on_path=True,
        )
    ]

    @extend_schema(
        summary="Get profile field warnings",
        description=(
            "Returns a mapping of user profile field names to offerings that expose "
            "those fields. When ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS is enabled, "
            "clearing a field listed here would make the user invisible to the "
            "service provider for the associated offerings."
        ),
        request=None,
        responses={200: accounts_serializers.PROFILE_FIELD_WARNINGS_SCHEMA},
    )
    @action(detail=False, methods=["get"])
    def profile_field_warnings(self, request):
        if not config.ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS:
            return Response({}, status=status.HTTP_200_OK)

        offering_users = accounts_models.OfferingUser.objects.filter(
            user=request.user,
        ).exclude(state=OfferingUserStates.DELETED)

        attr_to_user_fields = accounts_utils._build_attribute_to_user_fields()
        result: dict[str, list[dict[str, str]]] = {}

        for offering_user in offering_users:
            offering = offering_user.offering

            has_active_resources = (
                resources_models.Resource.objects.filter(
                    offering=offering,
                )
                .exclude(state=ResourceStates.TERMINATED)
                .exists()
            )

            if not has_active_resources:
                continue

            exposed_attrs = catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                offering
            )

            for attr_name in exposed_attrs:
                user_fields = attr_to_user_fields.get(attr_name, [])
                for user_field in user_fields:
                    result.setdefault(user_field, [])
                    offering_info = {
                        "offering_uuid": str(offering.uuid),
                        "offering_name": offering.name,
                    }
                    # Avoid duplicates if multiple attrs map to same field
                    if offering_info not in result[user_field]:
                        result[user_field].append(offering_info)

        return Response(result, status=status.HTTP_200_OK)


def validate_provider_account_has_no_offering_users(account):
    """Refuse a delete that the FK would refuse anyway, with a usable message.

    ``service_provider_account`` is ``RESTRICT``, so the database raises
    ``RestrictedError`` -- an unhandled 500 rather than a 409 naming the rows in
    the way. The accounts have to be released through the offering-user
    lifecycle first, which is what drops the provider account too.
    """
    live = accounts_models.OfferingUser.objects.filter(service_provider_account=account)
    if live.exists():
        raise rf_exceptions.ValidationError(
            _(
                "The account is still used by %(count)s offering account(s). "
                "Delete those first."
            )
            % {"count": live.count()}
        )


@extend_schema_view(
    list=extend_schema(
        summary="List service provider accounts",
        description="""
        Returns a paginated list of the accounts a service provider holds for its users --
        one per user per provider, shared by every offering of that provider.
        Scoped to providers whose organization the caller can see.
        """,
    ),
    retrieve=extend_schema(
        summary="Retrieve a service provider account",
        description="Returns one provider account, including its POSIX identity and the number of offering accounts reading through it.",
    ),
    update=extend_schema(summary="Update a service provider account"),
    partial_update=extend_schema(summary="Update a service provider account"),
    destroy=extend_schema(
        summary="Delete a service provider account",
        description="Refused while offering accounts still read through this record.",
    ),
)
class ServiceProviderAccountViewSet(core_views.ActionsViewSet):
    """Accounts held once per user per service provider.

    Writes to ``username`` and the POSIX attributes land here rather than on the
    individual OfferingUser rows, which read through to this record.
    """

    queryset = (
        accounts_models.ServiceProviderAccount.objects.all()
        .select_related("user", "service_provider__customer")
        # The offerings each account backs decide which of its person's
        # attributes the serializer shows.
        .prefetch_related("offering_users__offering__user_attribute_config")
        # Read by the serializer instead of a COUNT per row.
        .annotate(offering_count=Count("offering_users"))
        # The annotation groups, and QuerySet.ordered is False for a grouped
        # query however Meta.ordering is set -- so the ordering has to be said
        # again here or the paginated endpoint yields inconsistent pages.
        .order_by(*accounts_models.ServiceProviderAccount._meta.ordering)
    )
    serializer_class = accounts_serializers.ServiceProviderAccountSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.ServiceProviderAccountFilter
    disabled_actions = ["create"]

    # Without these the viewset inherits an empty unsafe_methods_permissions,
    # so ActionsPermission runs no check at all and anyone who can see the
    # provider's organization could rewrite another person's username and POSIX
    # identity. The same permission the offering-user endpoints require, on the
    # provider rather than the offering: this record is shared by every offering
    # of the provider, so a manager of one of them must not rewrite it for all.
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_USER,
            ["service_provider", "service_provider.customer"],
        )
    ]
    destroy_validators = [validate_provider_account_has_no_offering_users]

    @access.shows(
        "Accounts at service providers whose organization the organization list "
        "shows the caller, and at service providers where they hold a role. "
        "Staff and support see all."
    )
    def get_queryset(self):
        # Scope to providers whose organization the caller can see. The sibling
        # OfferingUsersViewSet does not scope at all; that is not a precedent worth
        # copying into a new endpoint carrying the same personal data.
        qs = super().get_queryset()
        user = self.request.user
        visible_customers = filter_queryset_for_user(
            structure_models.Customer.objects.all(), user
        )
        # A ServiceProvider is a permission scope of its own, so a provider
        # manager holds no role on the customer and would not be reached by the
        # customer filter alone -- they would get a 404 on the very records they
        # are allowed to write.
        provider_ids = permission_models.UserRole.objects.filter(
            user=user,
            is_active=True,
            content_type=ContentType.objects.get_for_model(
                catalog_models.ServiceProvider
            ),
        ).values_list("object_id", flat=True)
        return qs.filter(
            Q(service_provider__customer__in=visible_customers)
            | Q(service_provider_id__in=provider_ids)
        )

    def perform_update(self, serializer):
        instance: accounts_models.ServiceProviderAccount = serializer.instance
        old_username = instance.username
        new_username = serializer.validated_data.get("username", old_username)
        serializer.save()

        if "username" in serializer.validated_data and old_username != new_username:
            # Home directory is derived from the username, so re-derive it unless
            # an operator pinned an explicit one. Same rule as OfferingUsersViewSet.
            backend_metadata = instance.backend_metadata or {}
            prefix = (instance.service_provider.account_options or {}).get(
                "homedir_prefix"
            ) or catalog_models.Offering.ACCOUNT_SETTING_DEFAULTS["homedir_prefix"]
            current_home = backend_metadata.get("homeDir")
            if new_username and current_home in (None, f"{prefix}{old_username}"):
                backend_metadata["homeDir"] = f"{prefix}{new_username}"
                instance.backend_metadata = backend_metadata
                instance.save(update_fields=["backend_metadata"])
            logger.info(
                "ServiceProviderAccount username update: uuid=%s provider_uuid=%s "
                "old_username=%r new_username=%r source_user_uuid=%s",
                instance.uuid.hex,
                instance.service_provider.uuid.hex,
                old_username,
                new_username,
                getattr(self.request.user, "uuid", None) and self.request.user.uuid.hex,
            )

        # The backed offering users cache these values for filtering and ordering,
        # so they have to follow the parent rather than drift from it.
        accounts_utils.propagate_provider_account(instance)


@extend_schema_view(
    list=extend_schema(
        summary="List checklist completions for offering users",
        description="""
        Returns a paginated list of all checklist completions for offering users that the current user is allowed to see.
        This endpoint is used by service providers to monitor compliance status and by users to see their own required checklists.
        Visibility follows the same rules as the `OfferingUsers` endpoint.
        """,
    ),
    retrieve=extend_schema(
        summary="Retrieve a checklist completion",
        description="Returns the details of a specific checklist completion for an offering user.",
    ),
)
class OfferingUserChecklistCompletionsViewSet(core_views.ReadOnlyActionsViewSet):
    """List all checklist completions for offering users that the current user is allowed to see."""

    queryset = checklist_models.ChecklistCompletion.objects.all()
    serializer_class = accounts_serializers.UserChecklistCompletionSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.OfferingUserChecklistCompletionsFilter
    permission_classes = [rf_permissions.IsAuthenticated]

    @access.shows(
        "Checklist completions of the offering users that the offering user "
        "list (/api/marketplace-offering-users/) shows the caller."
    )
    def get_queryset(self):
        """
        Get all checklist completions for offering users that the current user is allowed to see.
        Uses the same permission logic as OfferingUsersViewSet.
        """
        # Get the base queryset of all checklist completions for OfferingUsers
        content_type = ContentType.objects.get_for_model(accounts_models.OfferingUser)

        # Get the allowed OfferingUsers using the shared helper function
        allowed_offering_users = get_allowed_offering_users_for_user(
            self.request.user, include_consent_filtering=True, action="list"
        )

        # Completion is counted over the questions shown for the answers,
        # which SQL cannot tell; the serializer works it out from these.
        queryset = (
            checklist_models.ChecklistCompletion.objects.filter(
                scope_content_type=content_type,
                scope_object_id__in=Subquery(allowed_offering_users.values("id")),
            )
            .select_related("checklist")
            .prefetch_related(
                "answers",
                # Only top-level questions: a repeating group's questions are
                # answered by its rows, read through the group's children.
                Prefetch(
                    "checklist__questions",
                    queryset=checklist_models.Question.objects.filter(
                        parent__isnull=True
                    )
                    .order_by("order", "id")
                    .prefetch_related(
                        "dependencies",
                        "question_options",
                        "children__question_options",
                        "children__dependencies",
                    ),
                ),
            )
        )

        return queryset.order_by("-modified")


@access.describes(
    access.custom(
        "Refuses changes to a robot account synchronized from a remote Waldur, "
        "one that carries a backend ID."
    ),
    needs_object=True,
)
def can_mutate_robot_account(request, view, obj=None):
    if obj and obj.backend_id:
        raise PermissionDenied("Remote robot account is synchronized.")


@extend_schema_view(
    list=extend_schema(summary="List service accounts"),
    retrieve=extend_schema(summary="Retrieve a service account"),
    create=extend_schema(summary="Create a service account"),
    update=extend_schema(summary="Update a service account"),
    partial_update=extend_schema(summary="Partially update a service account"),
    destroy=extend_schema(summary="Close (delete) a service account"),
)
class BaseServiceAccountViewSet(core_views.ActionsViewSet):
    lookup_field = "uuid"

    def perform_create(self, serializer):
        owner_username = self.request.user.username
        try:
            data = serializer.validated_data
            scope_type = (
                "customer"
                if serializer.Meta.model == accounts_models.CustomerServiceAccount
                else "project"
            )
            if scope_type == "project":
                project = data.get("project")
                if project.max_service_accounts is not None:
                    project_service_accounts_count = (
                        accounts_models.ProjectServiceAccount.objects.filter(
                            project=project
                        )
                        .exclude(state=ServiceAccountState.CLOSED)
                        .count()
                    )
                    if project_service_accounts_count >= project.max_service_accounts:
                        raise ValidationError(
                            {
                                "detail": "Maximum number of service accounts reached for this project"
                            }
                        )
            elif scope_type == "customer":
                customer = data.get("customer")
                if customer.max_service_accounts is not None:
                    customer_service_accounts_count = (
                        accounts_models.CustomerServiceAccount.objects.filter(
                            customer=customer
                        )
                        .exclude(state=ServiceAccountState.CLOSED)
                        .count()
                    )
                    if customer_service_accounts_count >= customer.max_service_accounts:
                        raise ValidationError(
                            {
                                "detail": "Maximum number of service accounts reached for this customer"
                            }
                        )

            response_data = accounts_service_accounts.create_service_account(
                data, owner_username, scope_type
            )
            if response_data and "apiKey" in response_data:
                # The only place a service account's username is set, so check
                # it here, before anything is stored or the key handed out.
                username = (response_data.get("serviceAccount") or {}).get("username")
                try:
                    accounts_service_accounts.validate_service_account_username(
                        username
                    )
                except accounts_service_accounts.InvalidAccountUsername as exc:
                    accounts_service_accounts.discard_unusable_account(
                        username,
                        exc,
                        accounts_service_accounts.close_service_account_by_username,
                    )
                    raise ValidationError(
                        {
                            "detail": "The service account backend returned an "
                            "unusable username; no account was created."
                        }
                    )
                instance = serializer.save(username=username)
                instance._token = response_data["apiKey"]["apiKey"]
                instance._expires_at = response_data["apiKey"]["expiresAt"]
            else:
                raise ValidationError(
                    {
                        "detail": "Service account creation is disabled or returned no token."
                    }
                )
        except httpx.HTTPError as exc:
            error_details = (
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
            if "instance" in locals():
                instance.set_state_erred()
                instance.error_message = str(error_details)
                instance.error_traceback = traceback.format_exc()
                instance.save(
                    update_fields=["state", "error_message", "error_traceback"]
                )
            raise ValidationError({"detail": error_details})

    def perform_update(self, serializer):
        instance: accounts_models.ScopedServiceAccount = serializer.instance
        # Set the fields in the cache object
        instance.email = serializer.validated_data.get("email", instance.email)
        instance.description = serializer.validated_data.get(
            "description", instance.description
        )
        try:
            accounts_service_accounts.update_service_account(instance)
            if instance.state != ServiceAccountState.OK:
                instance.set_state_ok()
                instance.error_message = ""
                instance.error_traceback = ""
            # Update the DB object only if the API call is successful
            super().perform_update(serializer)
        except (httpx.HTTPError, accounts_service_accounts.AccountApiRefusal) as exc:
            error_details = (
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
            raise ValidationError({"detail": error_details})

    update_validators = destroy_validators = [
        core_validators.StateValidator(
            ServiceAccountState.OK, ServiceAccountState.ERRED
        )
    ]

    def perform_destroy(self, instance):
        try:
            accounts_service_accounts.close_service_account(instance)
        except (httpx.HTTPError, ValueError) as exc:
            # ValueError too: a backend answering with a body that isn't JSON.
            # close_service_account has saved the account ERRED either way.
            raise ValidationError(
                {
                    "detail": accounts_service_accounts.extract_error_details_from_httpx_error(
                        exc
                    )
                }
            )


@extend_schema_view(
    create=extend_schema(
        summary="Create a project service account",
        description="Creates a new service account scoped to a specific project. This generates an API key that can be used for automated access to resources within that project.",
        examples=[
            OpenApiExample(
                "Create a project service account",
                value={
                    "project": "http://testserver/api/projects/a1b2c3d4e5f678901234567890abcdef/",
                    "email": "automation-bot@example.com",
                    "description": "Service account for CI/CD pipelines",
                    "preferred_identifier": "cicd-bot-project-alpha",
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Close a project service account",
        description="Deactivates a project service account and revokes its API key.",
    ),
)
class ProjectServiceAccountViewSet(BaseServiceAccountViewSet):
    """
    Manage service accounts that are scoped to a specific project.

    Project service accounts provide a mechanism for automated systems (like CI/CD pipelines)
    to interact with resources within a single project, using a dedicated API key instead of a user's credentials.
    """

    queryset = accounts_models.ProjectServiceAccount.objects.exclude(
        state=ServiceAccountState.CLOSED
    )
    serializer_class = accounts_serializers.ProjectServiceAccountSerializer
    filterset_class = accounts_filters.ProjectServiceAccountFilter
    filter_backends = (DjangoFilterBackend,)
    destroy_permissions = partial_update_permissions = update_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_SERVICE_ACCOUNT,
            ["project", "project.customer"],
        )
    ]

    @access.shows(
        "Service accounts, except closed ones, of projects where the caller "
        f"holds {PermissionEnum.MANAGE_SERVICE_ACCOUNT.value} on the project or "
        "site-wide. Staff and support see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs

        projects = get_connected_projects_by_permission(
            user, PermissionEnum.MANAGE_SERVICE_ACCOUNT
        )
        if projects:
            return qs.filter(project__in=projects)
        return qs.none()

    @access.describes(
        access.permission(
            PermissionEnum.MANAGE_SERVICE_ACCOUNT, ["project", "project.customer"]
        )
    )
    def check_create_permissions(request, view, obj=None):
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.validated_data.get("project")
        if not project:
            raise PermissionDenied()
        if not (
            has_permission(request, PermissionEnum.MANAGE_SERVICE_ACCOUNT, project)
            or has_permission(
                request, PermissionEnum.MANAGE_SERVICE_ACCOUNT, project.customer
            )
        ):
            raise PermissionDenied()

    create_permissions = [check_create_permissions]

    @extend_schema(
        summary="Rotate API key for a project service account",
        description="Generates a new API key for the service account, immediately invalidating the old one. The new key is returned in the response.",
        request=None,
        responses=accounts_serializers.ProjectServiceAccountSerializer,
    )
    @action(detail=True, methods=["post"])
    def rotate_api_key(self, request, uuid=None):
        service_account = self.get_object()
        try:
            response_data = accounts_service_accounts.rotate_service_account_api_key(
                service_account
            )
            if response_data and "apiKey" in response_data:
                service_account._token = response_data["apiKey"]["apiKey"]
                service_account._expires_at = response_data["apiKey"]["expiresAt"]
                serializer = self.get_serializer(service_account)
                return Response(serializer.data)
            else:
                raise ValidationError(
                    {"detail": "API key rotation failed - no token returned"}
                )
        except (httpx.HTTPError, accounts_service_accounts.AccountApiRefusal) as exc:
            error_details = (
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
            raise ValidationError({"detail": error_details})

    rotate_api_key_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_SERVICE_ACCOUNT,
            ["project", "project.customer"],
        )
    ]

    rotate_api_key_validators = [core_validators.StateValidator(ServiceAccountState.OK)]


@extend_schema_view(
    create=extend_schema(
        summary="Create a customer service account",
        description="Creates a new service account scoped to a specific customer (organization). This generates an API key that can be used for automated access to resources across all projects within that customer.",
        examples=[
            OpenApiExample(
                "Create a customer service account",
                value={
                    "customer": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "email": "billing-bot@example.com",
                    "description": "Service account for billing and reporting",
                    "preferred_identifier": "billing-bot-customer-alpha",
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Close a customer service account",
        description="Deactivates a customer service account and revokes its API key.",
    ),
)
class CustomerServiceAccountViewSet(BaseServiceAccountViewSet):
    """
    Manage service accounts that are scoped to a specific customer (organization).

    Customer service accounts provide a mechanism for automated systems to interact
    with resources across all projects of a customer, using a dedicated API key.
    """

    queryset = accounts_models.CustomerServiceAccount.objects.exclude(
        state=ServiceAccountState.CLOSED
    )
    serializer_class = accounts_serializers.CustomerServiceAccountSerializer
    filterset_class = accounts_filters.CustomerServiceAccountFilter
    filter_backends = (DjangoFilterBackend,)

    destroy_permissions = partial_update_permissions = update_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_SERVICE_ACCOUNT,
            ["customer"],
        )
    ]

    @access.shows(
        "Service accounts, except closed ones, of organizations where the "
        f"caller holds {PermissionEnum.MANAGE_SERVICE_ACCOUNT.value} on the "
        "organization or site-wide. Staff and support see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        customers = get_connected_customers_by_permission(
            user, PermissionEnum.MANAGE_SERVICE_ACCOUNT
        )
        if customers:
            return qs.filter(customer__in=customers)
        return qs.none()

    @access.describes(
        access.permission(PermissionEnum.MANAGE_SERVICE_ACCOUNT, ["customer"])
    )
    def check_create_permissions(request, view, obj=None):
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        customer = serializer.validated_data.get("customer")
        if not customer:
            raise PermissionDenied()
        if not has_permission(request, PermissionEnum.MANAGE_SERVICE_ACCOUNT, customer):
            raise PermissionDenied()

    create_permissions = [check_create_permissions]

    @extend_schema(
        summary="Rotate API key for a customer service account",
        description="Generates a new API key for the service account, immediately invalidating the old one. The new key is returned in the response.",
        request=None,
        responses=accounts_serializers.CustomerServiceAccountSerializer,
    )
    @action(detail=True, methods=["post"])
    def rotate_api_key(self, request, uuid=None):
        service_account = self.get_object()
        try:
            response_data = accounts_service_accounts.rotate_service_account_api_key(
                service_account
            )
            if response_data and "apiKey" in response_data:
                service_account._token = response_data["apiKey"]["apiKey"]
                service_account._expires_at = response_data["apiKey"]["expiresAt"]
                serializer = self.get_serializer(service_account)
                return Response(serializer.data)
            else:
                raise ValidationError(
                    {"detail": "API key rotation failed - no token returned"}
                )
        except (httpx.HTTPError, accounts_service_accounts.AccountApiRefusal) as exc:
            error_details = (
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
            raise ValidationError({"detail": error_details})

    rotate_api_key_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_SERVICE_ACCOUNT,
            ["customer"],
        )
    ]

    rotate_api_key_validators = [core_validators.StateValidator(ServiceAccountState.OK)]


# Scopes that may manage a resource API key, relative to the resource. A site
# agent runs as OFFERING.MANAGER (offering-scoped) and a provider-org manager
# holds the role on the ServiceProvider rather than on the Customer, so all
# three roles permissions.yaml grants RESOURCE.MANAGE_API_KEY to must be
# accepted, not the owning customer alone.
@extend_schema_view(
    list=extend_schema(
        summary="List robot accounts",
        description="Returns a paginated list of robot accounts accessible to the current user.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a robot account",
        description="Returns the details of a specific robot account.",
    ),
    create=extend_schema(
        summary="Create a robot account",
        description="Creates a new robot account for a specific resource. This is typically used for automated access to a resource, e.g., for CI/CD pipelines.",
    ),
    update=extend_schema(
        summary="Update a robot account",
        description="Updates the properties of a robot account, such as its username or associated users. Not allowed for synchronized remote accounts.",
    ),
    partial_update=extend_schema(
        summary="Partially update a robot account",
        description="Partially updates the properties of a robot account. Not allowed for synchronized remote accounts.",
    ),
    destroy=extend_schema(
        summary="Delete a robot account",
        description="Deletes a robot account. This is a hard delete and should be used with caution.",
    ),
)
class RobotAccountViewSet(core_views.ActionsViewSet):
    queryset = accounts_models.RobotAccount.objects.select_related(
        "responsible_user",
        "resource__project__customer",
        "resource__offering__customer",
    ).prefetch_related("users")
    lookup_field = "uuid"
    create_serializer_class = accounts_serializers.RobotAccountSerializer
    update_serializer_class = partial_update_serializer_class = (
        accounts_serializers.RobotAccountSerializer
    )
    serializer_class = accounts_serializers.RobotAccountDetailsSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.RobotAccountFilter

    unsafe_methods_permissions = [can_mutate_robot_account]

    destroy_permissions = [
        permission_factory(
            PermissionEnum.DELETE_RESOURCE_ROBOT_ACCOUNT,
            ["resource.offering.customer"],
        )
    ]

    access_declarations = {
        "create": [accounts_serializers.CREATES_ROBOT_ACCOUNT],
        "update": [accounts_serializers.UPDATES_ROBOT_ACCOUNT],
        "partial_update": [accounts_serializers.UPDATES_ROBOT_ACCOUNT],
    }

    @access.shows(
        "Robot accounts of resources in projects and organizations where the "
        "caller holds a role, and of resources of offerings of organizations "
        "where they hold a role. Staff and support see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        customers = get_connected_customers(user)
        projects = get_connected_projects(user)
        subquery = (
            Q(resource__project__in=projects)
            | Q(resource__project__customer__in=customers)
            | Q(resource__offering__customer__in=customers)
        )
        return qs.filter(subquery)

    def perform_create(self, serializer):
        instance: accounts_models.RobotAccount = serializer.save()
        offering = instance.resource.offering
        accounts_utils.setup_linux_related_data(instance, offering)
        # Set state to CREATING and OK since setup is complete
        instance.begin_creating()
        instance.set_ok()
        instance.save()

    def perform_update(self, serializer):
        instance: accounts_models.RobotAccount = serializer.save()
        offering = instance.resource.offering
        accounts_utils.setup_linux_related_data(instance, offering)
        instance.save()

    @extend_schema(
        summary="Set robot account state to creating",
        description="Transitions the robot account state from 'Requested' to 'Creating'. This is typically used by an agent to signal that the creation process has started.",
        request=None,
        responses={
            200: accounts_serializers.RobotAccountDetailsSerializer,
            400: accounts_serializers.StateTransitionErrorSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_state_creating(self, request, uuid=None):
        robot_account: accounts_models.RobotAccount = self.get_object()
        try:
            robot_account.begin_creating()
            robot_account.save()
            serializer = self.get_serializer(robot_account)
            return Response(serializer.data)
        except TransitionNotAllowed:
            error_serializer = accounts_serializers.StateTransitionErrorSerializer(
                {"detail": "This transition is not allowed in the current state."}
            )
            return Response(error_serializer.data, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Set robot account state to OK",
        description="Manually sets the robot account state to 'OK', indicating that it is fully operational. This can be used to recover from an error state.",
        request=None,
        responses={
            200: accounts_serializers.RobotAccountDetailsSerializer,
            400: accounts_serializers.StateTransitionErrorSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_state_ok(self, request, uuid=None):
        robot_account: accounts_models.RobotAccount = self.get_object()
        try:
            robot_account.set_ok()
            robot_account.save()
            serializer = self.get_serializer(robot_account)
            return Response(serializer.data)
        except TransitionNotAllowed:
            error_serializer = accounts_serializers.StateTransitionErrorSerializer(
                {
                    "detail": f"This transition is not allowed in the current state: {robot_account.state}"
                }
            )
            return Response(error_serializer.data, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Request deletion of a robot account",
        description="Transitions the robot account state from 'OK' to 'Requested deletion', initiating the deletion process.",
        request=None,
        responses={
            200: accounts_serializers.RobotAccountDetailsSerializer,
            400: accounts_serializers.StateTransitionErrorSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_state_request_deletion(self, request, uuid=None):
        robot_account: accounts_models.RobotAccount = self.get_object()
        try:
            robot_account.request_deletion()
            robot_account.save()
            serializer = self.get_serializer(robot_account)
            return Response(serializer.data)
        except TransitionNotAllowed:
            error_serializer = accounts_serializers.StateTransitionErrorSerializer(
                {
                    "detail": f"This transition is not allowed in the current state: {robot_account.state}"
                }
            )
            return Response(error_serializer.data, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Set robot account state to deleted",
        description="Transitions the robot account state from 'Requested deletion' to 'Deleted', marking the successful completion of the deletion process.",
        request=None,
        responses={
            200: accounts_serializers.RobotAccountDetailsSerializer,
            400: accounts_serializers.StateTransitionErrorSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_state_deleted(self, request, uuid=None):
        robot_account: accounts_models.RobotAccount = self.get_object()
        try:
            robot_account.set_deleted()
            robot_account.save()
            serializer = self.get_serializer(robot_account)
            return Response(serializer.data)
        except TransitionNotAllowed:
            error_serializer = accounts_serializers.StateTransitionErrorSerializer(
                {
                    "detail": f"This transition is not allowed in the current state: {robot_account.state}"
                }
            )
            return Response(error_serializer.data, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Set robot account state to erred",
        description="Manually moves the robot account into the 'Error' state. An optional error message can be provided.",
        request=accounts_serializers.RobotAccountErrorSerializer,
        responses={
            200: accounts_serializers.RobotAccountDetailsSerializer,
            400: accounts_serializers.StateTransitionErrorSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def set_state_erred(self, request, uuid=None):
        robot_account: accounts_models.RobotAccount = self.get_object()
        error_serializer = accounts_serializers.RobotAccountErrorSerializer(
            data=request.data
        )
        error_serializer.is_valid(raise_exception=True)

        try:
            robot_account.set_error()
            if error_serializer.validated_data.get("error_message"):
                robot_account.error_message = error_serializer.validated_data.get(
                    "error_message"
                )
            robot_account.save()
            response_serializer = self.get_serializer(robot_account)
            return Response(response_serializer.data)
        except TransitionNotAllowed:
            error_serializer = accounts_serializers.StateTransitionErrorSerializer(
                {
                    "detail": f"This transition is not allowed in the current state: {robot_account.state}"
                }
            )
            return Response(error_serializer.data, status=status.HTTP_400_BAD_REQUEST)

    set_state_creating_permissions = set_state_ok_permissions = (
        set_state_request_deletion_permissions
    ) = set_state_deleted_permissions = set_state_erred_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT,
            ["resource.offering.customer"],
        )
    ]

    # Validators for state transitions
    set_state_creating_validators = [
        core_validators.StateValidator(
            RobotAccountStates.REQUESTED, state_enum=RobotAccountStates
        )
    ]
    set_state_ok_validators = [
        core_validators.StateValidator(
            RobotAccountStates.CREATING, state_enum=RobotAccountStates
        )
    ]
    set_state_request_deletion_validators = [
        core_validators.StateValidator(
            RobotAccountStates.OK, state_enum=RobotAccountStates
        )
    ]
    set_state_deleted_validators = [
        core_validators.StateValidator(
            RobotAccountStates.REQUESTED_DELETION, state_enum=RobotAccountStates
        )
    ]
    set_state_erred_validators = [
        core_validators.StateValidator(
            RobotAccountStates.OK, state_enum=RobotAccountStates
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List course accounts",
        description="Returns a paginated list of course accounts accessible to the current user.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a course account",
        description="Returns the details of a specific course account.",
    ),
    create=extend_schema(
        summary="Create a course account",
        description="Creates a new temporary course account within a specified course project.",
        examples=[
            OpenApiExample(
                "Create a course account",
                value={
                    "project": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "email": "student@example.com",
                    "description": "Account for summer course",
                },
            )
        ],
    ),
    destroy=extend_schema(
        summary="Delete (close) a course account",
        description="Deletes a course account, which triggers a 'close' operation in the backend.",
    ),
)
class CourseAccountViewSet(core_views.ActionsViewSet):
    queryset = accounts_models.CourseAccount.objects.select_related(
        "project__customer", "user"
    ).all()
    serializer_class = accounts_serializers.CourseAccountSerializer
    filterset_class = accounts_filters.CourseAccountFilter
    filter_backends = (DjangoFilterBackend,)
    lookup_field = "uuid"

    disabled_actions = ["update", "partial_update"]

    @access.shows(
        "Course accounts of projects where the caller holds "
        f"{PermissionEnum.MANAGE_COURSE_ACCOUNT.value} on the project or "
        "site-wide. Staff and support see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs

        projects = get_connected_projects_by_permission(
            user, PermissionEnum.MANAGE_COURSE_ACCOUNT
        )
        if projects:
            return qs.filter(project__in=projects)
        return qs.none()

    # A POST without data passes for support and for who holds the permission
    # on any project, and then fails validation; a create needs it on the
    # project the request names.
    @access.describes(
        access.permission(
            PermissionEnum.MANAGE_COURSE_ACCOUNT, ["project", "project.customer"]
        )
    )
    def check_create_permissions(request, view, obj=None):
        # For browsable API to show the form, we need to allow the permission check
        # without parsing request.data. The actual data validation will happen
        # during perform_create.

        # Check if this is a browsable API permission check (POST without data)
        # or a real POST with data
        is_browsable_api_check = request.method == "POST" and (
            not hasattr(request, "_full_data") or not request.data
        )

        if request.method != "POST" or is_browsable_api_check:
            # For OPTIONS, GET, or browsable API checks, just check if user can create in general
            if request.user.is_authenticated and (has_support_access(request)):
                return
            if not request.user.is_authenticated:
                raise PermissionDenied("Authentication required")
            # Check if user has permission to any course project
            projects = get_connected_projects_by_permission(
                request.user, PermissionEnum.MANAGE_COURSE_ACCOUNT
            )
            if not projects:
                raise PermissionDenied(
                    "You don't have permission to create course accounts"
                )
            return

        # For actual POST requests with data, validate the data
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.validated_data.get("project")
        if not project:
            raise PermissionDenied()
        if not (
            has_permission(request, PermissionEnum.MANAGE_COURSE_ACCOUNT, project)
            or has_permission(
                request, PermissionEnum.MANAGE_COURSE_ACCOUNT, project.customer
            )
        ):
            raise PermissionDenied()

    create_permissions = [check_create_permissions]
    destroy_permissions = [structure_permissions.is_owner]
    destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_COURSE_ACCOUNT,
            ["project", "project.customer"],
        )
    ]

    def perform_create(self, serializer):
        owner_username = self.request.user.username
        try:
            data = serializer.validated_data
            response_data = accounts_service_accounts.create_course_account(
                data, owner_username
            )
            username = response_data["tempAccount"].get("username")
            try:
                accounts_service_accounts.validate_course_account_username(username)
            except accounts_service_accounts.InvalidAccountUsername as exc:
                # The backend account exists already: close it if it can be named.
                accounts_service_accounts.discard_unusable_account(
                    username,
                    exc,
                    accounts_service_accounts.close_course_account_by_username,
                )
                raise ValidationError(
                    {
                        "detail": "The course account backend returned an "
                        "unusable username; no account was created."
                    }
                )
            user, _ = core_models.User.objects.get_or_create(
                username=username,
                defaults={
                    "email": response_data["tempAccount"]["email"],
                    "description": "Course Account",
                },
            )
            instance = serializer.save()
            instance.user = user
            instance.save(update_fields=["user"])
        except httpx.HTTPError as exc:
            error_details = (
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
            if "instance" in locals():
                instance.set_state_erred()
                instance.error_message = str(error_details)
                instance.error_traceback = traceback.format_exc()
                instance.save(
                    update_fields=["state", "error_message", "error_traceback"]
                )
            raise ValidationError({"detail": str(error_details)})

    @extend_schema(
        summary="Close a course account",
        description=(
            "Closing happens asynchronously against the external course-account "
            "backend. The account moves to PENDING immediately and reaches CLOSED "
            "(or ERRED, on failure) once the task completes."
        ),
        responses={202: accounts_serializers.CourseAccountSerializer},
    )
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        instance.error_message = ""
        instance.error_traceback = ""
        instance.set_state_pending()
        instance.save(update_fields=["state", "error_message", "error_traceback"])

        transaction.on_commit(
            lambda: accounts_tasks.close_course_account_task.delay(instance.uuid.hex)
        )

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    destroy_validators = [
        core_validators.StateValidator(CourseAccountState.OK, CourseAccountState.ERRED)
    ]

    @extend_schema(
        summary="Retry a failed course account",
        request=None,
        responses={202: accounts_serializers.CourseAccountSerializer},
    )
    @action(detail=True, methods=["post"])
    def retry(self, request, uuid=None):
        instance = self.get_object()
        instance.error_message = ""
        instance.error_traceback = ""
        instance.set_state_pending()
        instance.save(update_fields=["state", "error_message", "error_traceback"])

        # instance.user is only ever set once creation has already succeeded
        # (create_course_account_task sets it on success and never clears
        # it). So an ERRED account with a user got there from a *failed
        # close*, not a failed create - retrying it must re-attempt the
        # close, not create a second backend account for the same person.
        if instance.user:
            transaction.on_commit(
                lambda: accounts_tasks.close_course_account_task.delay(
                    instance.uuid.hex
                )
            )
        else:
            transaction.on_commit(
                lambda: accounts_tasks.create_course_account_task.delay(
                    instance.uuid.hex, request.user.username
                )
            )

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    retry_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_COURSE_ACCOUNT,
            ["project", "project.customer"],
        )
    ]
    retry_validators = [core_validators.StateValidator(CourseAccountState.ERRED)]

    @extend_schema(
        summary="Bulk create course accounts",
        description="Creates multiple course accounts within a specified course project in a single request.",
        request=accounts_serializers.CourseAccountsBulkCreateSerializer,
        responses={200: accounts_serializers.CourseAccountSerializer(many=True)},
        examples=[
            OpenApiExample(
                "Bulk create three course accounts",
                value={
                    "project": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "course_accounts": [
                        {"email": "student1@example.com", "description": "Student One"},
                        {"email": "student2@example.com", "description": "Student Two"},
                        {"email": "student3@example.com"},
                    ],
                },
            )
        ],
    )
    @action(detail=False, methods=["post"])
    def create_bulk(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        project = serializer.validated_data["project"]
        owner_username = request.user.username

        # Deduplicate: unique emails in this request
        seen_emails: set[str] = set()
        unique_accounts_data = []
        for account_data in serializer.validated_data["course_accounts"]:
            email = account_data["email"]
            if email not in seen_emails:
                seen_emails.add(email)
                unique_accounts_data.append(account_data)

        # Skip emails already recorded in Waldur for this project
        existing_emails = set(
            accounts_models.CourseAccount.objects.filter(
                project=project, email__in=seen_emails
            ).values_list("email", flat=True)
        )
        new_accounts_data = [
            a for a in unique_accounts_data if a["email"] not in existing_emails
        ]

        # Create placeholder CourseAccount records in PENDING state, then enqueue
        # one Celery task per record so each is processed independently.
        created_accounts = []
        with transaction.atomic():
            for account_data in new_accounts_data:
                course_account = accounts_models.CourseAccount.objects.create(
                    project=project,
                    email=account_data["email"],
                    description=account_data.get("description", ""),
                    state=CourseAccountState.PENDING,
                )
                created_accounts.append(course_account)

        for course_account in created_accounts:
            uuid_hex = course_account.uuid.hex
            transaction.on_commit(
                lambda hex=uuid_hex: accounts_tasks.create_course_account_task.delay(
                    hex, owner_username
                )
            )

        response_serializer = accounts_serializers.CourseAccountSerializer(
            created_accounts, many=True, context={"request": request}
        )
        return Response(response_serializer.data, status=status.HTTP_202_ACCEPTED)

    create_bulk_permissions = [check_create_permissions]
    create_bulk_serializer_class = (
        accounts_serializers.CourseAccountsBulkCreateSerializer
    )


class ProviderOfferingAccountsMixin:
    """Offering users and service accounts of a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    access_declarations = {
        "list_customer_service_accounts": [OFFERING_SEEN_ACCESS],
        "list_project_service_accounts": [OFFERING_SEEN_ACCESS],
        "list_course_accounts": [OFFERING_SEEN_ACCESS],
    }

    @extend_schema(
        responses={status.HTTP_200_OK: StatusSerializer},
        request=None,
        summary="Refresh offering user usernames",
        description="Triggers a refresh of usernames for all non-restricted users associated with this offering, based on the current username generation policy.",
    )
    @action(detail=True, methods=["post"])
    def refresh_offering_usernames(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        offering_users = accounts_models.OfferingUser.objects.filter(
            is_restricted=False,
            offering=offering,
            # A backed account's username is owned by its provider account and
            # refreshed by propagation; writing it here is refused.
            service_provider_account__isnull=True,
        )

        for offering_user in offering_users:
            new_username = accounts_utils.generate_username(
                offering_user.user, offering_user.offering, offering_user
            )
            if new_username != offering_user.username:
                logger.info("Updating %s username to %s", offering_user, new_username)
                offering_user.username = new_username
                # Call save() without update_fields to trigger state transition logic
                # This ensures state is updated from CREATION_REQUESTED to OK when username becomes available
                offering_user.save()

        return Response(
            status=status.HTTP_200_OK,
            data={"status": _("Offering user usernames have been changed.")},
        )

    refresh_offering_usernames_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            catalog_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    refresh_offering_usernames_validators = [
        core_validators.StateValidator(OfferingStates.ACTIVE),
        validate_offering_username_generation_policy,
    ]

    @extend_schema(
        summary="Warnings about an offering's accounts",
        description=(
            "What needs the service provider's attention about the offering's "
            "accounts: how many carry each account warning, members expected to "
            "hold an account who have none, accounts hidden by profile "
            "completeness, offering-level warnings and resources the site agent "
            "does not sync."
        ),
        responses={200: accounts_serializers.OfferingUserWarningsSerializer},
    )
    @action(detail=True, methods=["get"])
    def offering_user_warnings(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        # Counted over the accounts the caller's list shows, so that each count
        # is what its filter returns.
        if request.user.is_staff or request.user.is_support:
            accounts = accounts_models.OfferingUser.objects.all()
        else:
            accounts = get_allowed_offering_users_for_user(
                request.user, include_consent_filtering=True, action="list"
            )
        serializer = accounts_serializers.OfferingUserWarningsSerializer(
            account_warnings.offering_warnings(offering, accounts),
            context={
                "request": request,
                "exposed_attributes": (
                    catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                        offering
                    )
                ),
            },
        )
        return Response(serializer.data)

    offering_user_warnings_permissions = [account_warnings.can_see_offering_warnings]

    @extend_schema(
        summary="List customer service accounts for an offering",
        description="Returns a paginated list of customer-level service accounts for customers who have resources of this offering.",
        responses=accounts_serializers.CustomerServiceAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_customer_service_accounts(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        project_ids = (
            resources_models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=resources_models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        customer_ids = (
            structure_models.Project.objects.filter(
                id__in=project_ids,
            )
            .values_list("customer_id", flat=True)
            .distinct()
        )
        service_accounts = accounts_models.CustomerServiceAccount.objects.filter(
            customer_id__in=customer_ids,
        )
        page = self.paginate_queryset(service_accounts)
        serializer = accounts_serializers.CustomerServiceAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="List project service accounts for an offering",
        description="Returns a paginated list of project-level service accounts for projects that have resources of this offering.",
        responses=accounts_serializers.ProjectServiceAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_project_service_accounts(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        project_ids = (
            resources_models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=resources_models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        service_accounts = accounts_models.ProjectServiceAccount.objects.filter(
            project_id__in=project_ids,
        )
        page = self.paginate_queryset(service_accounts)
        serializer = accounts_serializers.ProjectServiceAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="List course accounts for an offering",
        description="Returns a paginated list of course accounts for projects that have resources of this offering.",
        responses=accounts_serializers.CourseAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_course_accounts(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        project_ids = (
            resources_models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=resources_models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        course_accounts = accounts_models.CourseAccount.objects.filter(
            project_id__in=project_ids,
        ).select_related("project__customer", "user")
        page = self.paginate_queryset(course_accounts)
        serializer = accounts_serializers.CourseAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)


class ServiceProviderAccountsMixin:
    """Account options, offering usernames and robot accounts of a service provider.

    Its actions are served under /api/marketplace-service-providers/: the
    composition root, waldur_mastermind.marketplace.service_providers, mixes
    it into ServiceProviderViewSet, so the service provider is looked up as
    for every other action there.
    """

    set_offerings_username_permissions = [
        permission_factory(
            PermissionEnum.SET_SERVICE_PROVIDER_OFFERINGS_USERNAME,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="Set offering username for a user",
        description="Sets or updates the offering-specific username for a user across all offerings managed by the service provider that the user has access to.",
        request=accounts_serializers.SetOfferingsUsernameSerializer,
        responses={status.HTTP_201_CREATED: None},
    )
    @action(detail=True, methods=["POST"])
    def set_offerings_username(self, request, uuid=None):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user_uuid = serializer.validated_data["user_uuid"]
        username = serializer.validated_data["username"]

        try:
            user = core_models.User.objects.get(uuid=user_uuid)
        except core_models.User.DoesNotExist:
            validation_message = f"A user with the uuid [{user_uuid}] is not found."
            raise rf_exceptions.ValidationError(_(validation_message))

        user_projects_ids = get_connected_projects(user)
        offering_ids = (
            resources_models.Resource.objects.exclude(state=ResourceStates.TERMINATED)
            .filter(
                project_id__in=user_projects_ids,
                offering__customer=self.get_object().customer,
            )
            .values_list("offering_id", flat=True)
        )

        # One transaction: the allocator can raise 409 when a pool is exhausted,
        # and this action is the entry point of the Terraform provisioning flow —
        # failing on the third of five offerings must not leave the first two
        # half-applied.
        with transaction.atomic():
            for offering in catalog_models.Offering.objects.filter(
                id__in=set(offering_ids)
            ):
                offering_user, created = accounts_utils.create_offering_user(
                    user, offering, username=username
                )
                if offering_user.is_provider_backed:
                    # The model refuses this write, but a bare 500 from the
                    # collector is no use to the caller: say which account owns
                    # the name, as OfferingUserSerializer.validate does.
                    parent = offering_user.service_provider_account
                    raise rf_exceptions.ValidationError(
                        _(
                            "The account for %(offering)s is owned by service "
                            "provider account %(uuid)s. Change the username "
                            "there; every offering account of this user at the "
                            "provider follows it."
                        )
                        % {"offering": offering.name, "uuid": parent.uuid.hex}
                    )
                old_username = offering_user.username
                previous_home_dir = (offering_user.backend_metadata or {}).get(
                    "homeDir"
                )
                # Update username - only set if non-empty to avoid unwanted state transitions
                if username:
                    offering_user.username = username
                else:
                    logger.info(
                        "ServiceProvider set_offerings_username called with empty username: service_provider_uuid=%s user_uuid=%s offering_id=%s actor_uuid=%s",
                        uuid,
                        user_uuid.hex,
                        offering.id,
                        getattr(request.user, "uuid", None) and request.user.uuid.hex,
                    )
                # Populate the POSIX projection (UID, primary GID, home directory,
                # login shell). Without this an account first materialised here
                # carries a username and empty backend_metadata, so the site agent
                # has nothing to write into the provider's directory. The allocator
                # is idempotent and shares the user's identity across the provider's
                # offerings, so repeated calls keep handing out the same values.
                accounts_utils.setup_linux_related_data(offering_user, offering)
                # Same rule as OfferingUsersViewSet.perform_update: the derived
                # home directory is re-applied only when the stored one was
                # absent or still matched the previous username. An operator's
                # explicit override survives both paths.
                prefix = offering.resolve_account_setting("homedir_prefix", "/home/")
                if previous_home_dir not in (None, f"{prefix}{old_username}"):
                    offering_user.backend_metadata["homeDir"] = previous_home_dir
                # save() without update_fields so OfferingUser.save() runs the FSM
                # transition once the username becomes available.
                offering_user.save()

        return Response(
            {
                "detail": _("Offering users have been set."),
            },
            status=status.HTTP_201_CREATED,
        )

    set_offerings_username_serializer_class = (
        accounts_serializers.SetOfferingsUsernameSerializer
    )

    @extend_schema(
        summary="Report username conflicts before adopting provider accounts",
        description=(
            "Lists every user whose offering accounts at this provider disagree "
            "about the username, with the evidence needed to choose which one "
            "survives: how many offerings use it, whether any of those accounts "
            "belongs to a user with a live resource, and the home directories "
            "recorded for it. An empty list means the provider can adopt "
            "provider-level accounts without operator input."
        ),
        request=None,
        responses={
            status.HTTP_200_OK: accounts_serializers.ProviderUsernameConflictSerializer(
                many=True
            )
        },
    )
    @action(detail=True, methods=["get"])
    def username_conflicts(self, request, uuid=None):
        provider: catalog_models.ServiceProvider = self.get_object()
        conflicts = accounts_utils.provider_username_conflicts(provider)
        return Response(conflicts, status=status.HTTP_200_OK)

    username_conflicts_permissions = [structure_permissions.is_owner]

    @extend_schema(
        summary="Adopt provider-level accounts",
        description=(
            "Backs every offering account at this provider with one provider-level "
            "account per user, so a person resolves to a single username and POSIX "
            "identity across the provider's offerings.\n\n"
            "Users whose accounts already agree are adopted without input. A user "
            "whose accounts disagree must be given a surviving username in "
            "'resolutions', keyed by user UUID — see the 'username_conflicts' "
            "action. The call is refused while any conflict is unresolved, rather "
            "than adopting part of the provider and leaving the rest on the old "
            "per-offering behavior."
        ),
        request=accounts_serializers.AdoptProviderAccountsSerializer,
        responses={
            status.HTTP_200_OK: accounts_serializers.AdoptProviderAccountsResponseSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def adopt_provider_accounts(self, request, uuid=None):
        provider: catalog_models.ServiceProvider = self.get_object()
        serializer = accounts_serializers.AdoptProviderAccountsSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        result = accounts_utils.adopt_provider_accounts(
            provider, serializer.validated_data.get("resolutions") or {}
        )
        return Response(result, status=status.HTTP_200_OK)

    adopt_provider_accounts_permissions = [structure_permissions.is_owner]

    adopt_provider_accounts_serializer_class = (
        accounts_serializers.AdoptProviderAccountsSerializer
    )

    @extend_schema(
        summary="Preview a change of the provider's account options",
        description=(
            "Shows what a change of the provider's account options would do, "
            "without saving it: each offering's account settings before and after, "
            "the offering accounts that would be renamed, the provider accounts "
            "that keep their names, and what a new person would get. The options "
            "are merged into the current ones key by key, as the provider update "
            "does; a blank value removes a setting."
        ),
        request=accounts_serializers.AccountOptionsChangeSerializer,
        responses={
            status.HTTP_200_OK: accounts_serializers.AccountOptionsPreviewSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def account_options_preview(self, request, uuid=None):
        provider: catalog_models.ServiceProvider = self.get_object()
        serializer = accounts_serializers.AccountOptionsChangeSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        proposed = catalog_serializers.merge_account_options(
            provider.account_options, serializer.validated_data["account_options"]
        )
        preview = provider_accounts.preview_account_options(provider, proposed)
        preview["warnings"] = project_groups.switch_warnings(provider, proposed)
        return Response(preview, status=status.HTTP_200_OK)

    account_options_preview_permissions = [structure_permissions.is_owner]

    account_options_preview_serializer_class = (
        accounts_serializers.AccountOptionsChangeSerializer
    )

    robot_account_customers_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_CUSTOMERS,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List customers with robot accounts",
        description="Returns a paginated list of customers who have robot accounts for resources managed by this service provider.",
        responses=accounts_serializers.NameUUIDSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="customer_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by customer name (case-insensitive partial match).",
            ),
        ],
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def robot_account_customers(self, request, uuid=None):
        service_provider: catalog_models.ServiceProvider = self.get_object()
        valid_states = [
            RobotAccountStates.OK,
            RobotAccountStates.REQUESTED_DELETION,
        ]
        qs = accounts_models.RobotAccount.objects.filter(
            resource__offering__customer=service_provider.customer,
            state__in=valid_states,
        )
        customer_name = request.query_params.get("customer_name")
        if customer_name:
            qs = qs.filter(resource__project__customer__name__icontains=customer_name)
        customer_ids = (
            qs.order_by().values_list("resource__project__customer_id").distinct()
        )
        customers = structure_models.Customer.objects.filter(
            id__in=customer_ids
        ).order_by("name")
        page = self.paginate_queryset(customers)
        data = accounts_serializers.NameUUIDSerializer(page, many=True).data
        return self.get_paginated_response(data)

    robot_account_projects_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_PROJECTS,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List projects with robot accounts",
        description="Returns a paginated list of projects which have robot accounts for resources managed by this service provider.",
        responses=accounts_serializers.NameUUIDSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="project_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by project name (case-insensitive partial match).",
            ),
        ],
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def robot_account_projects(self, request, uuid=None):
        service_provider: catalog_models.ServiceProvider = self.get_object()
        valid_states = [
            RobotAccountStates.OK,
            RobotAccountStates.REQUESTED_DELETION,
        ]
        qs = accounts_models.RobotAccount.objects.filter(
            resource__offering__customer=service_provider.customer,
            state__in=valid_states,
        )
        project_name = request.query_params.get("project_name")
        if project_name:
            qs = qs.filter(resource__offering__project__name__icontains=project_name)
        project_ids = qs.order_by().values_list("resource__project_id").distinct()
        projects = structure_models.Project.objects.filter(id__in=project_ids).order_by(
            "name"
        )
        page = self.paginate_queryset(projects)
        data = accounts_serializers.NameUUIDSerializer(page, many=True).data
        return self.get_paginated_response(data)


@extend_schema_view(
    compliance_overview=extend_schema(
        operation_id="service_provider_compliance_overview",
        summary="Get compliance overview for a service provider",
        description="Returns compliance overview statistics for all offerings managed by this service provider.",
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderComplianceOverviewSerializer(
                many=True
            )
        },
        parameters=[
            SERVICE_PROVIDER_UUID,
            OpenApiParameter(
                name="name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by offering name or compliance checklist name (case-insensitive substring).",
                required=False,
            ),
        ],
        methods=["GET"],
    ),
    offering_users=extend_schema(
        operation_id="service_provider_offering_users_compliance",
        summary="List offering users' compliance status",
        description="Returns a list of offering users with their compliance status for this service provider. Can be filtered by offering and compliance status.",
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderOfferingUserComplianceSerializer(
                many=True
            )
        },
        parameters=[
            SERVICE_PROVIDER_UUID,
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by offering UUID.",
                required=False,
                extensions={
                    "x-waldur-operation-id": "marketplace_provider_offerings_list"
                },
            ),
            OpenApiParameter(
                name="compliance_status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by compliance status: completed, pending, no_checklist.",
                required=False,
            ),
        ],
        methods=["GET"],
    ),
    checklists_summary=extend_schema(
        operation_id="service_provider_checklists_summary",
        summary="Get summary of compliance checklists",
        description="Returns a summary of all compliance checklists used by this service provider with usage counts.",
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderChecklistSummarySerializer(
                many=True
            )
        },
        parameters=[SERVICE_PROVIDER_UUID],
        methods=["GET"],
    ),
)
# Declare the nested parent path parameter at class level so it is typed for
# every operation, including the auto-generated HEAD `count` companions (the
# per-action annotations above are restricted to methods=["GET"]).
@extend_schema(parameters=[SERVICE_PROVIDER_UUID])
class ServiceProviderComplianceViewSet(rf_viewsets.GenericViewSet):
    """
    ViewSet for service providers to manage and view compliance data.

    Provides endpoints for service providers to:
    - View compliance statistics across all their offerings
    - List offering users with compliance status
    - Monitor completion rates and identify users needing attention
    """

    # Required for OpenAPI schema generation
    queryset = catalog_models.ServiceProvider.objects.none()

    # What get_service_provider checks, which every action calls first. Change
    # the two together.
    access_declarations = dict.fromkeys(
        ("compliance_overview", "offering_users", "checklists_summary"),
        [on_url_service_provider(PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS)],
    )

    def get_service_provider(self):
        """Get service provider and check permissions."""
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission_on_any_source(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS,
            service_provider,
            SERVICE_PROVIDER_SOURCES,
        ):
            raise PermissionDenied()
        return service_provider

    @extend_schema(
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderComplianceOverviewSerializer
        }
    )
    @action(detail=False, methods=["get"])
    def compliance_overview(self, request, service_provider_uuid=None):
        """Get compliance overview statistics for all offerings."""
        service_provider = self.get_service_provider()

        # Get ContentType for OfferingUser (cached after first call)
        content_type = ContentType.objects.get_for_model(accounts_models.OfferingUser)

        # Build base queryset with optimized prefetching
        base_queryset = (
            catalog_models.Offering.objects.filter(
                customer=service_provider.customer,
                compliance_checklist__isnull=False,  # Only include offerings with checklist
            )
            .select_related("compliance_checklist")  # Avoid N+1 for checklist names
            .prefetch_related(
                # Prefetch offering users
                Prefetch(
                    "offeringuser_set",
                    queryset=accounts_models.OfferingUser.objects.all(),
                )
            )
            .annotate(total_users=Count("offeringuser", distinct=True))
            .order_by("name")  # Ensure consistent ordering
        )

        # The table shows the checklist name, not the offering's, so a search
        # matches either.
        name = request.query_params.get("name")
        if name:
            base_queryset = base_queryset.filter(
                Q(name__icontains=name) | Q(compliance_checklist__name__icontains=name)
            )

        # Apply pagination to the QuerySet BEFORE processing
        paginated_offerings = self.paginate_queryset(base_queryset)
        if paginated_offerings is None:
            # No pagination requested, return empty response
            return self.get_paginated_response([])

        # Get completion data only for paginated offerings
        all_completion_data = {}
        offering_ids = [offering.id for offering in paginated_offerings]

        if offering_ids:
            # Bulk query for completions only for paginated offerings
            completions_qs = (
                checklist_models.ChecklistCompletion.objects.filter(
                    scope_content_type=content_type,
                    scope_object_id__in=accounts_models.OfferingUser.objects.filter(
                        offering_id__in=offering_ids
                    ).values("id"),
                )
                .select_related("checklist")
                .values("checklist_id", "scope_object_id", "is_completed")
            )

            # Group completion data by offering
            offering_user_to_offering = {}
            for offering in paginated_offerings:
                for user in offering.offeringuser_set.all():
                    offering_user_to_offering[user.id] = offering.id

            for completion in completions_qs:
                offering_id = offering_user_to_offering.get(
                    completion["scope_object_id"]
                )
                if offering_id:
                    if offering_id not in all_completion_data:
                        all_completion_data[offering_id] = {
                            "users_with_completions": set(),
                            "completed_users": set(),
                        }

                    all_completion_data[offering_id]["users_with_completions"].add(
                        completion["scope_object_id"]
                    )

                    if completion["is_completed"]:
                        all_completion_data[offering_id]["completed_users"].add(
                            completion["scope_object_id"]
                        )

        # Build response data from paginated offerings only
        overview_data = []
        for offering in paginated_offerings:
            # All offerings now have checklists due to filtering
            completion_data = all_completion_data.get(
                offering.id, {"users_with_completions": set(), "completed_users": set()}
            )

            users_with_completions = len(completion_data["users_with_completions"])
            completed_users = len(completion_data["completed_users"])
            pending_users = users_with_completions - completed_users
            compliance_rate = (
                (completed_users / offering.total_users) * 100
                if offering.total_users > 0
                else 0.0
            )

            overview_data.append(
                {
                    "offering_uuid": offering.uuid,
                    "offering_name": offering.name,
                    "checklist_name": offering.compliance_checklist.name,
                    "total_users": offering.total_users,
                    "users_with_completions": users_with_completions,
                    "completed_users": completed_users,
                    "pending_users": pending_users,
                    "compliance_rate": compliance_rate,
                }
            )

        # Serialize only the paginated data
        serializer = accounts_serializers.ServiceProviderComplianceOverviewSerializer(
            overview_data, many=True
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderOfferingUserComplianceSerializer
        }
    )
    @action(detail=False, methods=["get"])
    def offering_users(self, request, service_provider_uuid=None):
        """List offering users with their compliance status."""
        service_provider = self.get_service_provider()

        # Get all offering users for this service provider. When ToS
        # enforcement is on, hide users without active consent for offerings
        # that require ToS (same predicate as marketplace-offering-users).
        queryset = (
            accounts_models.OfferingUser.objects.filter(
                offering__customer=service_provider.customer
            )
            .select_related("user", "offering", "offering__compliance_checklist")
            .order_by("offering__name", "user__last_name", "user__first_name")
        )
        queryset = accounts_utils.filter_offering_users_queryset_by_consent(queryset)

        # Apply filters
        offering_uuid = request.query_params.get("offering_uuid")
        if offering_uuid:
            queryset = queryset.filter(offering__uuid=offering_uuid)

        compliance_status = request.query_params.get("compliance_status")
        if compliance_status:
            if compliance_status == "no_checklist":
                queryset = queryset.filter(offering__compliance_checklist__isnull=True)
            elif compliance_status == "completed":
                # Users with completed checklists
                content_type = ContentType.objects.get_for_model(
                    accounts_models.OfferingUser
                )
                completed_ids = checklist_models.ChecklistCompletion.objects.filter(
                    is_completed=True,
                    scope_content_type=content_type,
                    checklist__offerings__customer=service_provider.customer,
                ).values_list("scope_object_id", flat=True)
                queryset = queryset.filter(id__in=completed_ids)
            elif compliance_status == "pending":
                # Users with incomplete or missing completions
                content_type = ContentType.objects.get_for_model(
                    accounts_models.OfferingUser
                )
                completed_ids = checklist_models.ChecklistCompletion.objects.filter(
                    is_completed=True,
                    scope_content_type=content_type,
                    checklist__offerings__customer=service_provider.customer,
                ).values_list("scope_object_id", flat=True)
                queryset = queryset.exclude(id__in=completed_ids).exclude(
                    offering__compliance_checklist__isnull=True
                )

        # Paginate results
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = (
                accounts_serializers.ServiceProviderOfferingUserComplianceSerializer(
                    page, many=True, context={"request": request}
                )
            )
            return self.get_paginated_response(serializer.data)

        serializer = (
            accounts_serializers.ServiceProviderOfferingUserComplianceSerializer(
                queryset, many=True, context={"request": request}
            )
        )
        return Response(serializer.data)

    @extend_schema(
        responses={
            status.HTTP_200_OK: accounts_serializers.ServiceProviderChecklistSummarySerializer
        }
    )
    @action(detail=False, methods=["get"])
    def checklists_summary(self, request, service_provider_uuid=None):
        """Get summary of all checklists used by this service provider's offerings."""
        service_provider = self.get_service_provider()

        # Create a more efficient query that gets unique checklists with all needed data
        checklists_queryset = (
            checklist_models.Checklist.objects.filter(
                offerings__customer=service_provider.customer,
                offerings__compliance_checklist__isnull=False,
            )
            .with_questions_count()
            .annotate(offerings_count=Count("offerings", distinct=True))
            .distinct()
            .order_by("-offerings_count", "name")
        )

        # Apply pagination to the QuerySet
        page = self.paginate_queryset(checklists_queryset)
        if page is not None:
            # Transform paginated checklists to expected format
            summary_data = [
                {
                    "checklist_uuid": checklist.uuid,
                    "checklist_name": checklist.name,
                    "questions_count": checklist.questions_count,
                    "offerings_count": checklist.offerings_count,
                }
                for checklist in page
            ]

            serializer = accounts_serializers.ServiceProviderChecklistSummarySerializer(
                summary_data, many=True
            )
            return self.get_paginated_response(serializer.data)

        # Fallback for no pagination (shouldn't happen with DRF pagination enabled)
        summary_data = [
            {
                "checklist_uuid": checklist.uuid,
                "checklist_name": checklist.name,
                "questions_count": checklist.questions_count,
                "offerings_count": checklist.offerings_count,
            }
            for checklist in checklists_queryset
        ]

        serializer = accounts_serializers.ServiceProviderChecklistSummarySerializer(
            summary_data, many=True
        )
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        summary="List project service accounts for a service provider",
        description="""Returns a paginated list of project service accounts that have access to resources managed by the provider.

        This includes:
        - Projects with active resources of the service provider.
        - Service accounts with non-blank usernames.
        """,
        parameters=[
            SERVICE_PROVIDER_UUID,
        ],
    )
)
class ServiceProviderProjectServiceAccountsViewSet(
    mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = accounts_serializers.ProjectServiceAccountSerializer
    queryset = accounts_models.ProjectServiceAccount.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.ProjectServiceAccountFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            on_url_service_provider(
                PermissionEnum.LIST_SERVICE_PROVIDER_SERVICE_ACCOUNTS, ["customer"]
            )
        ]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_SERVICE_ACCOUNTS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        service_provider = self.get_service_provider()

        resources = resources_provider_consumer_queries.get_service_provider_resources(
            service_provider
        )
        project_ids = resources.values_list("project_id", flat=True)

        return self.queryset.filter(
            project_id__in=project_ids,
        ).exclude(username=None)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        return {
            **context,
            "service_provider": self.get_service_provider(),
        }

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset)


@extend_schema_view(
    list=extend_schema(
        summary="List course project accounts for a service provider",
        description="""Returns a paginated list of course project accounts that have access to resources managed by the provider.

        This includes:
        - Projects with active resources of the service provider.
        - Course accounts with non-blank users.
        """,
        parameters=[
            SERVICE_PROVIDER_UUID,
        ],
    )
)
class ServiceProviderCourseAccountsViewSet(
    mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = accounts_serializers.CourseAccountSerializer
    queryset = accounts_models.CourseAccount.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.CourseAccountFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            on_url_service_provider(
                PermissionEnum.LIST_SERVICE_PROVIDER_COURSE_ACCOUNTS, ["customer"]
            )
        ]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_COURSE_ACCOUNTS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        service_provider = self.get_service_provider()

        resources = resources_provider_consumer_queries.get_service_provider_resources(
            service_provider
        )
        project_ids = resources.values_list("project_id", flat=True)

        return self.queryset.filter(
            project_id__in=project_ids,
        ).exclude(user=None)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        return {
            **context,
            "service_provider": self.get_service_provider(),
        }

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset)
