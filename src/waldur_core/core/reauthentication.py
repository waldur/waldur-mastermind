"""Step-up re-authentication before sensitive account changes.

Every user has one API token, and every sign-in returns the same key. So
nothing attached to the user or to the token -- ``last_login``, the token's
age -- tells the person who has just signed in from somebody holding a copy
of the token. The proof is instead a new secret, a grant, returned only to
whoever has just proved again that they can sign in. A guarded action needs
one, sent in the ``X-Reauthentication-Grant`` header; without it the request
gets a 401 challenge, modelled on RFC 9470, naming the methods the user can
re-authenticate with.

A grant is bound to the user who obtained it and to one action, is
single-use, and expires after ``REAUTHENTICATION_GRANT_LIFETIME_SECONDS``.
A grant for one of ``REUSABLE_ACTIONS`` (the reveals) is the exception: once
used, it keeps working for the same action until
``REAUTHENTICATION_REVEAL_REUSE_SECONDS`` after that first use.
Staff acting on another user's account re-authenticate as themselves: the
grant always belongs to the user making the request.

Methods live with the sign-in they repeat: the password endpoint next to the
password login, the passkey ones next to the passkey ceremonies. A new method
adds a ``ReauthenticationMethod``, an endpoint that calls ``issue_grant``, and
an entry in ``METHODS`` saying which users can use it.
"""

from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, cast

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiParameter
from rest_framework import exceptions, status
from rest_framework.throttling import ScopedRateThrottle

from waldur_core.core.auth_utils import (
    AUTH_METHOD_OIDC,
    AUTH_METHOD_PAT,
    get_auth_method,
    is_delegated,
)
from waldur_core.core.enums import ReauthenticationAction, ReauthenticationMethod
from waldur_core.core.exceptions import ThrottledWithRetryAfter
from waldur_core.core.models import ReauthenticationGrant, User
from waldur_core.core.serializers import (
    ReauthenticationChallengeSerializer,
    ReauthenticationThrottledSerializer,
)
from waldur_core.core.settings_groups import SessionSettings
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.passkeys import policy as passkey_policy
from waldur_core.passkeys import services as passkey_services
from waldur_core.passkeys.models import PasskeyCredential
from waldur_core.permissions.enums import PermissionEnum

GRANT_HEADER = "X-Reauthentication-Grant"
GRANT_META_KEY = "HTTP_X_REAUTHENTICATION_GRANT"
CHALLENGE_CODE = "reauthentication_required"
# RFC 9470 names the error; the scheme is the one the API token uses.
CHALLENGE_AUTH_HEADER = 'Token error="insufficient_user_authentication"'


# For the schema of a guarded endpoint: the header it takes, and its 401.
GRANT_PARAMETER = OpenApiParameter(
    GRANT_HEADER,
    type=str,
    location=OpenApiParameter.HEADER,
    required=False,
    description=(
        "A re-authentication grant for this change, from "
        "/api/reauthentication/password/ or /api/reauthentication/passkey/. "
        "Without a valid one, a change that needs it is refused with a 401 "
        "challenge."
    ),
)
CHALLENGE_RESPONSES = {401: ReauthenticationChallengeSerializer}
# For the schema of a grant endpoint.
THROTTLED_RESPONSES = {429: ReauthenticationThrottledSerializer}

THROTTLE_SCOPE = "reauthentication"


# Scopes that reach everything. A token carrying one is not minted or renewed
# under a waiver, except by staff while REAUTHENTICATION_ENFORCED_FOR_IDP_STAFF
# is off: with no re-authentication, a stolen session would turn into a
# long-lived global credential.
GLOBAL_TOKEN_SCOPES = frozenset(
    {PermissionEnum.STAFF_ACCESS.value, PermissionEnum.SUPPORT_ACCESS.value}
)


def may_waive_token(scopes) -> bool:
    """Whether a token with these scopes may be created or rotated without a
    grant by a user who has no method to re-authenticate with."""
    return not GLOBAL_TOKEN_SCOPES.intersection(scopes or ())


def _local_sign_in_enabled() -> bool:
    methods = settings.WALDUR_CORE.get("AUTHENTICATION_METHODS") or []
    return "LOCAL_SIGNIN" in methods


def _password_sign_in_needs_a_passkey(user: User) -> bool:
    # The second factor the password login asks for, and the passkey a staff
    # member under enforcement has but has not used. Re-authenticating with the
    # password alone would be less than such a user's sign-in; a grant to
    # register a passkey would then remove the second factor for good.
    if passkey_services.user_requires_mfa(user):
        return True
    # Only a passkey that can be asserted here counts, as for the passkey
    # method: one registered under another RP ID leaves the password as all
    # this user can sign in with.
    return (
        passkey_policy.is_enforced_for(user)
        and PasskeyCredential.objects.filter(
            user_id=user.pk, is_active=True, rp_id=passkey_policy.get_rp_id()
        ).exists()
    )


def _can_use_password(user: User) -> bool:
    # The same conditions the password login checks: local sign-in is
    # enabled, the account has a password it could sign in with, and the
    # password alone completes that sign-in.
    return (
        _local_sign_in_enabled()
        and user.has_usable_password()
        and not _password_sign_in_needs_a_passkey(user)
    )


def _can_use_passkey(user: User) -> bool:
    # A credential registered under another RP ID cannot be asserted here.
    return (
        passkey_policy.is_enabled()
        and PasskeyCredential.objects.filter(
            user_id=user.pk, is_active=True, rp_id=passkey_policy.get_rp_id()
        ).exists()
    )


# Each method, with whether a user can re-authenticate with it.
METHODS: dict[str, Callable[[User], bool]] = {
    ReauthenticationMethod.PASSWORD: _can_use_password,
    ReauthenticationMethod.PASSKEY: _can_use_passkey,
}


def available_methods(user: User) -> list[str]:
    return [str(method) for method, usable in METHODS.items() if usable(user)]


def is_method_available(user: User, method: str) -> bool:
    return METHODS[method](user)


def grant_lifetime() -> timedelta:
    return timedelta(
        seconds=SessionSettings.load().reauthentication_grant_lifetime_seconds
    )


# The actions whose grant is not used up by its first use. Each hands the user
# a copy of one of their own secrets, so a second reveal soon after the first
# exposes nothing the first did not, while asking again on every reload of the
# inference playground, or for each of a user's keys, would teach people to
# confirm without reading. Changes to the account stay single-use.
REUSABLE_ACTIONS = (
    ReauthenticationAction.REVEAL_API_KEY,
    ReauthenticationAction.REVEAL_INITIAL_PASSWORD,
)


def reuse_window() -> timedelta:
    # A negative setting means no reuse, not a window that ended in the past.
    return timedelta(
        seconds=max(0, SessionSettings.load().reauthentication_reveal_reuse_seconds)
    )


def reuse_seconds(action) -> int:
    """How long a grant for ``action`` keeps working after its first use; 0
    when its first use uses it up. The challenge tells the client, so that it
    keeps a grant only while the server would still take it."""
    if action not in REUSABLE_ACTIONS:
        return 0
    return int(reuse_window().total_seconds())


def is_impersonated(user) -> bool:
    # ImpersonationAuthentication sets the impersonator on the user it returns.
    return getattr(user, "impersonator", None) is not None


class ReauthenticationRequired(exceptions.APIException):
    """The step-up challenge.

    Not ``NotAuthenticated``: DRF turns that into a 403 for views whose
    authenticator has no header of its own, and this one has its own header.
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    default_code = CHALLENGE_CODE
    auth_header = CHALLENGE_AUTH_HEADER

    def __init__(self, action, methods):
        if methods:
            detail = _("Confirm your identity to make this change.")
        else:
            detail = _(
                "This change requires you to confirm your identity, which "
                "your account cannot do. Please contact support."
            )
        super().__init__(
            {
                "detail": detail,
                "code": CHALLENGE_CODE,
                "action": str(action),
                "methods": list(methods),
            }
        )
        # Set after APIException has turned every value into an error string:
        # a client reads it as the number it is.
        cast(dict[str, Any], self.detail)["reuse_seconds"] = reuse_seconds(action)


class ReauthenticationThrottled(ThrottledWithRetryAfter):
    """A 429 from an endpoint that issues grants."""


class ThrottledGrantEndpointMixin:
    """The per-user rate limit of the endpoints that issue grants."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = THROTTLE_SCOPE

    def throttled(self, request, wait):
        if wait is None:
            # DRF cannot always tell how long is left; the whole period is the
            # most it can be.
            _requests, wait = ScopedRateThrottle().parse_rate(
                ScopedRateThrottle.THROTTLE_RATES[THROTTLE_SCOPE]
            )
        raise ReauthenticationThrottled(wait)


def _event_context(user, action, **extra):
    return {"affected_user": user, "reauthentication_action": str(action), **extra}


def emit_granted(user, action, method):
    event_logger.emit(
        "User {affected_user_username} confirmed their identity with "
        "{reauthentication_method} for {reauthentication_action}.",
        event_type=EventType.REAUTHENTICATION_GRANTED,
        event_context=_event_context(user, action, reauthentication_method=str(method)),
        scopes=[user],
    )


def emit_failed(user, action, method):
    event_logger.emit(
        "User {affected_user_username} failed to confirm their identity with "
        "{reauthentication_method} for {reauthentication_action}.",
        event_type=EventType.REAUTHENTICATION_FAILED,
        event_context=_event_context(user, action, reauthentication_method=str(method)),
        scopes=[user],
    )


def emit_refused(user, action, reason):
    event_logger.emit(
        "Action {reauthentication_action} was refused for user "
        "{affected_user_username}: "
        "{reauthentication_refusal}.",
        event_type=EventType.REAUTHENTICATION_REFUSED,
        event_context=_event_context(user, action, reauthentication_refusal=reason),
        scopes=[user],
    )


def emit_used(user, action, method):
    event_logger.emit(
        "User {affected_user_username} used a re-authentication grant for "
        "{reauthentication_action}.",
        event_type=EventType.REAUTHENTICATION_GRANT_USED,
        event_context=_event_context(user, action, reauthentication_method=str(method)),
        scopes=[user],
    )


def emit_waived(user, action):
    event_logger.emit(
        "User {affected_user_username} made {reauthentication_action} without "
        "re-authentication: they have no method to confirm their identity with.",
        event_type=EventType.REAUTHENTICATION_WAIVED,
        event_context=_event_context(user, action),
        scopes=[user],
    )


def refuse_delegated(request, action):
    """Refuse a guarded action, or a grant, to a request that does not come
    from the user's own sign-in.

    A staff member impersonating the user would prove who they are, not the
    user, so there is nothing they could do to pass. A personal access token
    or an OIDC access token acts for the user in a script or for another
    application, and must not reach these settings at all. 403 rather than
    the challenge.
    """
    if is_impersonated(request.user):
        emit_refused(request.user, action, "the request impersonates the user")
        raise exceptions.PermissionDenied(
            _("This change cannot be made while impersonating a user.")
        )
    if is_delegated(request):
        emit_refused(request.user, action, "the request uses a delegated credential")
        raise exceptions.PermissionDenied(
            _(
                "This change cannot be made with a personal access token or "
                "another application's token. Sign in to make it."
            )
        )


def issue_grant(user, action, method):
    """Record a re-authentication and return the grant and its secret."""
    grant, secret = ReauthenticationGrant.issue(user, action, method, grant_lifetime())
    emit_granted(user, action, method)
    return grant, secret


def _take_grant(user, action, secret):
    if not secret:
        return None
    now = timezone.now()
    reusable = action in REUSABLE_ACTIONS
    # The conditions are part of the locking query, so of two requests with
    # the same single-use grant the second one, once the first commits, finds
    # no row.
    grants = ReauthenticationGrant.objects.select_for_update().filter(
        user_id=user.pk,
        action=action,
        secret_hash=ReauthenticationGrant.hash_secret(secret),
        expires_at__gt=now,
    )
    if not reusable:
        grants = grants.filter(used_at__isnull=True)
    grant = grants.first()
    if grant is None or grant.used_at is not None:
        # A reused grant keeps the window its first use set: reusing it does
        # not extend it.
        return grant
    grant.used_at = now
    update_fields = ["used_at"]
    if reusable:
        # From its first use, a reusable grant works until the window ends,
        # whatever was left of its lifetime. A window of 0 ends it now.
        grant.expires_at = now + reuse_window()
        update_fields.append("expires_at")
    grant.save(update_fields=update_fields)
    return grant


# The actions a user with no method to re-authenticate with may still make, on
# their own account and from their own sign-in, until sign-in through an
# identity provider can re-authenticate. Changing the email still needs the
# code sent to the new address. Without the token action, a deployment where
# everyone signs in through an identity provider could not create or rotate a
# personal access token at all; each one is recorded as waived. The reveals
# hand the user their own secrets: refusing them would leave every user of such
# a deployment without them.
WAIVABLE_ACTIONS = (
    ReauthenticationAction.CHANGE_EMAIL,
    ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN,
    ReauthenticationAction.REVEAL_API_KEY,
    ReauthenticationAction.REVEAL_INITIAL_PASSWORD,
)


def _signs_in_only_through_an_identity_provider(user: User) -> bool:
    """Whether the account never had a local credential to re-authenticate with.

    The waiver is for such accounts only. One that has no method because its
    password was removed, or because its passkeys cannot be asserted here, is
    not waived: a token holder could otherwise take a method away and then
    pass without one.

    A password counts as absent while local sign-in is disabled: nobody can
    sign in or re-authenticate with it then, and switching local sign-in off
    is a deployment setting, not something a token holder can do.

    A service account is never waived. It has no password or passkey either,
    but single sign-on may still sign someone in to it by username (see
    service_accounts), and a waiver would let that session mint and rotate the
    account's long-lived tokens.
    """
    return (
        not user.is_service_account
        and user.registration_method not in ("", "default")
        and (not user.has_usable_password() or not _local_sign_in_enabled())
        and not PasskeyCredential.objects.filter(user_id=user.pk).exists()
    )


def _is_waived(user: User, action, waive_without_methods: bool) -> bool:
    """Whether a user with no method to re-authenticate with goes through
    without a grant."""
    if not _signs_in_only_through_an_identity_provider(user):
        return False
    # Temporary, until sign-in through an identity provider can
    # re-authenticate: such staff could otherwise not make these changes, nor
    # register a passkey or set themselves a password to confirm with. A
    # deployment setting, as staff can change the ones in the database. Not
    # under passkey enforcement: a session no passkey has verified could
    # register one of its own and sign in as verified.
    if (
        user.is_staff
        and not settings.WALDUR_CORE.get("REAUTHENTICATION_ENFORCED_FOR_IDP_STAFF")
        and not passkey_policy.is_enforced_for(user)
    ):
        return True
    return waive_without_methods and action in WAIVABLE_ACTIONS


@contextmanager
def guarded(
    request, action: ReauthenticationAction, waive_without_methods: bool = False
):
    """Run the body of a guarded action, using up the grant the request carries.

    The grant is locked and marked used in the transaction the body runs in,
    so an action that fails leaves it unused. Without a valid grant the body
    does not run: the request gets the challenge, and the refusal is recorded
    outside that transaction so that it stays recorded. A reveal sent without
    any grant gets the challenge unrecorded (see ``REUSABLE_ACTIONS``).

    ``waive_without_methods``: a caller who has no method at all, making one
    of ``WAIVABLE_ACTIONS``, goes through without a grant, and that is
    recorded. The waiver depends only on the caller's own account; for token
    actions that includes staff acting on a service account's tokens.
    Unless ``REAUTHENTICATION_ENFORCED_FOR_IDP_STAFF`` is on or passkeys are
    enforced for them, staff who sign in only through an identity provider go
    through for every action, whatever this says. Delegated and impersonated requests are refused before either
    applies.
    """
    user = request.user
    refuse_delegated(request, action)
    secret = request.META.get(GRANT_META_KEY, "")
    with transaction.atomic():
        grant = _take_grant(user, action, secret)
        if grant is not None:
            yield grant
            emit_used(user, action, grant.method)
            return
    methods = available_methods(user)
    if not methods and _is_waived(user, action, waive_without_methods):
        with transaction.atomic():
            yield None
            emit_waived(user, action)
        return
    if not methods:
        emit_refused(
            user, action, "the user has no method to confirm their identity with"
        )
    elif secret:
        emit_refused(user, action, "the re-authentication grant is not valid for it")
    elif action not in REUSABLE_ACTIONS:
        emit_refused(user, action, "no re-authentication grant was given")
    # A reveal sent without a grant is only asking for the challenge: a client
    # keeping a reusable grant sends it after the first request is challenged,
    # so recording each of those would fill the user's log with refusals that
    # were never real. The grant it then sends is recorded as used, or refused.
    raise ReauthenticationRequired(action, methods)


# The credentials each reveal admits without a grant. An OIDC access token is
# what HomePort signs in with under OIDC_ACCESS_TOKEN_ENABLED, and cannot
# obtain a grant until sign-in through an identity provider can
# re-authenticate. A personal access token reveals an API key when the view
# finds it carries the reveal scope, which a CI/CD pipeline relies on;
# creating it needed a grant already. It never reveals an initial password,
# and is not let past the grant for one even if the view's check changes.
REVEAL_CREDENTIALS_WITHOUT_GRANT = {
    ReauthenticationAction.REVEAL_API_KEY: (AUTH_METHOD_PAT, AUTH_METHOD_OIDC),
    ReauthenticationAction.REVEAL_INITIAL_PASSWORD: (AUTH_METHOD_OIDC,),
}


@contextmanager
def guarded_reveal(request, action: ReauthenticationAction):
    """Run the body of a reveal of a secret that works outside Waldur.

    On the user's own sign-in -- the API token every sign-in returns, or a
    session -- the reveal is guarded as an account change is, and waived for a
    user who signs in only through an identity provider. A credential that
    ``REVEAL_CREDENTIALS_WITHOUT_GRANT`` lists for the action goes through
    without a grant; any other is held to ``guarded``, which refuses a
    delegated one. Staff impersonating the user are refused, whatever their
    credential.
    """
    if not is_impersonated(request.user) and (
        get_auth_method(getattr(request, "auth", None))
        in REVEAL_CREDENTIALS_WITHOUT_GRANT[action]
    ):
        yield None
        return
    with guarded(request, action, waive_without_methods=True) as grant:
        yield grant
