import datetime
import hashlib
import logging
from collections.abc import Callable
from enum import StrEnum
from typing import cast

import httpx
import jwt
import reversion
from django.conf import settings
from django.contrib.auth import SESSION_KEY as AUTH_USER_SESSION_KEY
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Now
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions
from rest_framework.authentication import (
    BaseAuthentication,
    get_authorization_header,
)
from rest_framework.authentication import (
    SessionAuthentication as DRFSessionAuthentication,
)
from rest_framework.authentication import (
    TokenAuthentication as DRFTokenAuthentication,
)
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import AuthenticationFailed

import waldur_core.core.middleware
import waldur_core.logging.middleware
from waldur_core.core import models
from waldur_core.core import utils as core_utils
from waldur_core.core.service_accounts import note_service_account_sign_in
from waldur_core.core.settings_groups import OidcIntrospectionSettings, PatSettings
from waldur_core.core.utils import is_uuid_like
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.passkeys import policy as passkey_policy
from waldur_core.passkeys.models import is_session_verified
from waldur_core.permissions.enums import PermissionEnum

logger = logging.getLogger(__name__)

IMPERSONATED_USER_HEADER = settings.WALDUR_CORE.get(
    "REQUEST_HEADER_IMPERSONATED_USER_UUID"
)
DEFAULT_TOKEN_UPDATE_INTERVAL = datetime.timedelta(seconds=600)


def refresh_token(user: models.User) -> Token:
    """
    Create new token if it does not exist yet or if it has already expired.
    Token is refreshed if it has not expired yet.
    """
    token, created = Token.objects.get_or_create(user=user)

    if user.token_lifetime:
        lifetime = datetime.timedelta(seconds=user.token_lifetime)

        if token.created < timezone.now() - lifetime:
            # Rotate the expired token. Wrap in a savepoint and tolerate a
            # concurrent rotation: another request/Celery task may have already
            # deleted and recreated the token for this user between our read and
            # our write. Since Token.user is unique (OneToOneField), the racing
            # create() would otherwise raise IntegrityError and bubble up as a
            # 500. On collision we roll back the savepoint and reuse the token
            # the winning request created.
            try:
                with transaction.atomic():
                    token.delete()
                    token = Token.objects.create(user=user)
                created = True
            except IntegrityError:
                token = Token.objects.get(user=user)

    if not created:
        # Token is updated for each request therefore it may become bottleneck.
        # To avoid race-conditions if token is updated simultaneously,
        # and to reduce DB load, we use debouncing.
        if user.token_lifetime:
            interval = datetime.timedelta(seconds=user.token_lifetime / 2)
        else:
            interval = DEFAULT_TOKEN_UPDATE_INTERVAL
        if token.created < timezone.now() - interval:
            Token.objects.filter(key=token.key).update(created=Now())
    return token


class AuthenticationMethod(StrEnum):
    TARA = "tara"
    EDUTEAMS = "eduteams"
    KEYCLOAK = "keycloak"
    SAML2 = "saml2"
    LOCAL = "default"
    VALIMO = "valimo"
    PASSKEY = "passkey"


OIDC_AUTHENTICATION_METHODS = (
    AuthenticationMethod.TARA,
    AuthenticationMethod.EDUTEAMS,
    AuthenticationMethod.KEYCLOAK,
)

AUTHENTICATION_METHOD_KEY = "AUTHENTICATION_METHOD"


def set_authentication_method(
    request: HttpRequest, authentication_method: AuthenticationMethod, user
):
    # The session is whatever cookie the browser already sent: the SPA and
    # Django admin share an origin, so it can be another user's live admin
    # session. Writing into it as-is left that user logged in to the admin in
    # a browser someone else had just signed in on, and LogoutView would pick
    # the single-logout URL from a login that was not the one ending. Renew it
    # the way auth.login() does: a different user's session is flushed, and
    # otherwise only the key is cycled so the data survives.
    session_user = request.session.get(AUTH_USER_SESSION_KEY)
    if session_user is not None and session_user != user._meta.pk.value_to_string(user):
        request.session.flush()
    else:
        request.session.cycle_key()
    request.session[AUTHENTICATION_METHOD_KEY] = authentication_method


def get_authentication_method(request: HttpRequest) -> AuthenticationMethod | None:
    return request.session.get(AUTHENTICATION_METHOD_KEY)


def can_access_admin_site(user):
    # Account-level eligibility only. Whether the *session* has satisfied a
    # passkey is a separate question, asked by CustomAdminSite.has_permission,
    # which unlike this function can see the request.
    return user.is_active and (user.is_staff or user.is_support)


class AdminAuthenticationBackend:
    """
    Enables only support and staff to access admin site.
    """

    def authenticate(self, request, username, password):
        """
        Always return ``None`` to prevent authentication within this backend.
        """
        return None

    def has_perm(self, user_obj, perm, obj=None):
        return can_access_admin_site(user_obj)

    def has_module_perms(self, user_obj, app_label):
        return can_access_admin_site(user_obj)


def set_user_context(user: models.User, skip_token_check=False):
    waldur_core.logging.middleware.set_current_user(user)
    waldur_core.core.middleware.set_current_user(user)
    if not skip_token_check and not Token.objects.filter(user=user).exists():
        raise exceptions.PermissionDenied(
            "Unable to impersonate user that does not have an active session."
        )


def parse_token_from_request(request, keyword) -> str | None:
    auth = get_authorization_header(request).split()

    if not auth or auth[0].lower() != keyword:
        return None

    if len(auth) == 1:
        msg = _("Invalid token. No credentials provided.")
        raise exceptions.AuthenticationFailed(msg)
    elif len(auth) > 2:
        msg = _("Invalid token. Token string should not contain spaces.")
        raise exceptions.AuthenticationFailed(msg)

    try:
        token = auth[1].decode()
    except UnicodeError:
        msg = _(
            "Invalid token header. Token string should not contain invalid characters."
        )
        raise exceptions.AuthenticationFailed(msg)

    return token


def reject_impersonation_header(request):
    """Fail a request that asks for impersonation on a path that cannot do it.

    Only ImpersonationAuthentication honours the header. Elsewhere, ignoring it
    would run the request as the caller while the caller believes it runs as
    somebody else. Call it after the credential is validated, so that an
    invalid one keeps its own error.

    403 rather than 401: the credential is valid, and Homeport treats any 401
    as an expired session and signs the user out.
    """
    if request.META.get(IMPERSONATED_USER_HEADER):
        raise exceptions.PermissionDenied(
            _("Impersonation is only supported with the Token authorization scheme.")
        )


class ImpersonationAuthentication(DRFTokenAuthentication):
    """
    Token-based authentication with impersonation.
    """

    def authenticate_credentials(self, key, impersonated_user_uuid=None):
        try:
            token = Token.objects.select_related("user").get(key=key)
        except Token.DoesNotExist:
            raise exceptions.AuthenticationFailed(_("Invalid token."))

        if not token.user.is_active:
            raise exceptions.AuthenticationFailed(_("User inactive or deleted."))

        if token.user.token_lifetime:
            lifetime = datetime.timedelta(seconds=token.user.token_lifetime)

            if token.created < timezone.now() - lifetime:
                raise exceptions.AuthenticationFailed(_("Token has expired."))

        if impersonated_user_uuid and token.user.is_staff:
            # Impersonation hands the caller somebody else's identity, so it is
            # exactly the capability enforcement exists to protect. Checking
            # the session rather than the account matters: a staff member who
            # owns a passkey but signed in with a password alone has not
            # satisfied it.
            if passkey_policy.is_enforced_for(token.user) and not is_session_verified(
                token
            ):
                raise exceptions.AuthenticationFailed(
                    _("Impersonation requires a passkey-verified session.")
                )

            # The manager is declared on User and typed for it.
            impersonated_user = cast(
                models.ImpersonatedUser | None,
                models.ImpersonatedUser.all_objects.filter(
                    uuid=impersonated_user_uuid
                ).first(),
            )

            if impersonated_user:
                set_user_context(impersonated_user)
                impersonated_user.impersonator = token.user
                return impersonated_user, token
            else:
                logger.warning(
                    f"Incorrect impersonated user UUID {impersonated_user_uuid}. User not found"
                )

        set_user_context(token.user)
        refresh_token(token.user)
        return token.user, token

    def authenticate(self, request):
        token = parse_token_from_request(request, b"token")
        if not token:
            return None
        impersonated_user_uuid = request.META.get(IMPERSONATED_USER_HEADER)

        if impersonated_user_uuid:
            if is_uuid_like(impersonated_user_uuid):
                return self.authenticate_credentials(
                    token, impersonated_user_uuid=impersonated_user_uuid
                )
            else:
                logger.warning(
                    f"Impersonated user UUID {impersonated_user_uuid} is not correct."
                )

        return self.authenticate_credentials(token)


class SessionAuthentication(DRFSessionAuthentication):
    # Note: the previous override silently skipped CSRF for cookie-session
    # auth, which made every state-changing API endpoint vulnerable to
    # cross-site requests from any logged-in browser. The Waldur SPA does
    # not use cookie auth (it sends Authorization: Token/Bearer), so DRF's
    # default CSRF enforcement here does not affect normal frontend usage.

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None:
            reject_impersonation_header(request)
            user, _ = result
            refresh_token(user)  # Ensure token exists before setting context
            set_user_context(user)
        return result


class PATAuthentication(BaseAuthentication):
    """Authenticate requests using Personal Access Tokens.

    Accepts ``Authorization: Bearer w_...`` headers.  Only tokens
    with the ``w_`` prefix are handled; others fall through to the
    next authentication backend (e.g. OIDC).
    """

    def authenticate(self, request):
        raw_token = parse_token_from_request(request, b"bearer")
        if not raw_token:
            return None

        # Only handle tokens with the w_ prefix
        if not raw_token.startswith(models.PAT_PREFIX):
            return None

        # The address the trusted proxies report, from the same resolver
        # AccessSubnet, marketplace filters and the audit trail use.
        result = authenticate_personal_access_token(
            raw_token,
            core_utils.get_ip_address(request),
            authorize=lambda pat, client_ip: reject_impersonation_header(request),
        )
        user, pat = result
        # A token without the staff or support scope acts as the user without
        # that role, for reads as well as writes: the request's user reads
        # is_staff / is_support as the token allows (#987).
        scopes = set(pat.scopes or ())
        staff_scope = PermissionEnum.STAFF_ACCESS.value in scopes
        user = models.TokenScopedUser.narrow(
            user,
            staff_scope=staff_scope,
            support_scope=staff_scope or PermissionEnum.SUPPORT_ACCESS.value in scopes,
        )
        set_user_context(user, skip_token_check=True)
        return (user, pat)

    # Human-readable reason for each known-token rejection audited by
    # _emit_authentication_rejected. The key is also stored verbatim in the
    # event context as `reason`, so the frontend renders without re-deriving it.
    _REJECTION_PHRASES = {
        "revoked": "the token has been revoked",
        "user_inactive": "the owner account is inactive",
        # The only refusal can_use_personal_access_tokens leaves: PAT_ENABLED
        # is off and the owner lacks the flag. Older events carry
        # "permission_revoked" for the same check; the frontend still labels it.
        "pats_disabled": (
            "personal access tokens are turned off and the owner is not allowed them"
        ),
        "mcp_entity_bound": "the MCP server does not accept entity-bound tokens",
        "mcp_staff_access_missing": (
            "the MCP server requires STAFF.ACCESS on a staff account's token"
        ),
        "mcp_support_access_missing": (
            "the MCP server requires SUPPORT.ACCESS on a support account's token"
        ),
    }

    @staticmethod
    def _consume_event_budget(pat, bucket: str) -> bool:
        """Per-token hourly ceiling on audit side effects. True while under it.

        The per-(token, IP) debounces elsewhere in this class bound repeats
        from one address but not the number of addresses — an IPv6 /64 supplies
        effectively unlimited ones. Without a ceiling, one valid token is
        enough to grow the event table, the feed and the notification queue
        without bound.

        Buckets are counted independently so a rejection flood cannot starve
        the owner's genuine new-IP audit trail, or the reverse.
        """
        key = f"pat_event_budget:{bucket}:{pat.pk}"
        cache.add(key, 0, timeout=3600)
        try:
            used = cache.incr(key)
        except ValueError:
            # The key expired between add and incr — start a fresh window.
            cache.set(key, 1, timeout=3600)
            used = 1

        ceiling = PatSettings.load().max_audit_events_per_hour
        if used == ceiling + 1:
            # Log exactly once per window: a silent cap reads as "nothing
            # happened" when the truth is "we stopped recording".
            logger.warning(
                "Personal access token %s hit the hourly audit ceiling of %s "
                "events in bucket %s; further events and usage writes are "
                "suppressed for the rest of the window.",
                pat.uuid.hex,
                ceiling,
                bucket,
            )
        return used <= ceiling

    @staticmethod
    def _emit_pat_rejection(
        pat, event_type, message, source_ip, cache_key, extra_context=None
    ):
        # Debounce the audit event only — never the denial itself, which is
        # raised by the caller on every single request. Otherwise a stolen
        # token hammered from off-network turns each rejection into two hook
        # queries plus Event/Feed inserts and a notification task, letting an
        # attacker grow the event table and flood the owner's inbox at will.
        # Keyed per source IP as well as per token so that a denial from a
        # genuinely new address still produces a record instead of being
        # swallowed by an earlier attacker's suppression key.
        #
        # cache.add is an atomic set-if-absent: it returns False when the key
        # already holds a value, so two concurrent rejections collapse to one
        # audit event. A plain get-then-set would let both requests observe an
        # empty key and each emit. 10 min debounce.
        if not cache.add(cache_key, True, timeout=600):
            return

        # Ceiling checked after the debounce so repeats from one address do not
        # burn budget that a genuinely new address should get.
        if not PATAuthentication._consume_event_budget(pat, "reject"):
            return

        # pat.name is user-controlled and emit() runs .format() over the
        # template, so it is passed as a context value rather than inlined —
        # a name containing braces would otherwise raise and turn this 401
        # into a 500, telling the caller the token is real.
        context = {
            "affected_user": pat.user,
            "pat_uuid": pat.uuid.hex,
            "pat_name": pat.name,
            "source_ip": source_ip or "",
        }
        if extra_context:
            context.update(extra_context)
        event_logger.emit(
            message,
            event_type=event_type,
            event_context=context,
            scopes=[pat.user],
        )

    @staticmethod
    def _emit_access_denied(pat, source_ip):
        PATAuthentication._emit_pat_rejection(
            pat,
            EventType.PAT_ACCESS_DENIED_FROM_IP,
            "Personal access token {pat_name} for user "
            "{affected_user_username} was rejected: source address "
            f"{event_logger.literal(source_ip or 'unknown')} is outside the "
            "token network ACL.",
            source_ip,
            f"pat_acl_denied:{pat.pk}:{source_ip or 'unknown'}",
        )

    @staticmethod
    def _emit_authentication_rejected(pat, reason, source_ip):
        phrase = PATAuthentication._REJECTION_PHRASES[reason]
        PATAuthentication._emit_pat_rejection(
            pat,
            EventType.PAT_AUTHENTICATION_REJECTED,
            "Personal access token {pat_name} for user "
            "{affected_user_username} was rejected from "
            f"{event_logger.literal(source_ip or 'unknown')}: "
            f"{event_logger.literal(phrase)}.",
            source_ip,
            f"pat_auth_rejected:{pat.pk}:{reason}:{source_ip or 'unknown'}",
            extra_context={"reason": reason},
        )

    @staticmethod
    def _update_usage(pat, client_ip):
        # The new-IP check sits outside the pat_usage debounce below: it is a
        # cheap in-memory comparison, and gating it on a token-wide key would
        # hide exactly the replay-from-elsewhere case it exists to catch.
        ip_changed = bool(
            pat.last_used_ip and client_ip and pat.last_used_ip != client_ip
        )

        # One budget unit per source-address change, spent whether or not the
        # change produces an event. It gates the write-through as well as the
        # emit: both are attacker-triggerable by rotating addresses, and
        # bounding only the emit would still leave one UPDATE per request.
        within_budget = ip_changed and PATAuthentication._consume_event_budget(
            pat, "churn"
        )

        if within_budget:
            # Debounce the audit event per (token, IP) so an alternating pair of
            # addresses lands one event each, not one per request. Keyed per IP
            # so suppression never extends forward to an address not yet seen.
            #
            # cache.add is an atomic set-if-absent returning True only for the
            # request that actually created the key, so concurrent first-uses
            # from the same new address emit exactly one event instead of
            # racing between get and set. 10 min debounce.
            emit_key = f"pat_new_ip:{pat.pk}:{client_ip}"
            if cache.add(emit_key, True, timeout=600):
                # pat.name is user-controlled and emit() runs .format() over the
                # template, so it is passed as a context value rather than
                # inlined — a name containing braces would otherwise raise and
                # turn the owner's first use from a new address into a 500.
                event_logger.emit(
                    "Personal access token {pat_name} for user "
                    "{affected_user_username} used from new IP "
                    f"{event_logger.literal(client_ip)} "
                    f"(previous: {event_logger.literal(pat.last_used_ip)}).",
                    event_type=EventType.PAT_USED_FROM_NEW_IP,
                    event_context={
                        "affected_user": pat.user,
                        "pat_uuid": pat.uuid.hex,
                        "pat_name": pat.name,
                        "source_ip": client_ip or "",
                    },
                    scopes=[pat.user],
                )

        cache_key = f"pat_usage:{pat.pk}"
        # A budgeted IP change writes through the debounce: leaving
        # last_used_ip stale would make the `previous:` field of the next event
        # report the address from two hops back. Over budget the write-through
        # stops and the plain per-token debounce takes over — that is what
        # bounds the UPDATE rate under address churn.
        if cache.get(cache_key) and not within_budget:
            return

        models.PersonalAccessToken.objects.filter(pk=pat.pk).update(
            last_used_at=timezone.now(),
            last_used_ip=client_ip,
            use_count=F("use_count") + 1,
        )
        cache.set(cache_key, True, timeout=600)  # 10 min debounce


def authenticate_personal_access_token(
    raw_token: str,
    client_ip: str | None,
    authorize: Callable[[models.PersonalAccessToken, str | None], None] | None = None,
) -> tuple[models.User, models.PersonalAccessToken]:
    """Validate a raw ``w_...`` token presented from ``client_ip``.

    Returns ``(user, pat)``. Raises AuthenticationFailed for every rejection
    of the token itself, including an owner who may not use tokens (neither
    PAT_ENABLED nor their own flag). Needs no request, so the MCP server
    shares the exact checks, audit events and usage tracking of REST.

    ``authorize(pat, client_ip)`` adds caller-specific checks. It runs before
    usage is recorded and rejects by raising an APIException, which propagates
    unchanged. The MCP verifier catches only AuthenticationFailed, so its hook
    must raise that.
    """
    # Quick expiry pre-check from embedded timestamp (w_<ts>_<random>)
    parts = raw_token.split("_", 2)
    if len(parts) == 3:
        try:
            if int(parts[1]) < int(timezone.now().timestamp()):
                raise AuthenticationFailed("Invalid token.")
        except (ValueError, OverflowError):
            pass

    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    try:
        pat = models.PersonalAccessToken.objects.select_related("user").get(
            token_hash=token_hash
        )
    except models.PersonalAccessToken.DoesNotExist:
        raise AuthenticationFailed("Invalid token.")

    # Callers pass the resolved address; normalised again because it flows on
    # into event-message .format() templates, cache keys and last_used_ip (an
    # inet column). Anything unparseable becomes None and fails closed.
    client_ip = core_utils.normalize_ip_address(client_ip)

    # A known token presented after it should no longer work is a credential
    # replay signal, so each rejection is audited (debounced per token,
    # reason and IP). The token-not-found branch above is deliberately not
    # audited: with no token record there is nothing to debounce on, so it
    # would be an unbounded log-flood vector.
    if not pat.is_active:
        PATAuthentication._emit_authentication_rejected(pat, "revoked", client_ip)
        raise AuthenticationFailed("Invalid token.")

    if not pat.user.is_active:
        PATAuthentication._emit_authentication_rejected(pat, "user_inactive", client_ip)
        raise AuthenticationFailed("Invalid token.")

    # PAT_ENABLED or the owner's own flag. Checked after the lookup:
    # with PAT_ENABLED off, flagged users still authenticate.
    if not core_utils.can_use_personal_access_tokens(pat.user):
        PATAuthentication._emit_authentication_rejected(pat, "pats_disabled", client_ip)
        raise AuthenticationFailed("Invalid token.")

    if pat.is_expired:
        raise AuthenticationFailed("Invalid token.")

    # This block must stay above _update_usage: a denied request must not
    # record attacker-controlled state (use_count, last_used_ip), and must
    # not be able to burn the pat_usage debounce key that suppresses the
    # owner's genuine PAT_USED_FROM_NEW_IP alert.
    if pat.allowed_networks:
        if not core_utils.ip_in_networks(client_ip, pat.allowed_networks):
            PATAuthentication._emit_access_denied(pat, client_ip)
            # Deliberately the same generic message as every other failure
            # branch — the response must not confirm the token is valid.
            raise AuthenticationFailed("Invalid token.")

    if authorize:
        authorize(pat, client_ip)

    # Update usage stats with batched writes (debounce via cache)
    PATAuthentication._update_usage(pat, client_ip)

    return (pat.user, pat)


class OIDCAuthentication(BaseAuthentication):
    # Accounts governed by this backend store User.registration_method from the
    # OIDC_REGISTRATION_METHOD Constance setting. A username collision with an
    # account carrying a different marker triggers an audited adoption (see
    # `_adopt_local_account`) rather than a silent takeover.
    def _registration_method(self) -> str:
        return OidcIntrospectionSettings.load().registration_method

    def authenticate(self, request):
        raw_token = parse_token_from_request(request, b"bearer")
        if not raw_token:
            return None

        try:
            # We skip signature verification, since we're just reading the payload
            parsed_token = jwt.decode(
                raw_token, options={"verify_signature": False, "verify_exp": True}
            )
        except jwt.ExpiredSignatureError:
            raise AuthenticationFailed("Token has expired.")
        except jwt.DecodeError:
            raise AuthenticationFailed("Invalid JWT token.")

        oidc_introspection_settings = OidcIntrospectionSettings.load()
        introspection_url = oidc_introspection_settings.introspection_url
        client_id = oidc_introspection_settings.client_id
        client_secret = oidc_introspection_settings.client_secret
        user_field = oidc_introspection_settings.user_field
        cache_timeout = oidc_introspection_settings.cache_timeout

        if not (introspection_url and client_id and client_secret):
            raise AuthenticationFailed("Introspection configuration is incomplete.")

        # Use SHA-256 to hash token to avoid very long keys
        cache_key = f"oidc_token:{hashlib.sha256(raw_token.encode()).hexdigest()}"

        data = cache.get(cache_key)
        if not data:
            try:
                response = httpx.post(
                    introspection_url,
                    data={"token": raw_token},
                    auth=(client_id, client_secret),
                    timeout=5.0,
                )

            except httpx.RequestError as e:
                raise AuthenticationFailed(
                    f"Connection to introspection endpoint failed: {str(e)}"
                )
            except Exception as e:
                raise AuthenticationFailed(f"Authentication failed: {str(e)}")

            if response.status_code != 200:
                raise AuthenticationFailed("Introspection endpoint error.")

            data = response.json()
            if not data.get("active"):
                raise AuthenticationFailed("Token is inactive or invalid.")

            # Only cache active tokens
            cache.set(cache_key, data, timeout=cache_timeout)

        user_identifier = data.get(user_field)
        if not user_identifier:
            raise AuthenticationFailed(
                f"Token does not contain required user identifier field: '{user_field}'"
            )

        # Before provisioning, so that a rejected request creates or adopts no
        # account.
        reject_impersonation_header(request)
        user = self._get_or_provision_user(user_identifier, parsed_token)
        # LogoutView deletes the DRF authtoken; requiring it here rejected every still-valid
        # access token until the user signed in again.
        set_user_context(user, skip_token_check=True)

        return (user, parsed_token)

    def _get_or_provision_user(
        self, user_identifier: str, parsed_token: dict
    ) -> models.User:
        """
        Look up or create the local user for an OIDC token.

        An OIDC token whose `username` claim matches a pre-existing local
        account (e.g. a `default`/SAML/social user, or an OIDC user created
        before we started tagging them) is allowed to *adopt* that account:
        the account is re-tagged with the configured OIDC_REGISTRATION_METHOD so
        future logins bind cleanly. This is a deliberate design choice — it keeps
        existing users working across the OIDC rollout rather than locking
        them out.

        Because adoption of a non-OIDC account is also the shape of a
        username-takeover attempt (a trusted IdP asserting the username of a
        local staff account), every adoption is loud: it emits a WARNING log
        and records a django-reversion snapshot of the pre-adoption state, so
        operators can audit — and, if it was illegitimate, revert — the change.

        Uses `User.all_objects.get_or_create` so that (a) a disabled account is
        discovered — and rejected — rather than being hidden by the active-only
        default manager and then re-created into a unique-username collision,
        and (b) two concurrent first-time logins for the same new username race
        safely: `get_or_create` retries the lookup on `IntegrityError` instead
        of surfacing a 500.
        """
        registration_method = self._registration_method()
        existing, created = models.User.all_objects.get_or_create(
            username=user_identifier,
            defaults={"registration_method": registration_method},
        )
        if created:
            return existing

        if not existing.is_active:
            raise AuthenticationFailed("User inactive or deleted.")

        if existing.registration_method != registration_method:
            self._adopt_local_account(existing, parsed_token, registration_method)
        note_service_account_sign_in(
            existing,
            via=f"OIDC token ({registration_method})",
            identity=f"sub={parsed_token.get('sub')!r} iss={parsed_token.get('iss')!r}",
        )

        return existing

    def _adopt_local_account(
        self,
        user: models.User,
        parsed_token: dict,
        registration_method: str,
    ) -> None:
        """
        Re-tag a pre-existing non-OIDC account as OIDC-governed, leaving a
        durable audit trail (WARNING log + reversion snapshot of the pre-change
        state). Called only on a username collision; see
        `_get_or_provision_user` for the rationale.
        """
        previous_method = user.registration_method
        token_sub = parsed_token.get("sub")
        token_iss = parsed_token.get("iss")

        logger.warning(
            "OIDC is adopting pre-existing local account %r "
            "(previous registration_method=%r, is_staff=%s, is_superuser=%s) "
            "for token sub=%r iss=%r. Re-tagging as %r and recording a "
            "reversion snapshot of the pre-adoption state. If this account was "
            "not meant to be governed by OIDC, treat it as a takeover attempt "
            "and revert via the recorded revision.",
            user.username,
            previous_method,
            user.is_staff,
            user.is_superuser,
            token_sub,
            token_iss,
            registration_method,
        )

        # Snapshot the pre-adoption state first so an operator can revert the
        # account (e.g. after a suspected takeover) to its original
        # registration_method.
        with reversion.create_revision():
            reversion.add_to_revision(user)
            reversion.set_comment(
                f"Pre-OIDC-adoption snapshot: account was registered via "
                f"'{previous_method}' before an OIDC token (sub={token_sub!r}, "
                f"iss={token_iss!r}) adopted it."
            )

        user.registration_method = registration_method
        with reversion.create_revision():
            user.save(update_fields=["registration_method"])
            reversion.set_comment(
                f"OIDC adopted account previously registered via "
                f"'{previous_method}' (token sub={token_sub!r})."
            )
