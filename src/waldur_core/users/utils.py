import collections
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import httpx
import requests
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.signing import BadSignature, TimestampSigner
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from waldur_core.core import access
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReviewStates
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.slots import Slot
from waldur_core.media.validators import parse_email_list
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    build_role_index,
    get_create_permission,
    get_customer,
    get_permissions,
    get_scope_ancestors,
    get_scope_ids,
    get_users_with_permission,
    get_valid_content_types,
    has_permission,
    has_unexpired_permission,
)
from waldur_core.structure import managers as structure_managers
from waldur_core.users import models
from waldur_core.users.enums import InvitationState

if TYPE_CHECKING:
    from waldur_core.core.models import UuidMixin

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExternalProfileProvider:
    """The user's profile in an external directory (``waldur_freeipa``): the
    profile created during invitation provisioning, and the username it holds,
    which an offering whose username policy follows the directory gives its
    accounts."""

    generate_safe_username: Callable[[str], str]
    get_or_create_profile: Callable[[Any, str, str], tuple[Any, bool]]
    # The user's username in the directory; "" without a profile.
    get_username: Callable[[core_models.User], str]
    handled_errors: tuple[type[BaseException], ...] = ()


# Filled from the directory app's ready(); the waldur.users.E001 system check
# fails when that app is installed but left it empty.
external_profile_provider = Slot[ExternalProfileProvider](
    "external_profile_provider", providing_app="waldur_freeipa"
)


def register_external_profile_provider(provider: ExternalProfileProvider) -> None:
    """Register an external profile provider used during invitation provisioning."""
    external_profile_provider.register(provider)


def get_profile_provider_errors() -> tuple[type[BaseException], ...]:
    """Return exception classes expected from ``get_or_create_profile``."""
    base: tuple[type[BaseException], ...] = (requests.RequestException,)
    if (provider := external_profile_provider.get()) is None:
        return base
    return (*provider.handled_errors, *base)


def get_external_profile_username(user: core_models.User) -> str:
    """The user's username in the external directory; "" without one."""
    if (provider := external_profile_provider.get()) is None:
        return ""
    return provider.get_username(user)


# Calls and proposals are valid invitation scopes, but the shared
# users/invitation_created template is phrased for organization and project
# roles, so they render their own notifications instead. Scopes are matched by
# model label rather than by class because waldur_core must not import
# waldur_mastermind.
CALL_LABEL = "proposal.call"
PROPOSAL_LABEL = "proposal.proposal"
PROJECT_LABEL = "structure.project"

DEFAULT_INVITATION_EVENT_TYPE = "invitation_created"

SCOPE_INVITATION_EVENT_TYPES = {
    CALL_LABEL: "call_invitation_created",
    PROPOSAL_LABEL: "proposal_invitation_created",
}


def get_invitation_event_type(invitation: models.Invitation) -> str:
    """Return the notification key matching the invitation scope."""
    if invitation.scope is None:
        return DEFAULT_INVITATION_EVENT_TYPE
    return SCOPE_INVITATION_EVENT_TYPES.get(
        invitation.scope._meta.label_lower, DEFAULT_INVITATION_EVENT_TYPE
    )


def get_scope_specific_context(scope) -> dict[str, Any]:
    """Return extra template variables for the invitation scope."""
    label = scope._meta.label_lower
    if label == CALL_LABEL:
        return {"organizer_name": scope.manager.customer.name}
    if label == PROPOSAL_LABEL:
        return {
            "call_name": scope.round.call.name,
            "round_cutoff_time": scope.round.cutoff_time,
        }
    # A start date that has arrived needs no warning: the project is open,
    # and "accept before then" would describe a day that is already here.
    if (
        label == PROJECT_LABEL
        and scope.start_date
        and scope.start_date > timezone.localdate()
    ):
        return {"project_start_date": scope.start_date}
    return {}


def get_invitation_context(invitation: models.Invitation, sender):
    context: dict[str, Any] = {
        "extra_invitation_text": invitation.extra_invitation_text
    }

    if invitation.scope is None:
        raise ValueError(
            f"Invitation {invitation.uuid} has no scope - "
            "the related object may have been deleted"
        )

    context.update(
        dict(
            type=str(
                invitation.scope._meta.verbose_name
            ),  # convert from proxy object to real string
            name=invitation.scope.name,
            role=invitation.role.description,
        )
    )
    context.update(get_scope_specific_context(invitation.scope))
    context["sender"] = sender
    context["invitation"] = invitation
    return context


def get_invitation_token(invitation, user):
    signer = TimestampSigner()
    payload = f"{user.uuid.hex}.{invitation.uuid.hex}"
    return signer.sign(payload)


# Who may approve or reject a requested invitation with a token that
# parse_invitation_token accepts, for the API schema.
SIGNED_APPROVAL_LINK = access.custom(
    "Anyone with the signed link emailed to staff for an invitation awaiting "
    "approval, while the staff user it names is active staff; no sign-in."
)


def parse_invitation_token(token):
    signer = TimestampSigner()
    try:
        payload = signer.unsign(
            token, max_age=settings.WALDUR_CORE["INVITATION_MAX_AGE"]
        )
    except BadSignature:
        raise serializers.ValidationError("Invalid signature.")

    parts = payload.split(".")
    if len(parts) != 2:
        raise serializers.ValidationError("Invalid payload.")

    user_uuid = parts[0]
    invitation_uuid = parts[1]

    if not core_utils.is_uuid_like(user_uuid):
        raise serializers.ValidationError("Invalid user UUID.")

    try:
        user = core_models.User.objects.filter(
            uuid=parts[0], is_active=True, is_staff=True
        ).get()
    except core_models.User.DoesNotExist:
        raise serializers.ValidationError("Invalid user UUID.")

    if not core_utils.is_uuid_like(invitation_uuid):
        raise serializers.ValidationError("Invalid invitation UUID.")

    try:
        invitation = models.Invitation.objects.get(
            uuid=parts[1], state=InvitationState.REQUESTED
        )
    except models.Invitation.DoesNotExist:
        raise serializers.ValidationError("Invalid invitation UUID.")

    return user, invitation


def normalize_username(username):
    return "".join(c if c.isalnum() else "_" for c in username.lower())


def generate_safe_username(username):
    if (provider := external_profile_provider.get()) is not None:
        return provider.generate_safe_username(username)
    return normalize_username(username)[:32]


@transaction.atomic
def get_or_create_user(invitation):
    if invitation.civil_number:
        user = core_models.User.objects.filter(
            civil_number=invitation.civil_number
        ).first()
        if user:
            return user, False

    # Not an account whose user set the address themselves
    # (User.find_by_email): the invitation would hand it to that address.
    user = next(
        (
            user
            for user in core_models.User.objects.filter(email=invitation.email)
            if not user.email_set_by_user
        ),
        None,
    )
    if user:
        return user, False

    username = normalize_username(invitation.email)
    user = core_models.User.objects.filter(username=username).first()
    if user:
        return user, False

    # Create user with minimal data - profile fields should come from IdP or self-assertion,
    # not from invitation. Invitation fields are for email personalization only.
    user = core_models.User.objects.create_user(
        username=username,
        email=invitation.email,
        registration_method="FREEIPA",
    )
    user.set_unusable_password()
    user.save()
    return user, True


def get_or_create_profile(user, username, password):
    if (provider := external_profile_provider.get()) is None:
        logger.warning(
            "No external profile provider registered; skipping profile creation for user %s.",
            getattr(user, "id", user),
        )
        return None, False
    return provider.get_or_create_profile(user, username, password)


def get_invitation_link(uuid):
    return core_utils.format_homeport_link("invitation/{uuid}/", uuid=uuid)


def get_scope_link(scope_type, scope_uuid):
    scope_to_homeport_prefix_map = {
        "project": "projects",
        "organization": "organizations",
        "call": "calls",
        "proposal": "proposals",
        "resource": "resources",
        "resource project": "resource-projects",
        # Offerings are a valid invitation scope (see TYPE_MAP). The
        # provider-side offering page is nested under its customer, so link to
        # the public offering route, which is keyed by the offering uuid alone.
        "offering": "marketplace-public-offering",
        # An infosystem environment's team takes invitations too; its page is
        # keyed by uuid.
        "infosystem environment": "infosystem-environments",
    }
    # ``scope_type`` is the model's verbose_name and its capitalization is not
    # consistent across models — Customer declares "organization" while
    # Offering declares "Offering". Match case-insensitively so a capitalized
    # verbose_name does not silently fall through to /unknown/.
    api_suffix = scope_to_homeport_prefix_map.get(str(scope_type).lower(), "unknown")
    if api_suffix == "unknown":
        logger.warning(
            "No HomePort route is mapped for invitation scope type %s; "
            "the notification will contain a dead scope link.",
            scope_type,
        )
    return core_utils.format_homeport_link(
        "{api_suffix}/{scope_uuid}/", api_suffix=api_suffix, scope_uuid=scope_uuid
    )


# Predicates ``predicate(request, scope) -> bool`` that admit someone to manage
# invitations for a scope they oversee without holding its team permission,
# e.g. a call manager over a proposal of the call. Apps register theirs in
# ``AppConfig.ready``; role-specific rules stay with the role change guards.
_invitation_scope_overseers: list = []

# The same rule for listing: ``scopes(user) -> QuerySet`` of the scopes the
# user oversees.
_overseen_invitation_scopes: list = []


def register_invitation_scope_overseer(predicate, scopes) -> None:
    _invitation_scope_overseers.append(predicate)
    _overseen_invitation_scopes.append(scopes)


def overseen_invitation_scopes(user) -> list:
    """Querysets of the scopes whose invitations ``user`` manages by
    overseeing them, one per registered overseer."""
    return [scopes(user) for scopes in _overseen_invitation_scopes]


def oversees_invitation_scope(request, scope) -> bool:
    """Whether a registered overseer predicate admits the requester to
    ``scope``."""
    return any(overseer(request, scope) for overseer in _invitation_scope_overseers)


def invitation_authority(request, invitation) -> dict:
    """The fields that make ``invitation`` rest on the requester's authority
    instead of its inviter's, for the role change guards to read on acceptance.

    When that changes whether it rests on overseeing the scope, the requester
    becomes the inviter: the role is granted on their authority, and its event
    names them.
    """
    oversees = oversees_invitation_scope(request, invitation.scope)
    fields: dict = {"inviter_oversees_scope": oversees}
    if oversees != bool(invitation.inviter_oversees_scope):
        fields["created_by"] = request.user
    return fields


# What can_manage_invitation_with lets through, for the API schema. Change the
# two together.
MANAGES_INVITATION_SCOPE = access.custom(
    "Staff, or a caller who may grant roles in the invitation's scope: who holds "
    "the scope's create permission (such as PROJECT.CREATE_PERMISSION) on the "
    "scope, its project, its organization or site-wide, or for a call on the "
    "call's managing organization; who holds CUSTOMER.CREATE_PERMISSION on its "
    "organization; or who oversees the scope, as a call's managers oversee its "
    "proposals. Nobody may for a deleted project."
)


def can_manage_invitation_with(request, scope, role_index=None):
    """Whether the user may manage an invitation whose scope is ``scope``.

    ``role_index`` is an optional lookup table from
    ``permissions.utils.build_role_index``, threaded straight through to every
    ``has_permission`` call so a batched caller runs this exact decision tree
    rather than a second, drifting copy of it.
    """
    # Check if the scope is a soft-deleted project
    if scope._meta.model_name == "project" and getattr(scope, "is_removed", False):
        return False

    if has_staff_access(request):
        return True

    permission = get_create_permission(scope)
    if not permission:
        return False

    if has_permission(request, permission, scope, role_index):
        return True

    # Walk up to the parent project (e.g. Resource → Project) so project
    # admins/managers can invite into resources within their project. A
    # project role past its expiration time does not count here, as on
    # add_user, even before the expiry task has deactivated it.
    project = getattr(scope, "project", None)
    if (
        project is not None
        and has_permission(request, permission, project, role_index)
        and has_unexpired_permission(request, permission, project)
    ):
        return True

    if oversees_invitation_scope(request, scope):
        return True

    try:
        customer = get_customer(scope)
    except AttributeError:
        # A scope with no organisation of its own (a proposal) has no
        # organisation-level authority to fall back to.
        return False
    if has_permission(request, permission, customer, role_index):
        return True

    # Also allow users who have authority over the customer org itself (e.g. CUSTOMER.OWNER)
    # to manage invitations for any nested scope (project, offering, etc.).
    if customer is not scope:
        customer_permission = get_create_permission(customer)
        if customer_permission and has_permission(
            request, customer_permission, customer, role_index
        ):
            return True

    # In the call scope, to allow call_organizer role to manage invitation, we have to set permission scope to callmanagingorganisation
    if scope._meta.model_name == "call" and customer.callmanagingorganisation:
        if has_permission(
            request, permission, customer.callmanagingorganisation, role_index
        ):
            return True

    return False


# What can_create_projects_by_invitation lets through, for the API schema.
# Change the two together.
CREATES_PROJECTS_BY_INVITATION = access.custom(
    "For an invitation that creates a project, also staff or "
    "PROJECT.CREATE_PERMISSION on its organization."
)


def can_create_projects_by_invitation(request, customer, role_index=None):
    """Whether the user may have an invitation create projects in ``customer``.

    Being allowed to invite to the invitation's scope is not enough: a project
    manager may invite to their own project, but not add projects to the
    organization or people to its other projects.
    """
    if has_staff_access(request):
        return True
    return has_permission(
        request, PermissionEnum.CREATE_PROJECT_PERMISSION, customer, role_index
    )


# What can_manage_permission_request lets through, for the API schema. Change
# the two together.
MANAGES_PERMISSION_REQUEST = access.custom(
    "Staff, or a caller who may grant roles in the scope of the request's "
    "invitation. For an invitation that creates a project, instead staff or "
    "PROJECT.CREATE_PERMISSION on its organization."
)


def can_manage_permission_request(request, invitation, role_index=None):
    # Approving an auto_create_project invitation creates a project and grants a
    # PROJECT role on it (see PermissionRequest.approve), so the relevant authority
    # is project creation within the customer rather than customer membership
    # management. Without this, a customer role that has CREATE_PROJECT_PERMISSION
    # but not CREATE_CUSTOMER_PERMISSION is offered the approve action in the UI
    # yet receives a 404 from the API.
    if invitation.auto_create_project:
        return can_create_projects_by_invitation(
            request, invitation.customer, role_index
        )
    return can_manage_invitation_with(request, invitation.scope, role_index)


def get_manageable_permission_requests(request):
    """Pending permission requests the user is actually able to act on.

    ``can_manage_permission_request`` is the authority — it is what
    ``PermissionRequestViewSet.perform_action`` gates on — but it walks scope
    parents and branches on ``auto_create_project``, so it has no single SQL
    equivalent. Narrowing in SQL to the scopes the user holds a create-role on
    (plus their customers) and confirming each candidate in Python keeps a
    badge count and the approve endpoint from ever disagreeing.

    Deliberately not ``filter_queryset_for_user``: ``PermissionRequest`` has no
    ``list_permission``, so that yields who may *see* a request — any role on
    the customer, plus its author — not who may approve it.

    Staff are narrowed by the same SQL as everyone else even though
    ``can_manage_permission_request`` lets them approve anything: this backs a
    personal dashboard, not an admin queue, matching how the resource and
    invoice providers scope staff to their own organizations.

    The per-candidate confirmation runs against a role index built once up
    front, so the query count stays flat rather than growing with the number of
    pending requests — see ``_build_permission_request_role_index``.
    """
    user = request.user
    subquery = Q(
        invitation__customer__in=structure_managers.get_connected_customers(user)
    )
    for content_type in get_valid_content_types():
        permission = get_create_permission(content_type.model_class())
        if not permission:
            continue
        subquery |= Q(
            invitation__content_type=content_type,
            invitation__object_id__in=get_scope_ids(
                user, content_type, permission=permission
            ),
        )

    candidates = list(
        models.PermissionRequest.objects.filter(subquery, state=ReviewStates.PENDING)
        .select_related(
            "invitation",
            "invitation__customer",
            "invitation__role",
            "invitation__project_role",
            "created_by",
        )
        # can_manage_invitation_with reads invitation.scope, a generic FK, so
        # without this each candidate costs its own query.
        .prefetch_related("invitation__scope")
    )
    role_index = _build_permission_request_role_index(user, candidates)
    return [
        permission_request
        for permission_request in candidates
        if can_manage_permission_request(
            request, permission_request.invitation, role_index
        )
    ]


def _build_permission_request_role_index(user, permission_requests):
    """Pre-answer every role lookup ``can_manage_permission_request`` will make.

    The prefetch above only spares the generic-FK fetch; without this, each
    candidate still costs up to four ``has_permission`` queries as the tree
    walks scope → parent project → customer → call organiser. That is a per-row
    cost on an endpoint hit on every page load.

    The pairs collected here deliberately **over-cover** the decision tree
    rather than mirroring it — a pair the tree never consults only widens an
    ``IN`` list, whereas a pair it consults but which is missing falls back to
    its own query (see ``has_permission``). So this stays correct as the tree
    changes.
    """
    pairs = []
    for permission_request in permission_requests:
        invitation = permission_request.invitation
        customer = invitation.customer
        scope = invitation.scope
        permissions = {PermissionEnum.CREATE_PROJECT_PERMISSION}
        if scope is not None:
            permissions.add(get_create_permission(scope))
        if customer is not None:
            permissions.add(get_create_permission(customer))
        scopes = [customer]
        if scope is not None:
            scopes.extend(get_scope_ancestors(scope))
            if scope._meta.model_name == "call" and customer is not None:
                scopes.append(
                    getattr(customer, "callmanagingorganisation", None),
                )
        for permission in permissions:
            for candidate_scope in scopes:
                pairs.append((permission, candidate_scope))
    return build_role_index(user, pairs)


def project_invitation_is_held_for_start(project) -> bool:
    """Whether a project invitation must wait until the project starts.

    A start date in the future holds the invitation: it is not sent and
    cannot be accepted. An organisation can allow invitations to be sent
    and accepted immediately. Resource orders still wait for the start date.
    """
    start = project.start_date
    if not start or start <= timezone.localdate():
        return False
    return not project.customer.allow_project_invitations_before_start


def get_invitation_duplicates(scope, invitations):
    if not invitations:
        return []

    pair_conditions = Q()
    for item in invitations:
        pair_conditions |= Q(email__iexact=item["email"], role=item["role"])

    pending_states = [
        InvitationState.PENDING,
        InvitationState.PENDING_PROJECT,
        InvitationState.REQUESTED,
    ]
    existing_invitations = (
        models.Invitation.objects.filter(
            content_type=ContentType.objects.get_for_model(scope),
            object_id=scope.id,
            state__in=pending_states,
        )
        .filter(pair_conditions)
        .order_by("created")
    )

    existing_by_pair = {}
    for invitation in existing_invitations:
        key = (invitation.email.lower(), invitation.role.uuid)
        if key not in existing_by_pair:
            existing_by_pair[key] = invitation

    duplicates = []
    added = set()
    seen = set()
    for item in invitations:
        key = (item["email"].lower(), item["role"].uuid)
        is_request_duplicate = key in seen
        seen.add(key)
        if key in added:
            continue
        if key in existing_by_pair or is_request_duplicate:
            existing = existing_by_pair.get(key)
            duplicates.append(
                {
                    "email": item["email"],
                    "role": item["role"].uuid,
                    "existing_invitation_uuid": (
                        existing.uuid if existing is not None else None
                    ),
                }
            )
            added.add(key)

    return duplicates


def get_invitation_existing_roles(scope, invitations):
    """Active roles the invitees already hold in ``scope``.

    The invitee is known only by email here, so resolution goes through
    ``User.email``, which carries no unique constraint: one address may resolve
    to several accounts, and the roles of all of them are reported. Entries are
    keyed by (email as written, requested role, held role) and carry no user
    identity, so two accounts sharing an address and a role collapse into one
    entry, while two rows differing only in case each keep their own.

    This reports what the scope holds, not what a grant would do — acceptance is
    decided for the accepting user by ``validate_role_grant``, which also
    consults INVITATION_DISABLE_MULTIPLE_ROLES and ONLY_ONE_PROJECT_MANAGER. The
    caller decides how loudly to say it.
    """
    if not invitations:
        return []

    email_conditions = Q()
    for item in invitations:
        email_conditions |= Q(email__iexact=item["email"])

    users_by_email = collections.defaultdict(list)
    for user in core_models.User.objects.filter(email_conditions, is_active=True):
        users_by_email[user.email.lower()].append(user)

    if not users_by_email:
        return []

    user_ids = [user.id for users in users_by_email.values() for user in users]
    roles_by_user_id = collections.defaultdict(list)
    for permission in get_permissions(scope).filter(user_id__in=user_ids):
        roles_by_user_id[permission.user_id].append(permission.role)

    existing_roles = []
    seen = set()
    for item in invitations:
        requested_role = item["role"]
        # Sorted here rather than in the query: ordering the UserRole rows would
        # only settle the order within one account, leaving the order across
        # accounts sharing the address up to the database.
        held_roles = sorted(
            (
                role
                for user in users_by_email.get(item["email"].lower(), [])
                for role in roles_by_user_id.get(user.id, [])
            ),
            key=lambda role: (role.name, role.uuid),
        )
        for role in held_roles:
            # Keyed on the email as written, so a caller matching entries back
            # to its request rows by email still finds a row that differs from
            # another only in case.
            key = (item["email"], requested_role.uuid, role.uuid)
            if key in seen:
                continue
            seen.add(key)
            existing_roles.append(
                {
                    "email": item["email"],
                    "role": requested_role.uuid,
                    "existing_role": role.uuid,
                    "existing_role_name": role.name,
                    "existing_role_description": role.description or role.name,
                    "is_same_role": role.pk == requested_role.pk,
                }
            )

    return existing_roles


def get_users_for_notification_about_request_has_been_submitted(
    permission_request: models.PermissionRequest,
):
    invitation = permission_request.invitation

    # Notify the users who are actually authorized to approve the request. This
    # must mirror can_manage_permission_request: for an auto_create_project
    # invitation approval creates a project and grants a project role within the
    # customer, so the relevant authority is project creation within the customer
    # (typically the customer owners), NOT customer creation. Resolving the
    # permission from the scope type via get_create_permission() would yield
    # CREATE_CUSTOMER_PERMISSION for a customer-scoped invitation, which no owner
    # holds, leaving the recipient list empty.
    if invitation.auto_create_project:
        users = get_users_with_permission(
            invitation.customer, PermissionEnum.CREATE_PROJECT_PERMISSION
        )
    else:
        scope = invitation.scope
        permission = get_create_permission(scope)
        if not permission:
            return core_models.User.objects.none()

        users = get_users_with_permission(scope, permission)
        customer = get_customer(scope)
        if customer != scope:
            users |= get_users_with_permission(customer, permission)

    return users.exclude(email="").exclude(notifications_enabled=False)


def get_staff_users_for_notification():
    return (
        core_models.User.objects.filter(is_staff=True, is_active=True)
        .exclude(email="")
        .exclude(notifications_enabled=False)
    )


def get_customer_notification_emails(customer):
    """Return the customer's contact email plus its configured notification emails."""
    emails = []
    if customer.email:
        emails.append(customer.email)
    emails += parse_email_list(customer.notification_emails)
    return emails


def post_invitation_to_url(url: str, context):
    token_url = settings.WALDUR_CORE["INVITATION_WEBHOOK_TOKEN_URL"]
    client_id = settings.WALDUR_CORE["INVITATION_WEBHOOK_TOKEN_CLIENT_ID"]
    client_secret = settings.WALDUR_CORE["INVITATION_WEBHOOK_TOKEN_SECRET"]

    token_request_headers = {
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    token_params = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }

    # Same per-operation timeout as the service and course account APIs, which
    # follow the same token-then-POST pattern. requests followed redirects on
    # POST and httpx does not by default, hence follow_redirects.
    timeout = settings.WALDUR_CORE["USER_MANAGEMENT_API_TIMEOUT"]

    token_response = httpx.post(
        token_url,
        data=token_params,
        headers=token_request_headers,
        follow_redirects=True,
        timeout=timeout,
    )

    if token_response.status_code != 200:
        raise RuntimeError(
            f"Unable to fetch access token to send invitation, url: {token_url}, code {token_response.status_code}, body: {token_response.text}"
        )

    logger.info("Successfully fetched an access token from %s", token_url)

    access_token = token_response.json()["access_token"]

    invitation: models.Invitation = context["invitation"]
    created_by = invitation.created_by
    invitation_payload = {
        "email": invitation.email,
        "role_name": invitation.role.name,
        "role_description": context["role"],
        "scope_type": context["type"],
        "scope_name": context["name"],
        "scope_uuid": cast("UuidMixin", invitation.scope).uuid.hex,
        "scope_slug": getattr(invitation.scope, "slug", ""),
        "extra_invitation_text": context["extra_invitation_text"],
        "created_by_full_name": created_by.full_name if created_by else "",
        "created_by_username": created_by.username if created_by else "",
        "expires": invitation.get_expiration_time().isoformat(),
        "redirect_scope_url": context["scope_link"],
        "redirect_url": context["link"],
        "invitation_uuid": invitation.uuid.hex,
    }
    invitation_headers = {"Authorization": f"Bearer {access_token}"}
    invitation_response = httpx.post(
        url,
        json=invitation_payload,
        headers=invitation_headers,
        follow_redirects=True,
        timeout=timeout,
    )

    if 200 <= invitation_response.status_code < 300:
        logger.info("Invitation has been successfully sent to %s", url)
    else:
        raise RuntimeError(
            f"Invitation sending has failed: {invitation_response.status_code}, {invitation_response.text}"
        )
