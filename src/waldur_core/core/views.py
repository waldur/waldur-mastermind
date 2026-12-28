import functools
import hashlib
import logging
import mimetypes
from collections import defaultdict
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode
from uuid import UUID

import requests
import reversion
from axes.handlers.proxy import AxesProxyHandler
from celery import current_app
from dateutil.parser import parse as parse_datetime
from django.apps import apps
from django.conf import settings
from django.contrib import auth
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.core.files.storage import default_storage
from django.db import connection, connections, transaction
from django.db.models import CharField, ForeignKey, ProtectedError, Q, RestrictedError
from django.http import FileResponse, HttpResponse, HttpResponseRedirect, JsonResponse
from django.utils import timezone
from django.utils.cache import get_conditional_response
from django.utils.http import content_disposition_header, quote_etag
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView
from drf_spectacular.plumbing import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema
from packaging import version
from rest_framework import exceptions, generics, mixins, serializers, status, viewsets
from rest_framework import permissions as rf_permissions
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.utils.encoders import JSONEncoder
from rest_framework.views import APIView
from rest_framework.views import exception_handler as rf_exception_handler
from reversion.models import Version

from waldur_core import __version__
from waldur_core.configuration import config
from waldur_core.configuration.models import Setting, Source
from waldur_core.configuration.secrets import redact_constance_secrets
from waldur_core.core import (
    WaldurExtension,
    access,
    auth_hooks,
    features,
    models,
    password_attempts,
    pdf,
    permissions,
    public_settings_cache,
    reauthentication,
)
from waldur_core.core import (
    filters as core_filters,
)
from waldur_core.core import (
    hooks as core_hooks,
)
from waldur_core.core.auth_utils import is_delegated
from waldur_core.core.authentication import (
    OIDC_AUTHENTICATION_METHODS,
    AuthenticationMethod,
    get_authentication_method,
    refresh_token,
    set_authentication_method,
)
from waldur_core.core.enums import (
    LoginFailureCode,
    LogoutFailureCode,
    ReauthenticationAction,
    ReauthenticationMethod,
    TableGrowthPeriods,
)
from waldur_core.core.exceptions import (
    ExtensionDisabled,
    IncorrectStateException,
    ThrottledWithRetryAfter,
)
from waldur_core.core.features import FEATURES
from waldur_core.core.fields import COUNTRIES
from waldur_core.core.handlers import emit_user_blocked_event
from waldur_core.core.logos import DEFAULT_LOGOS, LOGO_MAP, build_logo_url
from waldur_core.core.metadata import WaldurConfiguration
from waldur_core.core.metadata_schemas import (
    EventMetadataResponseSerializer,
    FeatureMetadataResponseSerializer,
    PermissionMetadataResponseSerializer,
    SettingsMetadataResponseSerializer,
)
from waldur_core.core.mixins import ensure_atomic_transaction
from waldur_core.core.models import DailyTableSizeHistory, TokenExchangeCode
from waldur_core.core.permissions import (
    IsStaffOrSupportUser,
    IsStaffWriterOrSupportReader,
    PATScopeAwareIsAdminUser,
    can_read_constance_secrets,
    has_staff_access,
)
from waldur_core.core.serializers import (
    EXPORT_PDF_MAX_CELLS,
    EXPORT_PDF_MAX_CHARACTERS,
    EXPORT_PDF_MAX_COLUMNS,
    EXPORT_PDF_MAX_IMAGE_BYTES,
    EXPORT_PDF_MAX_IMAGE_PIXELS,
    EXPORT_PDF_MAX_ROWS,
    AuthTokenChallengeSerializer,
    AvailableBindingTargetSerializer,
    AvailableScopeSerializer,
    BindableEntitySerializer,
    CeleryStatsResponseSerializer,
    ConstanceSettingsSerializer,
    CoreAuthTokenSerializer,
    DatabaseStatsResponseSerializer,
    DedicatedUserTargetSerializer,
    DedicatedUserTokenCreatedSerializer,
    DedicatedUserTokenCreateSerializer,
    EmptySerializer,
    ExportPdfSerializer,
    LogoutSerializer,
    ObtainAuthTokenSerializer,
    PatTemplateSerializer,
    PatTemplateTargetSerializer,
    PersonalAccessTokenCreatedSerializer,
    PersonalAccessTokenCreateSerializer,
    PersonalAccessTokenNetworkAclSerializer,
    PersonalAccessTokenSerializer,
    QuerySerializer,
    ReauthenticationGrantSerializer,
    ReauthenticationPasswordSerializer,
    ServiceAccountTokenSerializer,
    SettingSourceSerializer,
    TableGrowthStatsResponseSerializer,
    TableGrowthTriggerResponseSerializer,
    ThrottledSerializer,
    TokenExchangeSerializer,
    VersionHistorySerializer,
    VersionSerializer,
    _serialize_allowed_scopes,
)
from waldur_core.core.settings_groups import (
    ImageSettings,
    PatSettings,
    TableGrowthSettings,
    UpdateCheckSettings,
)
from waldur_core.core.tasks import sample_table_sizes
from waldur_core.core.utils import (
    can_use_personal_access_tokens,
    format_homeport_link,
    get_constance_setting_type,
    get_ip_address,
    get_rate_limit_address,
    network_acl_widens,
    request_object,
)
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.logging.event_logger import get_event_groups
from waldur_core.media import models as media_models
from waldur_core.media.storage import DatabaseStorage
from waldur_core.passkeys import models as passkey_models
from waldur_core.passkeys import policy as passkey_policy
from waldur_core.passkeys import services as passkey_services
from waldur_core.permissions import binding_entities, pat_templates
from waldur_core.permissions.enums import (
    BINDABLE_TYPE_MAP,
    CREATE_PERMISSIONS,
    PERMISSION_DESCRIPTION,
    TYPE_KEY_BY_CT,
    PermissionEnum,
    RoleEnum,
)
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import check_pat_support_scope
from waldur_core.web_shell import tickets as web_shell_tickets

logger = logging.getLogger(__name__)


def count_action(func):
    """Opt a detail-scoped list @action into a HEAD `count` companion operation.

    Collection endpoints get a `_count` HEAD operation (and thus an SDK
    `*Count` method) automatically. Detail-scoped actions do not, because a
    count is usually meaningless there. Actions that return a list (e.g.
    `list_users`) can opt in by stacking this on top of the @action decorator;
    WaldurOpenApiInspector reads the flag when generating the schema.
    """
    func.count_enabled = True
    return func


def no_count_action(func):
    """Opt a collection-scoped @action out of its HEAD `count` companion.

    The inverse of :func:`count_action`. Collection endpoints get a `_count`
    HEAD operation automatically, which reaches the SDK as a `*Count` method
    described as "Get number of items in the collection". That is a dead method
    for an action that does not paginate — one returning a single object, or a
    list built with a plain ``Response`` so no ``X-Result-Count`` header is ever
    set.

    An action that paginates has a working count and should **not** use this;
    let it keep the companion and short-circuit ``request.method == "HEAD"``
    before serialising the page, as ``list_users`` does.
    """
    func.count_disabled = True
    return func


def validate_authentication_method(method):
    def wrapper(view_func):
        @functools.wraps(view_func)
        def wrapped_view(*args, **kwargs):
            if method not in settings.WALDUR_CORE["AUTHENTICATION_METHODS"]:
                message = (
                    "Authentication method is disabled. "
                    "Please use another authentication method or contact staff."
                )
                return JsonResponse(
                    status=status.HTTP_401_UNAUTHORIZED, data={"detail": message}
                )
            return view_func(*args, **kwargs)

        return wrapped_view

    return wrapper


# The password login's lockout. Re-authenticating with a password counts
# toward it too, so that a token holder cannot guess the password there instead.
LOGIN_LOCKOUT_MINUTES = 10
MAX_LOGIN_FAILURES = 4


def login_failures_key(username, source_ip):
    return f"LOGIN_FAILURES_OF_{username}_AT_{source_ip}"


class ObtainAuthToken(APIView):
    """
    API view loosely based on DRF's default ObtainAuthToken,
    but with the responses formats and status codes aligned with BasicAuthentication behavior.
    """

    throttle_classes = ()
    permission_classes = ()
    # This view authenticates by credentials in the body; who the request
    # already is, is irrelevant to it. Leaving the default authenticators on
    # made SessionAuthentication pick up any Django `sessionid` cookie for this
    # origin — set by Django admin, which the SPA is served alongside — and DRF
    # then enforces CSRF on it. A login POST carries no CSRF token, so the
    # credentials were never even read: it failed with "CSRF Failed: CSRF token
    # missing." until the user cleared their cookies. Nothing here reads
    # request.user, so there is nothing to authenticate.
    authentication_classes = ()
    serializer_class = ObtainAuthTokenSerializer
    # The sign-in itself: the username and password in the body authenticate.
    access_declarations = {"post": [access.public()]}

    @extend_schema(
        summary="Obtain authentication token",
        description="Authenticates a user with username and password and returns an authentication token.",
        request=ObtainAuthTokenSerializer,
        responses={
            200: CoreAuthTokenSerializer,
            # A 401 is either a rejected credential or a correct password that
            # still owes a passkey; the body discriminates.
            401: AuthTokenChallengeSerializer,
            # Too many failed attempts from the client's address.
            429: ThrottledSerializer,
        },
        examples=[
            OpenApiExample(
                "Valid request",
                summary="Valid request example",
                description="Example of a valid request to obtain an authentication token.",
                value={"username": "alice", "password": "$ecr3t"},
                request_only=True,
            ),
            OpenApiExample(
                "Success response",
                summary="Success response example",
                description="Example of a successful response with the authentication token.",
                value={"token": "c84d653b9ec92c6cbac41c706593e66f567a7fa4"},
                response_only=True,
                status_codes=[200],
            ),
            OpenApiExample(
                "Field validation failure response",
                summary="Field validation failure response example",
                description="Example of a response when field validation fails.",
                value={"password": ["This field is required."]},
                response_only=True,
                status_codes=[401],
            ),
            OpenApiExample(
                "Invalid credentials failure response",
                summary="Invalid credentials failure response example",
                description="Example of a response when invalid credentials are provided.",
                value={"detail": "Invalid username/password"},
                response_only=True,
                status_codes=[401],
            ),
        ],
    )
    @validate_authentication_method("LOCAL_SIGNIN")
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        username = serializer.validated_data["username"]

        # Failed attempts from this address, for whichever usernames.
        wait = password_attempts.retry_after(request)
        if wait:
            raise ThrottledWithRetryAfter(
                wait, detail=str(_("Too many failed sign-ins from your address."))
            )

        source_ip = get_rate_limit_address(request)
        auth_failure_key = login_failures_key(username, source_ip)
        auth_failures = cache.get(auth_failure_key) or 0
        lockout_time_in_mins = LOGIN_LOCKOUT_MINUTES
        max_auth_failures = MAX_LOGIN_FAILURES

        if auth_failures >= max_auth_failures:
            logger.debug(
                "Not returning auth token: "
                f"username {username} from {source_ip} is locked out"
            )
            return Response(
                data={
                    "detail": _("Username is locked out. Try in %s minutes.")
                    % lockout_time_in_mins
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
        user = auth.authenticate(
            request=request,
            username=username,
            password=serializer.validated_data["password"],
        )

        if not user:
            logger.debug("Not returning auth token: user %s does not exist", username)
            cache.set(auth_failure_key, auth_failures + 1, lockout_time_in_mins * 60)
            password_attempts.record_failure(request)
            event_logger.emit(
                "User {username} failed to authenticate with username and password.",
                event_type=EventType.AUTH_LOGIN_FAILED_WITH_USERNAME,
                event_context={"username": username},
                scopes=[],
            )

            # Emit a block event when the failure counter reaches the lockout
            # threshold. emit_user_blocked_event dedups within the lockout
            # window, so subsequent attempts do not produce duplicate events.
            if auth_failures + 1 >= max_auth_failures:
                # The resolved client address, not the counter's fallback: an
                # address that cannot be resolved is a proxy's, not the client's.
                emit_user_blocked_event(
                    username, get_ip_address(request), lockout_time_in_mins * 60
                )

            return Response(
                data={"detail": _("Invalid username/password.")},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        else:
            cache.delete(auth_failure_key)

        if not user.is_active:
            logger.debug("Not returning auth token: user %s is disabled", username)
            return Response(
                data={"detail": _("User account is disabled.")},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # A correct password is not, on its own, a completed login when a
        # second factor is required. Nothing below this point may run until
        # the passkey has verified: refresh_token() bumps token.created, so
        # calling it here would let a password alone extend the life of an
        # existing — possibly attacker-held — token, and last_login and the
        # AUTH_LOGGED_IN event would both record a session that has not begun.
        if passkey_services.user_requires_mfa(user):
            ceremony = passkey_services.create_mfa_ceremony(user)
            logger.debug(
                "Password accepted for %s; awaiting passkey second factor", user
            )
            # 401 rather than a 200 carrying the handle. A 200 would make
            # `token` optional in the shared response schema, which churns the
            # generated clients for every consumer — including the ones that
            # never enable passkeys — and turns a missing field into a silent
            # KeyError for non-browser callers. A status they already handle
            # is the honest answer: authentication is genuinely incomplete.
            #
            # The handle rides in the body, and is not redeemable for
            # anything; `passkey_required` discriminates this from a rejected
            # password, which is also a 401.
            return Response(
                data={
                    "detail": _("Passkey verification required."),
                    "passkey_required": True,
                    "pending_passkey_ceremony": ceremony.uuid,
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        token = refresh_token(cast(models.User, user))
        user.last_login = timezone.now()
        user.save(update_fields=["last_login"])
        set_authentication_method(request, AuthenticationMethod.LOCAL, user)

        logger.debug("Returning token for successful login of user %s", user)

        event_logger.emit(
            "User {user_username} with full name {user_full_name} "
            "authenticated successfully with username and password.",
            event_type=EventType.AUTH_LOGGED_IN_WITH_USERNAME,
            event_context={"user": user, "request": request},
            scopes=[user],
        )

        return Response({"token": token.key})


class ReauthenticationPasswordView(
    reauthentication.ThrottledGrantEndpointMixin, APIView
):
    """Confirm the caller's identity with their password, for one change.

    The password check is the sign-in's own: ``auth.authenticate``, so that
    django-axes counts a wrong password and refuses a locked-out username, and
    the login view's failure counter, so that a wrong password here locks the
    password login out as well, and the other way round.
    """

    permission_classes = (rf_permissions.IsAuthenticated,)
    access_declarations = {
        "post": [
            access.owned(
                "A re-authentication grant for the caller, who gives their own "
                "password; not while impersonating or with a personal access "
                "token or an OIDC access token."
            )
        ]
    }

    @extend_schema(
        summary="Re-authenticate with a password",
        description=(
            "Returns a single-use grant for one change that requires "
            "re-authentication, to send in the X-Reauthentication-Grant "
            "header. Wrong passwords count toward the sign-in lockout."
        ),
        request=ReauthenticationPasswordSerializer,
        responses={
            201: ReauthenticationGrantSerializer,
            **reauthentication.THROTTLED_RESPONSES,
        },
    )
    def post(self, request):
        serializer = ReauthenticationPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        user = request.user

        reauthentication.refuse_delegated(request, action)
        if not reauthentication.is_method_available(
            user, ReauthenticationMethod.PASSWORD
        ):
            raise ValidationError(
                {
                    "password": [
                        _("Your account cannot confirm its identity with a password.")
                    ]
                }
            )

        wait = password_attempts.retry_after(request)
        if wait:
            raise reauthentication.ReauthenticationThrottled(
                wait, detail=str(_("Too many failed sign-ins from your address."))
            )

        source_ip = get_rate_limit_address(request)
        failure_key = login_failures_key(user.username, source_ip)
        failures = cache.get(failure_key) or 0
        if failures >= MAX_LOGIN_FAILURES or AxesProxyHandler.is_locked(
            request, {"username": user.username}
        ):
            # At most this long: the counters do not say how much is left.
            # DRF joins the wait to the message as a plain string.
            raise reauthentication.ReauthenticationThrottled(
                LOGIN_LOCKOUT_MINUTES * 60,
                detail=str(_("Too many failed attempts to confirm your identity.")),
            )

        authenticated = auth.authenticate(
            request=request,
            username=user.username,
            password=serializer.validated_data["password"],
        )
        if authenticated is None or authenticated.pk != user.pk:
            cache.set(failure_key, failures + 1, LOGIN_LOCKOUT_MINUTES * 60)
            password_attempts.record_failure(request)
            reauthentication.emit_failed(user, action, ReauthenticationMethod.PASSWORD)
            if failures + 1 >= MAX_LOGIN_FAILURES:
                emit_user_blocked_event(
                    user.username,
                    get_ip_address(request),
                    LOGIN_LOCKOUT_MINUTES * 60,
                )
            raise ValidationError({"password": [_("The password is incorrect.")]})
        cache.delete(failure_key)

        grant, secret = reauthentication.issue_grant(
            user, action, ReauthenticationMethod.PASSWORD
        )
        return Response(
            ReauthenticationGrantSerializer(
                {"grant": secret, "action": action, "expires_at": grant.expires_at}
            ).data,
            status=status.HTTP_201_CREATED,
        )


TOKEN_EXCHANGE_TTL = timedelta(seconds=10)
_INVALID_CODE_RESPONSE = {"detail": _("Invalid or expired exchange code.")}


class TokenExchangeView(APIView):
    permission_classes = ()
    throttle_scope = "token_exchange"
    serializer_class = TokenExchangeSerializer
    # The code is what authorizes the exchange, so no sign-in is needed.
    access_declarations = {
        "post": [
            access.custom(
                "Anyone with an unused exchange code issued in the last "
                f"{int(TOKEN_EXCHANGE_TTL.total_seconds())} seconds, which a "
                "completed external login redirects the browser with; no "
                "sign-in."
            )
        ]
    }

    @extend_schema(
        summary="Exchange code for token",
        description="Exchanges a short-lived one-time code for an authentication token.",
        request=TokenExchangeSerializer,
        responses={
            200: CoreAuthTokenSerializer,
            400: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        code = serializer.validated_data["code"]
        # Single-use: select the row for update, validate freshness, then delete
        # inside one transaction so concurrent requests can't both return a token.
        with transaction.atomic():
            exchange_code = (
                models.TokenExchangeCode.objects.select_for_update(of=("self",))
                .select_related("token")
                .filter(uuid=code)
                .first()
            )
            if exchange_code is None:
                return Response(
                    data=_INVALID_CODE_RESPONSE,
                    status=status.HTTP_400_BAD_REQUEST,
                )
            fresh = timezone.now() - exchange_code.created <= TOKEN_EXCHANGE_TTL
            token_key = exchange_code.resolve_token_key() if fresh else None
            exchange_code.delete()

        if not fresh or not token_key:
            return Response(
                data=_INVALID_CODE_RESPONSE,
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"token": token_key})


class ExportPdfView(APIView):
    """Render a table or a chart the client has already assembled as a PDF."""

    throttle_scope = "export_pdf"
    serializer_class = ExportPdfSerializer
    # Nothing is read from the database: the PDF holds only what is sent.
    access_declarations = {"post": [access.authenticated()]}

    @extend_schema(
        summary="Export a table or chart as PDF",
        description=(
            "Renders the title with either a table (columns and rows of text) "
            "or a chart (a base64-encoded PNG) as a PDF. Nothing is read from "
            "the database: the PDF holds only what the request sends. A table "
            f"may have at most {EXPORT_PDF_MAX_ROWS} rows, "
            f"{EXPORT_PDF_MAX_COLUMNS} columns, {EXPORT_PDF_MAX_CELLS} cells and "
            f"{EXPORT_PDF_MAX_CHARACTERS} characters; an image at most "
            f"{EXPORT_PDF_MAX_IMAGE_BYTES // (1024 * 1024)} MB and "
            f"{EXPORT_PDF_MAX_IMAGE_PIXELS} pixels."
        ),
        request=ExportPdfSerializer,
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
    )
    def post(self, request):
        serializer = ExportPdfSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        title = data["title"]
        if "image" in data:
            document = {"title": title, "image": True}
            files = {"chart.png": data["image"]}
        else:
            document = {
                "title": title,
                "columns": data["columns"],
                "rows": data["rows"],
            }
            files = None
        # One export at a time per user: each holds an API worker while it
        # renders, so parallel requests from one user could take them all.
        lock = f"export-pdf:{request.user.pk}"
        if not cache.add(lock, True, timeout=pdf.ISOLATED_TIMEOUT + 15):
            raise exceptions.Throttled(
                detail=_("Another PDF export of yours is still rendering.")
            )
        try:
            content = pdf.render_pdf_isolated(pdf.EXPORT_TEMPLATE, document, files)
        except pdf.PdfRenderTimeout:
            raise ValidationError(
                _("The PDF took too long to render. Export as CSV or Excel instead.")
            )
        except pdf.PdfRenderError:
            if files is None:
                # A table is validated text, which always renders: this is a
                # server fault, for error tracking rather than for the user.
                raise
            # An image that passed the header checks can still fail to decode.
            logger.warning("Chart export could not be rendered", exc_info=True)
            raise ValidationError(_("The chart image could not be read."))
        finally:
            cache.delete(lock)
        response = HttpResponse(content, content_type="application/pdf")
        response.headers["Content-Disposition"] = content_disposition_header(
            as_attachment=True, filename=f"{_export_file_name(title)}.pdf"
        )
        return response


def _export_file_name(title: str) -> str:
    # Path separators, characters Windows refuses, and control characters have
    # no place in a file name; nor does a name longer than file systems take.
    name = "".join(
        "_" if char in '<>:"/\\|?*' or not char.isprintable() else char
        for char in title
    ).strip()[:150]
    return name or "export"


class LogoutView(generics.GenericAPIView):
    permission_classes = (rf_permissions.IsAuthenticated,)
    filter_backends = []
    access_declarations = {
        "post": [
            access.owned(
                "The caller's own session and authentication token; while "
                "impersonating, the impersonator's."
            )
        ]
    }

    @extend_schema(
        summary="Log out",
        description="Logs out the current user by deleting their authentication token and revoking the identity provider tokens Waldur keeps for them. If single logout (SLO) is supported for the current authentication method (e.g., SAML2 or OIDC), this endpoint may return a logout URL to which the user should be redirected to complete the logout process on the identity provider side.",
        request=None,
        responses={
            200: LogoutSerializer,
            204: None,
        },
    )
    def post(self, request, format=None):
        # While impersonating, request.user is the impersonated user; the token
        # and session being logged out belong to the impersonator.
        user = getattr(request.user, "impersonator", None) or request.user
        # The identity provider tokens kept for the user would otherwise
        # outlive the logout (an offline refresh token does), still usable by
        # a later session of the same user.
        auth_hooks.run_logout_hooks(user)
        Token.objects.filter(user=user).delete()
        event_logger.emit(
            "User {user_username} with full name {user_full_name} logged out.",
            event_type=EventType.AUTH_LOGGED_OUT,
            event_context={"user": user, "request": request},
            scopes=[user],
        )
        saml2_state = {}
        logout_url = None
        authentication_method = get_authentication_method(request)
        if authentication_method in OIDC_AUTHENTICATION_METHODS:
            logout_url = auth_hooks.get_oidc_logout_url(authentication_method)
        elif (
            authentication_method == AuthenticationMethod.SAML2
            and settings.WALDUR_AUTH_SAML2.get("ENABLE_SINGLE_LOGOUT")
        ):
            logout_url = reverse("saml2-logout", request=request)
            # SAML2 single logout reads the IdP subject and its own state from
            # the session, so only that is carried into the new session.
            saml2_state = {
                key: value
                for key, value in request.session.items()
                if key.startswith("_saml2")
            }

        # A session started by an admin or SAML2 login would otherwise keep
        # authenticating the browser, and re-create the token, after logout.
        request.user = user  # carried by the user_logged_out signal
        auth.logout(request)
        request.session.update(saml2_state)
        if logout_url:
            return Response(status=status.HTTP_200_OK, data={"logout_url": logout_url})
        else:
            return Response(status=status.HTTP_204_NO_CONTENT)


# noinspection PyProtectedMember
def exception_handler(exc, context):
    if isinstance(exc, (ProtectedError, RestrictedError)):
        dependent_objects = (
            exc.protected_objects
            if isinstance(exc, ProtectedError)
            else exc.restricted_objects
        )
        if dependent_objects:
            dependent_names = sorted(
                {str(obj._meta.verbose_name_plural) for obj in dependent_objects}
            )

            try:
                # This exception should be raised from a viewset
                instance_meta = context["view"].get_queryset().model._meta
            except (AttributeError, KeyError):
                # Fallback, when instance being deleted cannot be inferred
                instance_name = "object"
            else:
                instance_name = str(instance_meta.verbose_name)

            detail = _(
                "Cannot delete {instance_name} with existing {dependant_objects}"
            ).format(
                instance_name=instance_name,
                dependant_objects=", ".join(dependent_names),
            )

            # We substitute exception here to get consistent representation
            # for both ProtectError and manually raised IncorrectStateException
            exc = IncorrectStateException(detail=detail)

    return rf_exception_handler(exc, context)


if TYPE_CHECKING:
    from rest_framework.request import Request

    class UserRequest(Request):
        """A request that only a signed-in user can make."""

        # Narrow DRF Request.user property to signed-in Waldur User.
        user: models.User  # ty: ignore[incompatible-property-override]


class ActionsViewSet(viewsets.ModelViewSet):
    """
    Treats all endpoint actions in the same way.

    1. Allow to define separate serializers for each action:

        def action(self, request, *args, **kwargs):
            serializer = self.get_serializer(...)
            ...

        action_serializer_class = ActionSerializer

    2. Allow to define validators for detail actions:

        def state_is_ok(obj):
            if obj.state != 'ok':
                raise IncorrectStateException('Instance should be in state OK.')

        @decorators.action(detail=True, )
        def action(self, request, *args, **kwargs):
            ...

        action_validators = [state_is_ok]

    3. Allow to define permissions checks for all actions or each action
       separately. Check ActionPermissionsBackend for more details.

    4. To avoid dancing around mixins - allow disabling actions:

        class MyView(ActionsViewSet):
            disabled_actions = ['create']  # error 405 will be returned on POST request
    """

    if TYPE_CHECKING:
        # IsAuthenticated is the default permission. A view that lets anonymous
        # callers in declares ``request: Request`` again.
        request: UserRequest  # ty: ignore[incompatible-mutable-override]

    disabled_actions = []
    # Actions that open their own transactions instead of running in the
    # request's one -- for example a bulk action that commits each item on its
    # own, so that one failing item neither undoes the others nor holds every
    # item's lock until the request ends.
    non_atomic_actions = ()
    permission_classes = (rf_permissions.IsAuthenticated, permissions.ActionsPermission)

    def dispatch(self, request, *args, **kwargs):
        action_map = getattr(self, "action_map", None) or {}
        if action_map.get(request.method.lower()) in self.non_atomic_actions:
            return super().dispatch(request, *args, **kwargs)
        return self._atomic_dispatch(request, *args, **kwargs)

    @ensure_atomic_transaction
    def _atomic_dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def get_serializer_class(self):
        default_serializer_class = super().get_serializer_class()
        if self.action is None:
            return default_serializer_class
        return getattr(
            self, self.action + "_serializer_class", default_serializer_class
        )

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if (
            self.action is None
        ):  # disable all checks if user tries to reach unsupported action
            return
        # check if action is allowed
        if self.action in getattr(self, "disabled_actions", []):
            raise exceptions.MethodNotAllowed(method=request.method)
        # skip validation for OPTIONS requests
        if self.action == "metadata":
            return
        self.validate_object_action(self.action)
        self.reset_filterset_class(self.action)

    def validate_object_action(self, action_name, obj=None):
        """Execute validation for actions that are related to particular object"""
        action_method = getattr(self, action_name)
        if not getattr(action_method, "detail", False) and action_name not in (
            "update",
            "partial_update",
            "destroy",
        ):
            # DRF does not add flag 'detail' to update and delete actions, however they execute operation with
            # particular object. We need to enable validation for them too.
            return
        validators = getattr(self, action_name + "_validators", [])
        for validator in validators:
            validator(obj or self.get_object())

    def reset_filterset_class(self, action_name):
        action_method = getattr(self, action_name)

        if getattr(action_method, "detail", False):
            self.filterset_class = None


class ReadOnlyActionsViewSet(ActionsViewSet):
    disabled_actions = ["create", "update", "partial_update", "destroy"]


def get_feature_values():
    return features.global_values()


def get_constance_plugin_settings(all_constance_values, plugin, fields):
    plugin_settings = {}
    if not all_constance_values:
        return plugin_settings
    for field in fields:
        key = f"{plugin}_{field}"
        if key in settings.PUBLIC_CONSTANCE_SETTINGS:
            plugin_settings[field] = all_constance_values.get(key)
    return plugin_settings


def get_public_settings(request=None):
    cached_settings, cache_token = public_settings_cache.load()
    if cached_settings:
        return cached_settings
    public_settings: dict[str, Any] = {}

    public_settings["FEATURES"] = get_feature_values()

    try:
        keys = WaldurConfiguration().Meta.public_settings
    except AttributeError:
        pass
    else:
        for s in keys:
            public_settings[s] = getattr(settings, s, None)

    for settings_name, section in WaldurConfiguration().__fields__.items():
        type_ = section.type_
        try:
            keys = type_.Meta.public_settings
        except AttributeError:
            continue
        extension_settings = getattr(settings, settings_name, None)
        if not extension_settings:
            continue
        public_settings[settings_name] = {}
        for s in keys:
            try:
                public_settings[settings_name][s] = extension_settings[s]
            except KeyError:
                pass

    # Processing other extensions
    for ext in WaldurExtension.get_extensions():
        settings_name = [x for x in dir(ext.Settings) if x.startswith("WALDUR_")]
        if not settings_name:
            continue

        settings_name = settings_name[0]
        extension_settings = getattr(settings, settings_name, None)
        if extension_settings and extension_settings.get("ENABLED", True):
            public_settings[settings_name] = {}

            for s in ext.get_public_settings():
                try:
                    public_settings[settings_name][s] = extension_settings[s]
                except KeyError:
                    pass

            for s, v in ext.get_dynamic_settings().items():
                public_settings[settings_name][s] = v

    constance_settings = {}
    all_constance_values = Setting.objects.values_with_defaults() if request else {}
    if request:
        for key, value in all_constance_values.items():
            if key in settings.PUBLIC_CONSTANCE_SETTINGS and not key.startswith(
                "WALDUR_"
            ):
                constance_settings[key] = value
    if public_settings.get("WALDUR_CORE"):
        if request:
            for key, val in LOGO_MAP.items():
                if constance_settings.get(key) or key in DEFAULT_LOGOS:
                    constance_settings[key] = build_logo_url(val, request)
        public_settings["WALDUR_CORE"].update(constance_settings)
        provider_name = public_settings["WALDUR_CORE"].get("DEFAULT_IDP")
        if provider_name:
            public_settings["WALDUR_CORE"]["DEFAULT_IDP"] = (
                auth_hooks.get_default_idp_info(provider_name)
            )
    if "WALDUR_CORE" in public_settings:
        # The effective state, not the raw setting: the web shell also needs
        # DEBUG, and its URL is handed out to staff only, by the ticket endpoint.
        public_settings["WALDUR_CORE"]["WEB_SHELL_ENABLED"] = (
            web_shell_tickets.is_enabled()
        )
    public_settings["WALDUR_SUPPORT"] = get_constance_plugin_settings(
        all_constance_values,
        "WALDUR_SUPPORT",
        [
            "ENABLED",
            "DISPLAY_REQUEST_TYPE",
            "ACTIVE_BACKEND_TYPE",
            "PROVIDER_ROUTING_ENABLED",
        ],
    )
    public_settings_cache.store(public_settings, cache_token)
    return public_settings


# ty does not take AsView, which api_view returns, for a callable.
@extend_schema(  # ty: ignore[invalid-argument-type]
    summary="Get public configuration",
    description="Returns a dictionary of public settings for the Waldur deployment. This includes feature flags, authentication methods, and other configuration details that are safe to expose to any user.",
    request=None,
    responses={status.HTTP_200_OK: OpenApiTypes.OBJECT},
)
@api_view(["GET"])
@permission_classes((rf_permissions.AllowAny,))
def configuration_detail(request):
    return Response(get_public_settings(request))


def _parse_bracket_notation(data):
    """
    Parse bracket notation keys from multipart form data into nested dicts.

    Converts keys like 'LOGIN_LOGO_MULTILINGUAL[de]' into
    {'LOGIN_LOGO_MULTILINGUAL': {'de': value}}.

    For JSON data (regular dicts), this function preserves the original structure
    including lists and nested objects.
    """
    import re

    # Check if data has bracket notation keys that need parsing
    bracket_pattern = re.compile(r"^(\w+)\[(\w+)\]$")
    has_bracket_keys = any(bracket_pattern.match(str(key)) for key in data.keys())

    # If no bracket notation keys exist, return data as-is to preserve lists/dicts
    if not has_bracket_keys:
        # For JSON data, use dict() to get a clean copy
        # For QueryDict/files, iterate to preserve file objects
        if hasattr(data, "getlist"):
            # It's a QueryDict, iterate to preserve structure
            result = {}
            for key in data.keys():
                values = data.getlist(key)
                result[key] = values if len(values) > 1 else data[key]
            return result
        else:
            # Regular dict (JSON), return as-is to preserve lists/nested structures
            return dict(data)

    # Build result dict by iterating over items to preserve file objects
    # Using dict(data) on QueryDict doesn't properly handle file uploads
    result = {key: value for key, value in data.items()}

    keys_to_remove = []
    nested_values = {}

    for key, value in data.items():
        match = bracket_pattern.match(key)
        if match:
            base_key, nested_key = match.groups()
            if base_key not in nested_values:
                nested_values[base_key] = {}
            nested_values[base_key][nested_key] = value
            keys_to_remove.append(key)

    for key in keys_to_remove:
        result.pop(key, None)

    result.update(nested_values)
    return result


@extend_schema(
    methods=["GET"],
    summary="Get all overridable settings",
    description=(
        "Returns all settings that can be overridden in the database. Staff "
        "receive every value. Support users receive the same keys, with "
        "secret_field values blanked."
    ),
    request=None,
    responses={status.HTTP_200_OK: ConstanceSettingsSerializer},
)
# ty does not treat AsView returned by api_view as a callable.
@extend_schema(  # ty: ignore[invalid-argument-type]
    methods=["POST"],
    summary="Update overridable settings",
    description="Updates one or more settings in the database. Requires staff permissions. Support users cannot update settings.",
    request=ConstanceSettingsSerializer,
    responses={status.HTTP_200_OK: None},
    examples=[
        OpenApiExample(
            "Enable marketplace and set a custom title",
            summary="An example of updating multiple settings at once.",
            value={
                "WALDUR_MARKETPLACE_ENABLED": True,
                "SITE_NAME": "My Custom Cloud Portal",
            },
            request_only=True,
        )
    ],
)
@api_view(["POST", "GET"])
@permission_classes((IsStaffWriterOrSupportReader,))
def override_db_settings(request):
    if request.method == "GET":
        values = Setting.objects.values_with_defaults()
        if not can_read_constance_secrets(request):
            values = redact_constance_secrets(values)
        return Response(values)

    # Parse bracket notation keys for nested dict fields (e.g., multilingual images)
    data = _parse_bracket_notation(request_object(request))

    serializer = ConstanceSettingsSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    serializer.save(source=Source.API, user=request.user)
    return Response(status=status.HTTP_200_OK)


# ty does not treat AsView returned by api_view as a callable.
@extend_schema(  # ty: ignore[invalid-argument-type]
    summary="Get where overridden settings come from",
    description=(
        "Lists every setting that has a value of its own or that the "
        "deployment manages, with who wrote it last, what re-applies it on "
        "every deploy and whether it is locked. A locked setting cannot be "
        "changed through /api/override-settings/."
    ),
    responses={status.HTTP_200_OK: SettingSourceSerializer(many=True)},
)
@api_view(["GET"])
@permission_classes((IsStaffWriterOrSupportReader,))
def override_settings_sources(request):
    # A managed row without a value is a deployment clearing the setting.
    rows = Setting.objects.filter(
        Q(value__isnull=False) | Q(locked=True) | ~Q(managed_by="")
    ).select_related("updated_by")
    return Response(SettingSourceSerializer(rows, many=True).data)


# ty does not treat AsView returned by api_view as a callable.
@extend_schema(  # ty: ignore[invalid-argument-type]
    summary="Update feature flags",
    description="Allows administrators to enable or disable specific feature flags in the system. The request should be a dictionary where keys are feature sections and values are dictionaries of feature keys and their boolean state.",
    request={
        "application/json": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "additionalProperties": {"type": "boolean"},
            },
        }
    },
    responses={status.HTTP_200_OK: str},
    examples=[
        OpenApiExample(
            "Update user and marketplace features",
            summary="Example of enabling SSH keys for users and concealing prices in the marketplace.",
            value={"user": {"ssh_keys": True}, "marketplace": {"conceal_prices": True}},
            request_only=True,
        ),
        OpenApiExample(
            "Successful response",
            summary="Example response after updating two features.",
            value="2 features are updated.",
            response_only=True,
            status_codes=[200],
        ),
    ],
)
@api_view(["POST"])
@permission_classes((PATScopeAwareIsAdminUser,))
def feature_values(request):
    # By section, then by feature. Checked as a whole before anything is saved.
    values = serializers.DictField(
        child=serializers.DictField(child=serializers.BooleanField())
    ).run_validation(request.data)
    updated = 0
    with transaction.atomic():
        for section in FEATURES:
            for feature in section["items"]:
                feature_value = values.get(section["key"], {}).get(feature["key"])
                if feature_value is not None:
                    models.Feature.objects.update_or_create(
                        key=f"{section['key']}.{feature['key']}",
                        defaults=dict(value=feature_value),
                    )
                    updated += 1
    return Response(data=f"{updated} features are updated.", status=status.HTTP_200_OK)


def redirect_with(url_template, **kwargs):
    params = urlencode(kwargs)
    url = f"{url_template}?{params}"
    return HttpResponseRedirect(url)


def login_completed(token, method="default"):
    if isinstance(token, Token):
        token_obj = token
    else:
        token_obj = Token.objects.get(key=token)
    exchange_code = TokenExchangeCode.generate_code(
        user=token_obj.user, token=token_obj
    )
    url = format_homeport_link(
        "login_completed/{code}/{method}/", code=exchange_code.uuid.hex, method=method
    )
    return HttpResponseRedirect(url)


def login_failed(code: LoginFailureCode):
    """Send the browser to the frontend's login-failed page.

    Only the code travels in the URL; the page has its own text for each. Put
    any detail in the failed-login event or the logs, never here.
    """
    url_template = format_homeport_link("login_failed/")
    return redirect_with(url_template, code=LoginFailureCode(code).value)


def logout_completed():
    return HttpResponseRedirect(format_homeport_link("logout_completed/"))


def logout_failed(code: LogoutFailureCode):
    """Send the browser to the frontend's logout-failed page.

    Only the code travels in the URL; the page has its own text for each. Put
    any detail in the logs, never here.
    """
    url_template = format_homeport_link("logout_failed/")
    return redirect_with(url_template, code=LogoutFailureCode(code).value)


if TYPE_CHECKING:

    class _CreateViewSetHost(mixins.CreateModelMixin, viewsets.GenericViewSet): ...

    class _UpdateViewSetHost(mixins.UpdateModelMixin, viewsets.GenericViewSet): ...

    # What the mixins below are mixed into.
    _APIViewHost = APIView
    _ViewSetHost = viewsets.GenericViewSet
else:
    _CreateViewSetHost = object
    _UpdateViewSetHost = object
    _APIViewHost = object
    _ViewSetHost = object


class ConstanceCheckExtensionMixin(_APIViewHost):
    """Raise exception if extension is disabled"""

    extension_name: str

    def initial(self, request, *args, **kwargs):
        conf = getattr(config, f"{self.extension_name}_ENABLED", None)
        if not conf:
            raise ExtensionDisabled()
        return super().initial(request, *args, **kwargs)


class ExtraContextTemplateView(TemplateView):
    extra_context = None

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        if self.extra_context:
            extra = {}
            for key, value in self.extra_context.items():
                if callable(value):
                    value = value()
                extra[key] = value
            context.update(extra)
        return context


class CreateReversionMixin(_CreateViewSetHost):
    """Mixin to automatically create revision tracking for create operations."""

    def perform_create(self, serializer):
        with reversion.create_revision():
            super().perform_create(serializer)
            reversion.set_user(self.request.user)
            reversion.set_comment("Created via REST API")


class UpdateReversionMixin(_UpdateViewSetHost):
    """Mixin to automatically create revision tracking for update operations."""

    def perform_update(self, serializer):
        with reversion.create_revision():
            super().perform_update(serializer)
            reversion.set_user(self.request.user)
            reversion.set_comment("Updated via REST API")


class HistoryViewSetMixin(_ViewSetHost):
    """
    Mixin that adds version history endpoints to ViewSets.

    Requirements:
    - Model must be registered with django-reversion
    - ViewSet must have get_object() method
    - ViewSet must support pagination

    Provides:
    - GET /{resource}/{uuid}/history/ - List version history
    - GET /{resource}/{uuid}/history/at/?timestamp=... - State at timestamp

    Configuration (optional class attributes):
    - history_serializer_class: Serializer for version objects (default: VersionHistorySerializer)
    """

    # Allow subclasses to override the serializer
    history_serializer_class = VersionHistorySerializer

    def _get_history_serializer_class(self):
        """Get the serializer class for history endpoints."""
        return getattr(self, "history_serializer_class", VersionHistorySerializer)

    def _get_content_type_for_model(self):
        """Get the ContentType for the ViewSet's model."""
        queryset = self.get_queryset()
        return ContentType.objects.get_for_model(queryset.model)

    def _get_versions_queryset(self, obj):
        """Get queryset of versions for the given object."""
        content_type = self._get_content_type_for_model()
        return (
            Version.objects.filter(
                content_type=content_type,
                object_id=str(obj.pk),
            )
            .select_related("revision", "revision__user")
            .order_by("-revision__date_created")
        )

    @staticmethod
    def _parse_timestamp(name, value):
        """The moment a query parameter names, in the current time zone if it
        does not name one."""
        try:
            moment = parse_datetime(value)
            if timezone.is_naive(moment):
                moment = timezone.make_aware(moment)
        except (ValueError, TypeError, OverflowError):
            raise ValidationError({name: "Invalid timestamp format."})
        return moment

    @extend_schema(
        summary="Get version history",
        description="Returns the version history for this object. Only accessible by staff and support users.",
        parameters=[
            OpenApiParameter(
                "created_before",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter versions created before this timestamp (ISO 8601)",
            ),
            OpenApiParameter(
                "created_after",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter versions created after this timestamp (ISO 8601)",
            ),
        ],
        responses=VersionHistorySerializer(many=True),
    )
    @action(
        detail=True,
        methods=["get"],
        permission_classes=[rf_permissions.IsAuthenticated, IsStaffOrSupportUser],
    )
    def history(self, request, uuid=None):
        """Return version history for an object."""
        obj = self.get_object()
        versions = self._get_versions_queryset(obj)

        # Apply date filters
        for name, lookup in (("created_before", "lt"), ("created_after", "gt")):
            value = request.query_params.get(name)
            if value:
                moment = self._parse_timestamp(name, value)
                versions = versions.filter(
                    **{f"revision__date_created__{lookup}": moment}
                )

        page = self.paginate_queryset(versions)
        serializer_class = self._get_history_serializer_class()
        if page is not None:
            serializer = serializer_class(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = serializer_class(versions, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get object state at a specific timestamp",
        description="Returns the state of the object as it was at the specified timestamp. Only accessible by staff and support users.",
        parameters=[
            OpenApiParameter(
                "timestamp",
                type=str,
                location=OpenApiParameter.QUERY,
                description="ISO 8601 timestamp to query the object state at",
                required=True,
            ),
        ],
        responses={
            200: VersionHistorySerializer,
            400: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="history/at",
        permission_classes=[rf_permissions.IsAuthenticated, IsStaffOrSupportUser],
    )
    def history_at(self, request, uuid=None):
        """Return object state at a specific timestamp."""
        obj = self.get_object()
        timestamp_str = request.query_params.get("timestamp")

        if not timestamp_str:
            raise ValidationError({"timestamp": "This parameter is required."})

        timestamp = self._parse_timestamp("timestamp", timestamp_str)

        versions = self._get_versions_queryset(obj)
        version = versions.filter(revision__date_created__lte=timestamp).first()

        if not version:
            first_version = versions.last()
            if not first_version:
                raise ValidationError(
                    {"timestamp": "No version history exists for this object."}
                )
            first_version_date = JSONEncoder().default(
                first_version.revision.date_created
            )
            raise ValidationError(
                {
                    "timestamp": "Timestamp predates the first recorded version "
                    f"at {first_version_date}."
                }
            )

        serializer_class = self._get_history_serializer_class()
        serializer = serializer_class(version)
        data = serializer.data
        data["queried_at"] = timestamp_str
        return Response(data)


class CeleryStatsViewSet(generics.GenericAPIView):
    """
    API endpoint for monitoring Celery worker status and task queues.

    This endpoint provides real-time information about Celery workers,
    including currently executing tasks, scheduled tasks, and worker statistics.
    """

    permission_classes = [rf_permissions.IsAuthenticated, permissions.IsSupport]
    filter_backends = []
    serializer_class = EmptySerializer

    @extend_schema(
        summary="Get Celery worker statistics",
        description="""Provides a comprehensive snapshot of all Celery workers' status.

This endpoint returns detailed information about:
- **active**: Tasks currently being executed by workers
- **scheduled**: Tasks scheduled for future execution (with ETA)
- **reserved**: Tasks received by workers but not yet started
- **revoked**: Task IDs that have been canceled/revoked
- **query_task**: Results of task queries (if any)
- **stats**: Detailed worker statistics including uptime, pool info, and broker connection

Each field is a dictionary where keys are worker names (e.g., 'celery@hostname').
If no workers are available, fields will be `null`.

Requires support user permissions.""",
        responses={status.HTTP_200_OK: CeleryStatsResponseSerializer},
        examples=[
            OpenApiExample(
                "Celery stats with active workers",
                summary="Response when Celery workers are running",
                description="Example showing active workers with tasks in various states.",
                value={
                    "active": {
                        "celery@worker1": [
                            {
                                "id": "e3a95109-acd5-4f5a-b4c4-65f2f4e5d123",
                                "name": "waldur_core.tasks.send_email",
                                "args": ["user@example.com"],
                                "kwargs": {"subject": "Welcome"},
                                "type": "waldur_core.tasks.send_email",
                                "hostname": "celery@worker1",
                                "time_start": 1703952000.123456,
                                "acknowledged": True,
                                "worker_pid": 12345,
                            }
                        ]
                    },
                    "scheduled": {"celery@worker1": []},
                    "reserved": {"celery@worker1": []},
                    "revoked": {"celery@worker1": []},
                    "query_task": None,
                    "stats": {
                        "celery@worker1": {
                            "broker": {
                                "hostname": "redis",
                                "port": 6379,
                                "transport": "redis",
                                "virtual_host": "0",
                            },
                            "clock": "12345",
                            "uptime": 86400,
                            "pid": 1234,
                            "pool": {
                                "max_concurrency": 4,
                                "processes": [12345, 12346, 12347, 12348],
                            },
                            "prefetch_count": 16,
                            "total": {
                                "waldur_core.tasks.send_email": 150,
                                "waldur_core.tasks.cleanup": 42,
                            },
                        }
                    },
                },
                response_only=True,
                status_codes=[200],
            ),
            OpenApiExample(
                "No workers available",
                summary="Response when no Celery workers are running",
                description="All fields are null when workers are offline or unreachable.",
                value={
                    "active": None,
                    "scheduled": None,
                    "reserved": None,
                    "revoked": None,
                    "query_task": None,
                    "stats": None,
                },
                response_only=True,
                status_codes=[200],
            ),
        ],
    )
    def get(self, request, *args, **kwargs):
        """
        Retrieve current Celery worker statistics and task information.

        Returns a snapshot of all registered Celery workers, their active tasks,
        scheduled tasks, reserved tasks, revoked task IDs, and detailed statistics.
        """
        inspect = current_app.control.inspect()
        data = {
            "active": inspect.active(),
            "scheduled": inspect.scheduled(),
            "reserved": inspect.reserved(),
            "revoked": inspect.revoked(),
            "query_task": inspect.query_task(),
            "stats": inspect.stats(),
        }
        return Response(
            data,
            status=status.HTTP_200_OK,
        )


SQL_TABLE_SIZES = """
SELECT
    relname AS table_name,
    pg_total_relation_size(relid) AS total_size,
    pg_relation_size(relid) AS data_size,
    (pg_total_relation_size(relid) - pg_relation_size(relid)) AS external_size
FROM
    pg_catalog.pg_statio_user_tables
ORDER BY
    pg_total_relation_size(relid) DESC,
    pg_relation_size(relid) DESC
LIMIT 10;
"""

SQL_CONNECTION_STATS = """
SELECT
    COUNT(*) FILTER (WHERE state = 'active') AS active,
    COUNT(*) FILTER (WHERE state = 'idle') AS idle,
    COUNT(*) FILTER (WHERE state = 'idle in transaction') AS idle_in_transaction,
    COUNT(*) FILTER (WHERE wait_event_type = 'Lock') AS waiting,
    (SELECT setting::int FROM pg_settings WHERE name = 'max_connections') AS max_connections
FROM pg_stat_activity
WHERE backend_type = 'client backend';
"""

SQL_DATABASE_SIZE = """
SELECT
    current_database() AS database_name,
    pg_database_size(current_database()) AS total_size_bytes,
    (SELECT COALESCE(SUM(pg_relation_size(oid)), 0) FROM pg_class WHERE relkind = 'r') AS data_size_bytes,
    (SELECT COALESCE(SUM(pg_relation_size(oid)), 0) FROM pg_class WHERE relkind = 'i') AS index_size_bytes;
"""

SQL_CACHE_PERFORMANCE = """
SELECT
    CASE
        WHEN (blks_hit + blks_read) > 0
        THEN ROUND(100.0 * blks_hit / (blks_hit + blks_read), 2)
        ELSE NULL
    END AS buffer_cache_hit_ratio,
    (SELECT setting FROM pg_settings WHERE name = 'shared_buffers') AS shared_buffers,
    (SELECT setting FROM pg_settings WHERE name = 'effective_cache_size') AS effective_cache_size
FROM pg_stat_database
WHERE datname = current_database();
"""

SQL_INDEX_HIT_RATIO = """
SELECT
    CASE
        WHEN (idx_blks_hit + idx_blks_read) > 0
        THEN ROUND(100.0 * idx_blks_hit / (idx_blks_hit + idx_blks_read), 2)
        ELSE NULL
    END AS index_hit_ratio
FROM pg_statio_user_indexes
LIMIT 1;
"""

SQL_TRANSACTION_STATS = """
SELECT
    xact_commit AS committed,
    xact_rollback AS rolled_back,
    CASE
        WHEN (xact_commit + xact_rollback) > 0
        THEN ROUND(100.0 * xact_rollback / (xact_commit + xact_rollback), 4)
        ELSE 0
    END AS rollback_ratio_percent,
    deadlocks
FROM pg_stat_database
WHERE datname = current_database();
"""

SQL_LOCK_STATS = """
SELECT
    COUNT(*) AS total_locks,
    COUNT(*) FILTER (WHERE NOT granted) AS waiting_locks,
    COUNT(*) FILTER (WHERE mode = 'AccessExclusiveLock') AS access_exclusive_locks
FROM pg_locks;
"""

SQL_MAINTENANCE_STATS = """
SELECT
    (SELECT age(datfrozenxid) FROM pg_database WHERE datname = current_database()) AS oldest_transaction_age,
    COUNT(*) FILTER (WHERE n_dead_tup > n_live_tup * 0.1 AND n_live_tup > 0) AS tables_needing_vacuum,
    COALESCE(SUM(n_dead_tup), 0) AS total_dead_tuples,
    COALESCE(SUM(n_live_tup), 0) AS total_live_tuples
FROM pg_stat_user_tables;
"""

SQL_ACTIVE_QUERIES = """
SELECT
    pid,
    EXTRACT(EPOCH FROM (now() - query_start)) AS duration_seconds,
    state,
    wait_event_type,
    LEFT(query, 100) AS query_preview
FROM pg_stat_activity
WHERE state = 'active'
    AND pid != pg_backend_pid()
    AND backend_type = 'client backend'
ORDER BY query_start ASC
LIMIT 10;
"""

SQL_QUERY_PERFORMANCE = """
SELECT
    COALESCE(SUM(seq_scan), 0) AS seq_scan_count,
    COALESCE(SUM(seq_tup_read), 0) AS seq_scan_rows,
    COALESCE(SUM(idx_scan), 0) AS index_scan_count,
    COALESCE(SUM(idx_tup_fetch), 0) AS index_scan_rows
FROM pg_stat_user_tables;
"""

SQL_TEMP_FILES = """
SELECT
    COALESCE(temp_files, 0) AS temp_files_count,
    COALESCE(temp_bytes, 0) AS temp_files_bytes
FROM pg_stat_database
WHERE datname = current_database();
"""

SQL_REPLICATION_STATUS = """
SELECT
    pg_is_in_recovery() AS is_replica,
    CASE
        WHEN NOT pg_is_in_recovery() THEN pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')
        ELSE NULL
    END AS wal_bytes;
"""

SQL_REPLICATION_LAG = """
SELECT
    CASE
        WHEN pg_is_in_recovery()
        THEN pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())
        ELSE NULL
    END AS replication_lag_bytes;
"""


def dictfetchall(cursor):
    """
    Return all rows from a cursor as a dict.
    Assume the column names are unique.
    """
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def dictfetchone(cursor):
    """
    Return one row from a cursor as a dict.
    Assume the column names are unique.
    """
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    return dict(zip(columns, row)) if row else {}


def convert_decimal_values(data):
    """
    Convert Decimal values to native Python types (int or float).
    This is needed because PostgreSQL returns Decimal for aggregate functions.
    """
    from decimal import Decimal

    if isinstance(data, dict):
        return {k: convert_decimal_values(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [convert_decimal_values(item) for item in data]
    elif isinstance(data, Decimal):
        # Convert to int if it's a whole number, otherwise float
        if data == int(data):
            return int(data)
        return float(data)
    return data


class DatabaseStatsViewSet(APIView):
    permission_classes = [rf_permissions.IsAuthenticated, permissions.IsSupport]

    @extend_schema(
        summary="Get comprehensive database statistics",
        description="""Retrieves comprehensive statistics about the PostgreSQL database including:
- **Table statistics**: Top 10 largest tables by size
- **Connection statistics**: Active, idle, and waiting connections with utilization
- **Database size**: Total size, data size, and index size
- **Cache performance**: Buffer cache and index hit ratios (should be >99%)
- **Transaction statistics**: Commits, rollbacks, deadlocks
- **Lock statistics**: Current locks and waiting queries
- **Maintenance statistics**: Dead tuples, vacuum needs, oldest transaction age
- **Active queries**: Currently running queries with duration
- **Query performance**: Sequential vs index scan ratios
- **Replication status**: WAL size and replication lag (if applicable)

This information is useful for monitoring, debugging, and performance tuning.
Requires support user permissions.""",
        request=None,
        responses=DatabaseStatsResponseSerializer,
    )
    def get(self, request, *args, **kwargs):
        with connection.cursor() as cursor:
            # Table sizes
            cursor.execute(SQL_TABLE_SIZES)
            table_stats = dictfetchall(cursor)

            # Connection stats
            cursor.execute(SQL_CONNECTION_STATS)
            conn_data = dictfetchone(cursor)
            total_connections = (
                conn_data.get("active", 0)
                + conn_data.get("idle", 0)
                + conn_data.get("idle_in_transaction", 0)
            )
            max_conn = conn_data.get("max_connections", 1)
            conn_data["utilization_percent"] = (
                round(100.0 * total_connections / max_conn, 2) if max_conn > 0 else 0
            )

            # Database size
            cursor.execute(SQL_DATABASE_SIZE)
            db_size = dictfetchone(cursor)

            # Cache performance
            cursor.execute(SQL_CACHE_PERFORMANCE)
            cache_data = dictfetchone(cursor)
            cursor.execute(SQL_INDEX_HIT_RATIO)
            index_hit = dictfetchone(cursor)
            cache_data["index_hit_ratio"] = index_hit.get("index_hit_ratio")

            # Transaction stats
            cursor.execute(SQL_TRANSACTION_STATS)
            tx_stats = dictfetchone(cursor)

            # Lock stats
            cursor.execute(SQL_LOCK_STATS)
            lock_stats = dictfetchone(cursor)

            # Maintenance stats
            cursor.execute(SQL_MAINTENANCE_STATS)
            maint_data = dictfetchone(cursor)
            # Convert Decimal to int for JSON serialization and ratio calculation
            try:
                maint_data["total_dead_tuples"] = int(
                    maint_data.get("total_dead_tuples") or 0
                )
            except (TypeError, ValueError):
                maint_data["total_dead_tuples"] = 0
            try:
                maint_data["total_live_tuples"] = int(
                    maint_data.get("total_live_tuples") or 0
                )
            except (TypeError, ValueError):
                maint_data["total_live_tuples"] = 0
            total_tuples = (
                maint_data["total_live_tuples"] + maint_data["total_dead_tuples"]
            )
            maint_data["dead_tuple_ratio_percent"] = (
                round(100.0 * maint_data["total_dead_tuples"] / total_tuples, 2)
                if total_tuples > 0
                else None
            )

            # Active queries
            cursor.execute(SQL_ACTIVE_QUERIES)
            active_queries_list = dictfetchall(cursor)
            active_queries = {
                "count": len(active_queries_list),
                "longest_duration_seconds": (
                    max(
                        (q.get("duration_seconds", 0) for q in active_queries_list),
                        default=0,
                    )
                ),
                "waiting_on_locks": sum(
                    1 for q in active_queries_list if q.get("wait_event_type") == "Lock"
                ),
                "queries": active_queries_list,
            }

            # Query performance
            cursor.execute(SQL_QUERY_PERFORMANCE)
            query_perf = dictfetchone(cursor)
            cursor.execute(SQL_TEMP_FILES)
            temp_files = dictfetchone(cursor)
            query_perf.update(temp_files)

            # Replication status
            cursor.execute(SQL_REPLICATION_STATUS)
            repl_status = dictfetchone(cursor)
            cursor.execute(SQL_REPLICATION_LAG)
            repl_lag = dictfetchone(cursor)
            repl_status.update(repl_lag)

        response_data = {
            "table_stats": table_stats,
            "connections": conn_data,
            "database_size": db_size,
            "cache_performance": cache_data,
            "transactions": tx_stats,
            "locks": lock_stats,
            "maintenance": maint_data,
            "active_queries": active_queries,
            "query_performance": query_perf,
            "replication": repl_status,
        }

        # Convert any Decimal values to native Python types for JSON serialization
        response_data = convert_decimal_values(response_data)

        return Response(response_data, status=status.HTTP_200_OK)


class QueryViewSet(generics.GenericAPIView):
    # Tightened from IsSupport to IsStaff: this endpoint executes
    # caller-supplied SQL against the read replica. Even with a true
    # SELECT-only DB role, any reader can pull token hashes, password
    # hashes, and PII out of the database, so it must be restricted to
    # staff-level operators rather than the broader is_support role.
    permission_classes = [rf_permissions.IsAuthenticated, permissions.IsStaff]
    serializer_class = QuerySerializer

    @extend_schema(
        summary="Execute read-only SQL query",
        description="Execute a given SQL query against a read-only database replica. This is a powerful tool for diagnostics and reporting, but should be used with caution. Requires staff user permissions.",
        request=QuerySerializer,
        responses={
            200: list[Any],
            400: None,
        },
        examples=[
            OpenApiExample(
                "List all customers",
                summary="Example of a query to retrieve all customers.",
                value={
                    "query": "SELECT uuid, name, country FROM structure_customer LIMIT 10;"
                },
                request_only=True,
            ),
            OpenApiExample(
                "Successful response",
                summary="Example response for a successful query.",
                value=[
                    ["a1b2c3d4-e5f6-a7b8-c9d0-e1f2a3b4c5d6", "Customer A", "US"],
                    ["b2c3d4e5-f6a7-b8c9-d0e1-f2a3b4c5d6a7", "Customer B", "DE"],
                ],
                response_only=True,
                status_codes=[200],
            ),
            OpenApiExample(
                "Error response",
                summary="Example response for a failed query.",
                value={"error": 'syntax error at or near "SELEC"'},
                response_only=True,
                status_codes=[400],
            ),
        ],
    )
    def post(self, request, *args, **kwargs):
        data = []
        serializer = QuerySerializer(data=request_object(request))
        serializer.is_valid(raise_exception=True)
        query = serializer.validated_data["query"]

        if "readonly" not in settings.DATABASES:
            return Response(
                {"error": "Unable to establish database connection"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        logger.info(
            f"User {user.full_name} / {user.uuid} executing query '{query}'",
        )

        try:
            with connections["readonly"].cursor() as cursor:
                cursor.execute(query)
                data = cursor.fetchall()
                return Response(data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class TableGrowthStatsViewSet(APIView):
    """
    API endpoint for monitoring database table growth to detect potential data leaks.

    This endpoint provides historical data about table sizes and growth rates,
    which can help identify bugs that cause unbounded table growth.
    """

    permission_classes = [rf_permissions.IsAuthenticated, permissions.IsSupport]

    def get_permissions(self):
        if self.request.method == "POST":
            return [rf_permissions.IsAuthenticated(), permissions.IsStaff()]
        return super().get_permissions()

    @extend_schema(
        summary="Get table growth statistics",
        description="""Retrieves historical table growth statistics for detecting abnormal patterns.

This endpoint returns:
- **date**: Current date of the statistics
- **weekly_threshold_percent**: Configured alert threshold for weekly growth
- **monthly_threshold_percent**: Configured alert threshold for monthly growth
- **tables**: List of tables with their growth statistics, sorted by growth rate

Each table entry includes:
- Current size and row estimates
- Size and row estimates from 7 days ago
- Size and row estimates from 30 days ago
- Weekly and monthly growth percentages

Use this data to identify tables that may be experiencing abnormal growth,
which could indicate bugs like the version-based get_or_create issue.

Query parameters:
- **table_name** (optional): Filter to a specific table name
- **days** (optional, default 30): Number of days of history to include

Requires support user permissions.""",
        request=None,
        responses={status.HTTP_200_OK: TableGrowthStatsResponseSerializer},
    )
    def get(self, request, *args, **kwargs):
        today = timezone.now().date()
        week_ago = today - timedelta(days=7)
        month_ago = today - timedelta(days=30)

        # Get query parameters
        table_name_filter = request.query_params.get("table_name")

        # Build queryset for current data
        current_qs = DailyTableSizeHistory.objects.filter(date=today)
        if table_name_filter:
            current_qs = current_qs.filter(table_name__icontains=table_name_filter)

        # Build lookup dictionaries
        week_ago_data = {
            entry.table_name: entry
            for entry in DailyTableSizeHistory.objects.filter(date=week_ago)
        }
        month_ago_data = {
            entry.table_name: entry
            for entry in DailyTableSizeHistory.objects.filter(date=month_ago)
        }

        tables = []
        for entry in current_qs:
            table_data: dict[str, Any] = {
                "table_name": entry.table_name,
                "current_total_size": entry.total_size,
                "current_data_size": entry.data_size,
                "current_row_estimate": entry.row_estimate,
                "week_ago_total_size": None,
                "week_ago_row_estimate": None,
                "month_ago_total_size": None,
                "month_ago_row_estimate": None,
                "weekly_growth_percent": None,
                "monthly_growth_percent": None,
                "weekly_row_growth_percent": None,
                "monthly_row_growth_percent": None,
            }

            # Calculate weekly growth
            if entry.table_name in week_ago_data:
                week_entry = week_ago_data[entry.table_name]
                table_data["week_ago_total_size"] = week_entry.total_size
                table_data["week_ago_row_estimate"] = week_entry.row_estimate
                if week_entry.total_size and week_entry.total_size > 0:
                    table_data["weekly_growth_percent"] = round(
                        (entry.total_size - week_entry.total_size)
                        / week_entry.total_size
                        * 100,
                        1,
                    )
                if (
                    week_entry.row_estimate
                    and week_entry.row_estimate > 0
                    and entry.row_estimate
                ):
                    table_data["weekly_row_growth_percent"] = round(
                        (entry.row_estimate - week_entry.row_estimate)
                        / week_entry.row_estimate
                        * 100,
                        1,
                    )

            # Calculate monthly growth
            if entry.table_name in month_ago_data:
                month_entry = month_ago_data[entry.table_name]
                table_data["month_ago_total_size"] = month_entry.total_size
                table_data["month_ago_row_estimate"] = month_entry.row_estimate
                if month_entry.total_size and month_entry.total_size > 0:
                    table_data["monthly_growth_percent"] = round(
                        (entry.total_size - month_entry.total_size)
                        / month_entry.total_size
                        * 100,
                        1,
                    )
                if (
                    month_entry.row_estimate
                    and month_entry.row_estimate > 0
                    and entry.row_estimate
                ):
                    table_data["monthly_row_growth_percent"] = round(
                        (entry.row_estimate - month_entry.row_estimate)
                        / month_entry.row_estimate
                        * 100,
                        1,
                    )

            tables.append(table_data)

        # Sort by growth rate (weekly first, then monthly)
        def growth_sort_key(t):
            weekly = t.get("weekly_growth_percent") or 0
            monthly = t.get("monthly_growth_percent") or 0
            return -(weekly + monthly)

        tables.sort(key=growth_sort_key)

        table_growth_settings = TableGrowthSettings.load()
        weekly_threshold = table_growth_settings.weekly_threshold_percent
        monthly_threshold = table_growth_settings.monthly_threshold_percent

        # Build alerts for tables exceeding thresholds
        alerts = []
        for table in tables:
            weekly_growth = table.get("weekly_growth_percent")
            if weekly_growth is not None and weekly_growth > weekly_threshold:
                alerts.append(
                    {
                        "table_name": table["table_name"],
                        "period": TableGrowthPeriods.WEEKLY,
                        "growth_percent": weekly_growth,
                        "threshold": weekly_threshold,
                    }
                )
            monthly_growth = table.get("monthly_growth_percent")
            if monthly_growth is not None and monthly_growth > monthly_threshold:
                alerts.append(
                    {
                        "table_name": table["table_name"],
                        "period": TableGrowthPeriods.MONTHLY,
                        "growth_percent": monthly_growth,
                        "threshold": monthly_threshold,
                    }
                )

        response_data = {
            "date": today,
            "weekly_threshold_percent": weekly_threshold,
            "monthly_threshold_percent": monthly_threshold,
            "tables": tables,
            "alerts": alerts,
        }

        return Response(response_data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Trigger table size sampling",
        description="Triggers the sample_table_sizes Celery task to collect current table size data. "
        "Requires staff permissions.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: TableGrowthTriggerResponseSerializer},
    )
    def post(self, request, *args, **kwargs):
        sample_table_sizes.delay()
        return Response(
            {"detail": "Table size sampling task has been scheduled."},
            status=status.HTTP_202_ACCEPTED,
        )


def _build_logo_response(
    request, etag: str, content_type: str | None, load_content
) -> HttpResponse:
    """Answer a logo request, calling load_content only when the client's copy is stale."""
    quoted_etag = quote_etag(etag)
    response = get_conditional_response(request, etag=quoted_etag)
    if response is None:
        response = HttpResponse(load_content(), content_type=content_type)
    response.headers["ETag"] = quoted_etag
    response.headers["Cache-Control"] = "no-cache"
    return response


# ty does not treat AsView returned by api_view as a callable.
@extend_schema(exclude=True)  # ty: ignore[invalid-argument-type]
@api_view(["GET"])
@permission_classes((rf_permissions.AllowAny,))
def get_whitelabeling_logo(request, logo_type, default_image=None):
    file_name = None
    language = request.query_params.get("language")

    # Check for language-specific version (only for LOGIN_LOGO)
    if language and logo_type == "LOGIN_LOGO":
        file_name = ImageSettings.load().login_logo_multilingual.get(language)

    # Fallback to default setting
    if not file_name:
        file_name = getattr(config, logo_type, None)

    if file_name:
        if isinstance(default_storage, DatabaseStorage):
            # Every page load revalidates the logos. When the browser sends the ETag
            # it holds, read the hash alone, so a 304 never loads the image; the
            # deferred content is fetched only if the logo changed.
            fields = ["hash", "mime_type"]
            if "HTTP_IF_NONE_MATCH" not in request.META:
                fields.append("content")
            db_file = (
                media_models.File.objects.filter(name=file_name).only(*fields).first()
            )
            if db_file is not None:
                content_type = db_file.mime_type or mimetypes.guess_type(file_name)[0]
                return _build_logo_response(
                    request,
                    db_file.hash,
                    content_type,
                    lambda: bytes(db_file.content),
                )
            logger.error("Custom logo file not found: %s", file_name)
        else:
            try:
                fh = default_storage.open(file_name)
            except FileNotFoundError:
                logger.error("Custom logo file not found: %s", file_name)
            else:
                content_type, _ = mimetypes.guess_type(file_name)
                read_data = fh.read()
                if isinstance(read_data, (bytes, bytearray)):
                    fh.close()
                    content = bytes(read_data)
                    etag = hashlib.sha256(content).hexdigest()
                    return _build_logo_response(
                        request, etag, content_type, lambda: content
                    )
                response = FileResponse(fh, content_type=content_type)
                response.headers["Cache-Control"] = "no-cache"
                return response

    if default_image:
        try:
            content_type, _ = mimetypes.guess_type(default_image)
            with open(default_image, "rb") as f:
                content = f.read()
            etag = hashlib.sha256(content).hexdigest()
            return _build_logo_response(request, etag, content_type, lambda: content)
        except FileNotFoundError:
            logger.error("Default logo file not found: %s", default_image)

    # Return 404 if we couldn't serve either custom or default
    return Response(
        {"error": f"{logo_type} not found"}, status=status.HTTP_404_NOT_FOUND
    )


# Marks a failed fetch in the cache, so that a deployment that cannot reach
# api.github.com does not wait out the connect timeout on every call.
_GITHUB_TAG_FETCH_FAILED = "__failed__"


def get_latest_github_tag(timeout=5):
    """
    Fetch the latest tag from GitHub with caching.
    The outcome, success or failure, is cached for 1 hour to avoid hitting
    GitHub API too frequently.
    """
    if not UpdateCheckSettings.load().check_for_updates:
        # Update checks are disabled (e.g. deployments without egress). Skip the
        # outbound request to api.github.com entirely.
        return None

    cache_key = "waldur_latest_github_tag"
    cached_version = cache.get(cache_key)
    if cached_version == _GITHUB_TAG_FETCH_FAILED:
        return None
    if cached_version:
        return cached_version

    latest_tag = _fetch_latest_github_tag(timeout)
    cache.set(cache_key, latest_tag or _GITHUB_TAG_FETCH_FAILED, timeout=3600)
    return latest_tag


def _fetch_latest_github_tag(timeout):
    try:
        response = requests.get(
            "https://api.github.com/repos/waldur/waldur-docs/git/refs/tags",
            timeout=timeout,
        )
        response.raise_for_status()
    except requests.RequestException as e:
        # External network failures are expected and non-actionable — keep them
        # out of the production error log.
        logger.warning(f"Failed to fetch latest GitHub tag: {str(e)}")
        return None

    try:
        tags = response.json()
    except requests.JSONDecodeError:
        logger.warning("Failed to decode JSON response from GitHub")
        return None

    if not isinstance(tags, list):
        logger.warning("Unexpected JSON response from GitHub: expected a list of tags")
        return None

    # Filter to tags with valid PEP 440 version strings and sort them
    valid_tags = []
    for tag in tags:
        try:
            tag_name = tag["ref"].split("/")[-1]
            tag_version = version.Version(tag_name)
            valid_tags.append((tag_version, tag_name))
        except (TypeError, KeyError, version.InvalidVersion):
            continue

    if not valid_tags:
        logger.warning("No valid version tags found among GitHub tags")
        return None

    valid_tags.sort(key=lambda x: x[0])
    return valid_tags[-1][1]


# ty does not treat AsView returned by api_view as a callable.
@extend_schema(  # ty: ignore[invalid-argument-type]
    summary="Get application version",
    description=(
        "Retrieves the current installed version of the application. "
        "Staff and support users additionally receive the latest available "
        "version from GitHub when update checks are enabled."
    ),
    request=None,
    responses=VersionSerializer,
)
@api_view(["GET"])
@permission_classes((rf_permissions.IsAuthenticated,))
def version_detail(request):
    """Retrieve version of the application"""

    response_data = {
        "version": __version__,
    }

    has_extended_access = (
        request.user.is_staff or request.user.is_support
    ) and check_pat_support_scope(request)
    changelog_enabled = settings.WALDUR_CORE.get("CHANGELOG_ENABLED", True)

    if has_extended_access and changelog_enabled:
        if not core_hooks.populate_changelog_version_fields(
            response_data, __version__, get_latest_github_tag
        ):
            latest_version = get_latest_github_tag()
            if latest_version:
                response_data["latest_version"] = latest_version

    return Response(VersionSerializer(response_data).data)


# Staff and support also get the latest release and the changelog; the version
# itself is for anyone signed in.
version_detail.cls.access_declarations = {"get": [access.authenticated()]}


class ActionMethodMixin:
    """Implements helper methods for viewset when use separate
    nested endpoints for create/edit relations objects.
    Example:

    @decorators.action(detail=True, methods=["get", "post"])
    def offerings(self, request, uuid=None):
        return self.action_list_method("requestedoffering_set")(self, request, uuid)

    offerings_serializer_class = serializers.RequestedOfferingSerializer

    def offering_detail(self, request, uuid=None, obj_uuid=None):
        return self.action_detail_method(
            "requestedoffering_set",
            delete_validators=[],
            update_validators=[
                core_validators.StateValidator(
                    RequestedOfferingStates.REQUESTED
                )
            ],
        )(self, request, uuid, obj_uuid)

    offering_detail_serializer_class = serializers.RequestedOfferingSerializer

    """

    @staticmethod
    def action_list_method(set_name, additional_validators=None, narrow=None):
        """``narrow(view, obj, queryset)``, when given, returns the part of
        the related set the caller may read: the list shows only that."""
        additional_validators = additional_validators or []

        def func(self, request, uuid=None):
            obj = self.get_object()
            method = self.request.method
            parent_obj_name = None

            if method == "POST":
                data = request_object(self.request).copy()
                serializer_class = self.get_serializer_class()
                model = self.get_serializer_class().Meta.model
                parent_model = obj.__class__
                fields = [
                    f
                    for f in model._meta.fields
                    if f.__class__ == ForeignKey and f.related_model == parent_model
                ]

                if fields:
                    parent_obj_name = fields[0].name
                    data[parent_obj_name] = obj.pk

                serializer = serializer_class(
                    context=self.get_serializer_context(), data=data
                )

                if parent_obj_name:
                    serializer.fields[parent_obj_name] = (
                        serializers.PrimaryKeyRelatedField(
                            write_only=True, queryset=parent_model.objects.all()
                        )
                    )

                serializer.is_valid(raise_exception=True)

                for validator in additional_validators:
                    getattr(serializer, validator)(obj)

                serializer.save()

                return Response(
                    serializer.data,
                    status=status.HTTP_201_CREATED,
                )

            queryset = getattr(obj, set_name)
            if hasattr(queryset, "all"):
                queryset = queryset.all()
            if narrow is not None:
                queryset = narrow(self, obj, queryset)
            # Respect ?page / ?page_size when the viewset has a pagination
            # class configured (LinkHeaderPagination by default).
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = self.get_serializer(
                    page,
                    context=self.get_serializer_context(),
                    many=True,
                )
                return self.get_paginated_response(serializer.data)
            return Response(
                self.get_serializer(
                    queryset,
                    context=self.get_serializer_context(),
                    many=True,
                ).data,
                status=status.HTTP_200_OK,
            )

        return func

    @staticmethod
    def action_detail_method(
        set_name, delete_validators=None, update_validators=None, narrow=None
    ):
        """``narrow`` as for ``action_list_method``: an item outside the
        part the caller may read is not found, whatever the method."""
        delete_validators = delete_validators or []
        update_validators = update_validators or []

        def func(self, request, uuid=None, obj_uuid=None):
            method = self.request.method

            try:
                parent = self.get_object()
                queryset = getattr(parent, set_name).all()
                if narrow is not None:
                    queryset = narrow(self, parent, queryset)
                obj = queryset.get(uuid=obj_uuid)

                if method == "DELETE":
                    [validator(obj) for validator in delete_validators]
                    obj.delete()
                    return Response(status=status.HTTP_204_NO_CONTENT)

                if method in ["PUT", "PATCH"]:
                    [validator(obj) for validator in update_validators]

                    serializer = self.get_serializer(
                        obj,
                        context=self.get_serializer_context(),
                        data=self.request.data,
                    )
                    serializer.is_valid(raise_exception=True)
                    serializer.save()
                    return Response(serializer.data, status=status.HTTP_200_OK)

                serializer = self.get_serializer(
                    obj, context=self.get_serializer_context()
                )
                return Response(serializer.data, status=status.HTTP_200_OK)
            except ObjectDoesNotExist:
                return Response(status=status.HTTP_404_NOT_FOUND)

        return func


ORIGINAL_LIST_MODEL_MIXIN_LIST = mixins.ListModelMixin.list


# Mixin to optimize HEAD requests for DRF views bypassing serializer processing
def optimized_head_list(cls, request, *args, **kwargs):
    # HEAD requests are mapped to list by default router
    if request.method != "HEAD":
        return ORIGINAL_LIST_MODEL_MIXIN_LIST(cls, request, *args, **kwargs)
    paginator = cls.pagination_class()
    queryset = cls.filter_queryset(cls.get_queryset())
    paginator.paginate_queryset(queryset, request)
    # Paginator expects serialized data, but we don't need it, thus empty list
    return paginator.get_paginated_response([])


# Monkey-patching DRF ListModelMixin.list to short-circuit HEAD requests.
mixins.ListModelMixin.list = optimized_head_list  # ty: ignore[invalid-assignment]


class PermissionMetadataView(APIView):
    """Provides permission metadata including roles, permissions, and descriptions."""

    permission_classes = []
    authentication_classes = []
    # Static metadata from the code, open on purpose.
    access_declarations = {"get": [access.public()]}

    @extend_schema(
        summary="Get permission metadata",
        description="Retrieves metadata about roles, permissions, and their descriptions. This endpoint is publicly accessible and provides data needed for UI components, such as role selection dropdowns and permission management interfaces.",
        responses={200: PermissionMetadataResponseSerializer},
    )
    def get(self, request):
        return Response(
            {
                "roles": {
                    key: value.value for key, value in RoleEnum._member_map_.items()
                },
                "permissions": {
                    key: value.value
                    for key, value in PermissionEnum._member_map_.items()
                },
                "permission_map": {
                    key: value.value for key, value in CREATE_PERMISSIONS.items()
                },
                "permission_descriptions": PERMISSION_DESCRIPTION,
            }
        )


class EventMetadataView(APIView):
    """Provides event metadata grouped by event categories.

    Deliberately NOT narrowed by waldur_core.logging.availability, unlike
    /api/events/event_groups/. This endpoint is the static enum export, and it
    is unauthenticated: narrowing it would publish which plugins a deployment
    runs to anonymous callers. Discovery UIs should read the events endpoint.
    """

    permission_classes = []
    authentication_classes = []
    # Static metadata from the code, open on purpose.
    access_declarations = {"get": [access.public()]}

    @extend_schema(
        summary="Get event metadata",
        description="Retrieves metadata for all available event types, grouped by categories. This endpoint is publicly accessible and is useful for building UIs for event filtering or webhook configuration.",
        responses={200: EventMetadataResponseSerializer},
    )
    def get(self, request):
        return Response({"event_groups": get_event_groups()})


class FeatureMetadataView(APIView):
    """Provides feature toggle metadata including enums and descriptions."""

    permission_classes = []
    authentication_classes = []
    # Static metadata from the code, open on purpose.
    access_declarations = {"get": [access.public()]}

    @extend_schema(
        summary="Get feature flag metadata",
        description="Retrieves metadata for all available feature flags, including their keys, descriptions, and grouping sections. This endpoint is publicly accessible and helps UIs to dynamically render feature-related settings.",
        responses={200: FeatureMetadataResponseSerializer},
    )
    def get(self, request):
        feature_enums = {}
        for section in FEATURES:
            section_key = section["key"]
            section_enums = {}
            for feature in section["items"]:
                enum_key = feature["key"]
                enum_value = f"{section_key}.{enum_key}"
                section_enums[enum_key] = enum_value
            feature_enums[section_key] = section_enums

        return Response({"features": FEATURES, "feature_enums": feature_enums})


class SettingsMetadataView(APIView):
    """Provides metadata of the settings that can be changed at runtime."""

    permission_classes = []
    authentication_classes = []
    # Static metadata from the code, open on purpose.
    access_declarations = {"get": [access.public()]}

    @extend_schema(
        summary="Get overridable settings metadata",
        description="Retrieves metadata for all settings that can be changed at runtime. This includes setting keys, human-readable descriptions, default values, and types. This endpoint is publicly accessible.",
        responses={200: SettingsMetadataResponseSerializer},
    )
    def get(self, request):
        settings_data = []
        for title, keys in settings.CONSTANCE_CONFIG_FIELDSETS.items():
            section = {"description": title, "items": []}

            for key in keys:
                if key in settings.CONSTANCE_CONFIG:
                    default = settings.CONSTANCE_CONFIG[key][0]
                    description = settings.CONSTANCE_CONFIG[key][1].replace("'", "\\'")
                    formatted_type = get_constance_setting_type(key)

                    item_data = {
                        "key": key,
                        "description": description,
                        "default": default,
                        "type": formatted_type,
                    }

                    choices = None
                    if (
                        hasattr(settings, "CONSTANCE_CONFIG_CHOICES")
                        and key in settings.CONSTANCE_CONFIG_CHOICES
                    ):
                        choices = settings.CONSTANCE_CONFIG_CHOICES[key]
                    elif formatted_type == "country_list_field":
                        # The default is only the shipped subset; expose every
                        # valid country so clients can offer all of them.
                        choices = COUNTRIES

                    if choices:
                        item_data["options"] = [
                            {"value": c[0], "label": c[1]} for c in choices
                        ]

                    section["items"].append(item_data)

            settings_data.append(section)

        return Response({"settings": settings_data})


def _refuse_personal_access_token(request):
    # A token cannot manage tokens: a leaked one could renew itself forever.
    auth = getattr(request, "auth", None)
    if auth and hasattr(auth, "token_hash"):
        raise exceptions.PermissionDenied(
            "PAT management requires session or token authentication."
        )


def _refuse_unverified_minting(request):
    # Minting a personal access token turns a session into a long-lived,
    # passkey-free credential — so under enforcement it is only available to
    # a session that satisfied a passkey.
    if passkey_policy.is_enforced_for(
        request.user
    ) and not passkey_models.is_session_verified(getattr(request, "auth", None)):
        raise exceptions.PermissionDenied(
            _("Creating a personal access token requires a passkey-verified session.")
        )


def _binding_of(entity) -> dict:
    return {
        "content_type_id": ContentType.objects.get_for_model(type(entity)).id,
        "object_id": entity.id,
    }


def _dedicated_template(template_key, target_type):
    """The template and the role its dedicated user gets on a target type."""
    template = pat_templates.get_template(template_key)
    if template is None:
        raise exceptions.ValidationError({"template": "Unknown template."})
    role_for = template.dedicated_user_role.get(target_type)
    if role_for is None:
        raise exceptions.ValidationError(
            {"target_type": "No dedicated user for this type of target."}
        )
    return template, role_for


def _dedicated_targets(template, target_type, uuids):
    """The template's targets with these UUIDs, in the order given."""
    found = {
        target.uuid.hex: target
        for target in template.binding_targets[target_type]().filter(uuid__in=uuids)
    }
    unknown = [uuid for uuid in uuids if uuid not in found]
    if unknown:
        raise exceptions.ValidationError(
            {"target_uuids": f"Unknown targets: {', '.join(unknown)}."}
        )
    return [found[uuid] for uuid in uuids]


def _grant_dedicated_target(template, role, user, target, features, granted_by):
    """Give a dedicated user the template's role on ``target``, and return the
    bindings its token gets there.

    The role is whatever this deployment made of it: refuse rather than hand
    out a token that would not work, or would lack a feature it carries.
    """
    if not target.has_user(user, role):
        target.add_user(
            user,
            role,
            created_by=granted_by,
            reason=f"Dedicated {template.name} user",
        )
    (eligible,) = [
        t
        for t in pat_templates.get_targets(template, user, uuid=target.uuid.hex)
        if not t.staff_access
    ] or [None]
    target_name = getattr(target, "name", target.uuid.hex)
    if eligible is None:
        raise exceptions.ValidationError(
            f"The role given to a dedicated user does not grant what this "
            f"template needs on {target_name}."
        )
    missing = set(features) - set(eligible.features)
    if missing:
        raise exceptions.ValidationError(
            {
                "features": f"Not granted by the dedicated user's role on "
                f"{target_name}: " + ", ".join(sorted(missing))
            }
        )
    return [_binding_of(binding) for binding in eligible.bindings]


def rotate_personal_access_token(request, old_pat, response_serializer=None):
    """Revoke ``old_pat`` and issue its successor, for the same owner, with
    the same scopes, bindings, networks and expiry.

    The owner is the caller for their own token, and a service account when
    staff rotate its token. A rotation mints a new token, so it is guarded as
    a create is: the owner needs the right to have tokens, or a user without
    tokens could renew one that comes alive when PAT_ENABLED is next turned
    on, and the caller re-authenticates. guarded() runs the body in a
    transaction that uses up the grant.
    """
    owner = old_pat.user
    if not can_use_personal_access_tokens(owner):
        raise ValidationError("You are not allowed to create personal access tokens.")

    with reauthentication.guarded(
        request,
        ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN,
        waive_without_methods=reauthentication.may_waive_token(old_pat.scopes),
    ):
        locked = models.PersonalAccessToken.objects.select_for_update().get(
            pk=old_pat.pk
        )
        if not locked.is_active:
            raise ValidationError("Cannot rotate an inactive token.")

        full_token, prefix, token_hash = models.PersonalAccessToken.generate_token(
            locked.expires_at
        )
        new_pat = models.PersonalAccessToken.objects.create(
            user=owner,
            name=locked.name,
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=locked.scopes,
            allowed_scopes=locked.allowed_scopes,
            allowed_networks=locked.allowed_networks,
            expires_at=locked.expires_at,
        )
        locked.is_active = False
        locked.save(update_fields=["is_active"])

    # pat.name is user-controlled and emit() runs .format() over the template,
    # so it goes through a placeholder, not the template body.
    if owner.pk == request.user.pk:
        event_logger.emit(
            "Personal access token {pat_name} has been rotated for user "
            "{affected_user_username}.",
            event_type=EventType.PAT_ROTATED,
            event_context={"affected_user": owner, "pat_name": new_pat.name},
            scopes=[owner],
        )
    else:
        event_logger.emit(
            "Personal access token {pat_name} has been rotated for user "
            "{affected_user_username} by {creator_username}.",
            event_type=EventType.PAT_ROTATED,
            event_context={
                "affected_user": owner,
                "pat_name": new_pat.name,
                "creator_username": request.user.username,
            },
            scopes=[owner, request.user],
        )

    data = {
        "uuid": new_pat.uuid,
        "name": new_pat.name,
        "token": full_token,
        "scopes": new_pat.scopes,
        "allowed_scopes": _serialize_allowed_scopes(new_pat.allowed_scopes),
        "allowed_networks": new_pat.allowed_networks,
        "expires_at": new_pat.expires_at,
        "created": new_pat.created,
        "user_uuid": owner.uuid,
        "username": owner.username,
    }
    serializer_class = response_serializer or PersonalAccessTokenCreatedSerializer
    response = Response(serializer_class(data).data, status=status.HTTP_201_CREATED)
    response["Cache-Control"] = "no-store"
    return response


class PersonalAccessTokenViewSet(ActionsViewSet):
    """Manage personal access tokens for programmatic API access."""

    # Declared so the model stays introspectable; get_queryset() narrows it.
    queryset = models.PersonalAccessToken.objects.all()
    serializer_class = PersonalAccessTokenSerializer
    create_serializer_class = PersonalAccessTokenCreateSerializer
    lookup_field = "uuid"
    disabled_actions = ["update", "partial_update"]

    # Every token action looks its token up among the caller's own (see
    # get_queryset); initial() refuses the writes to a personal access token
    # and, under passkey enforcement, the minting ones to an unverified
    # session; PersonalAccessTokenCreateSerializer checks what a new token may
    # carry. Change them together.
    access_declarations = {
        "create": [
            access.owned(
                "A token for the caller, who must be allowed personal access "
                "tokens. Only staff may give it STAFF.ACCESS, and only staff "
                "or support SUPPORT.ACCESS; unless the caller is staff, each "
                "entity it is bound to needs one of its permissions held there "
                "or on an entity above it. Not with a personal access token, "
                "and for staff and support under passkey enforcement only from "
                "a passkey-verified session."
            )
        ],
        "destroy": [
            access.owned("The caller's own token; not with a personal access token.")
        ],
        "rotate": [
            access.owned(
                "The caller's own token; not with a personal access token, "
                "and for staff and support under passkey enforcement only from "
                "a passkey-verified session."
            )
        ],
        "set_network_acl": [
            access.owned(
                "The caller's own token; not with a personal access token. "
                "Narrowing its networks needs nothing more. Widening them, "
                "clearing the list included, needs a re-authentication grant "
                "and is refused to impersonating staff and other delegated "
                "credentials."
            )
        ],
        "available_scopes": [
            access.owned(
                "The permissions the caller's own roles let them give a token; "
                "every one for staff."
            )
        ],
        "available_binding_targets": [
            access.owned(
                "The entity types where the caller's own roles grant each "
                "permission; every type for staff."
            )
        ],
        "agent_user": [
            access.custom(
                "Staff only, from a re-authenticated session (passkey-verified "
                "under enforcement); not with a personal access token. Creates "
                "a user with the template's role on the target and a token for "
                "it restricted to the target."
            )
        ],
        "available_binding_entities": [
            access.owned(
                "Entities the caller can restrict a token to: those below an "
                "entity the caller's own roles are on; any entity for staff "
                "and holders of a site-wide grant. Not with a personal access "
                "token."
            )
        ],
        "templates": [
            access.owned(
                "Token templates the caller can bind somewhere a token from "
                "them works: where the caller's own roles, or site-wide grants, "
                "hold every scope the template requires. Not with a personal "
                "access token."
            )
        ],
        "template_targets": [
            access.owned(
                "The entities where the caller's own roles, or site-wide "
                "grants, hold every scope the template requires. Not with a "
                "personal access token."
            )
        ],
    }

    @access.shows("The caller's own personal access tokens.")
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return models.PersonalAccessToken.objects.none()
        return models.PersonalAccessToken.objects.filter(user=self.request.user)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Block PAT-via-PAT for management endpoints
        # Templates only help to create one, and listing their targets
        # would show a bound token entities outside its binding.
        if self.action in (
            "create",
            "destroy",
            "rotate",
            "set_network_acl",
            "templates",
            "template_targets",
            "available_binding_entities",
            "agent_user",
        ):
            _refuse_personal_access_token(request)
        # Reading and revoking stay open to an unverified session: neither
        # creates access, and locking revocation behind the factor would
        # strand a user who has lost their authenticator.
        if self.action in ("create", "rotate", "agent_user"):
            _refuse_unverified_minting(request)

    @extend_schema(
        summary="Create a personal access token",
        request=PersonalAccessTokenCreateSerializer,
        responses={
            201: PersonalAccessTokenCreatedSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with reauthentication.guarded(
            request,
            ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN,
            waive_without_methods=reauthentication.may_waive_token(
                serializer.validated_data.get("scopes")
            ),
        ):
            pat = serializer.save()

        # pat.name is user-controlled and emit() runs .format() over the
        # template, so it is passed as a context value rather than inlined —
        # a name with braces would otherwise raise inside emit and turn a
        # succeeded create into a 500.
        event_logger.emit(
            "Personal access token {pat_name} has been created for user "
            "{affected_user_username}.",
            event_type=EventType.PAT_CREATED,
            event_context={"affected_user": request.user, "pat_name": pat.name},
            scopes=[request.user],
        )

        response_data = PersonalAccessTokenCreatedSerializer(
            {
                "uuid": pat.uuid,
                "name": pat.name,
                "token": pat._plaintext_token,
                "scopes": pat.scopes,
                "allowed_scopes": _serialize_allowed_scopes(pat.allowed_scopes),
                "allowed_networks": pat.allowed_networks,
                "expires_at": pat.expires_at,
                "created": pat.created,
            }
        ).data

        response = Response(response_data, status=status.HTTP_201_CREATED)
        response["Cache-Control"] = "no-store"
        return response

    @extend_schema(
        summary="Revoke a personal access token",
        responses={204: None},
    )
    def destroy(self, request, *args, **kwargs):
        pat = self.get_object()
        pat.is_active = False
        pat.save(update_fields=["is_active"])

        # See the create emitter: name is user-controlled and emit() formats
        # the template, so it goes through a placeholder, not the template body.
        event_logger.emit(
            "Personal access token {pat_name} has been revoked for user "
            "{affected_user_username}.",
            event_type=EventType.PAT_REVOKED,
            event_context={"affected_user": request.user, "pat_name": pat.name},
            scopes=[request.user],
        )

        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Rotate a personal access token",
        request=None,
        responses={
            201: PersonalAccessTokenCreatedSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    @action(detail=True, methods=["post"])
    def rotate(self, request, uuid=None):
        """Atomically revoke the old token and create a new one with the same scopes and bindings."""
        return rotate_personal_access_token(request, self.get_object())

    @staticmethod
    def _lock_for_network_acl(pat):
        # Same lock rotate takes. Without it a concurrent rotate can copy the
        # pre-edit ACL onto the new token while the user believes they
        # tightened it. Serialised, the loser either reads the fresh ACL or
        # fails cleanly on a token that is no longer active.
        locked = models.PersonalAccessToken.objects.select_for_update().get(pk=pat.pk)
        if not locked.is_active:
            raise ValidationError("Cannot change the network ACL of an inactive token.")
        return locked

    @staticmethod
    def _save_network_acl(locked, new_networks):
        locked.allowed_networks = new_networks
        locked.save(update_fields=["allowed_networks"])

    @extend_schema(
        summary="Replace the network ACL of a personal access token",
        request=PersonalAccessTokenNetworkAclSerializer,
        responses={
            200: PersonalAccessTokenSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    @action(detail=True, methods=["post"])
    def set_network_acl(self, request, uuid=None):
        """Replace the token's source-network allowlist.

        Narrowing the list needs nothing more: every new network lies inside
        a current one of the same address family, or the token was
        unrestricted, or the list is unchanged. Anything else lets the token
        work from an address it could not before, and needs a
        re-authentication grant, as creating a token does. That includes an
        empty list, which means from anywhere.

        A dedicated action rather than PATCH: update/partial_update stay
        disabled on this viewset, and the change gets its own audit event.
        """
        pat = self.get_object()
        serializer = PersonalAccessTokenNetworkAclSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_networks = serializer.validated_data["allowed_networks"]

        # Whether the change widens is decided against the locked row, not the
        # copy get_object() loaded: the list may have been narrowed since, and
        # a change that only narrows the old list can widen the current one.
        with transaction.atomic():
            locked = self._lock_for_network_acl(pat)
            old_networks = list(locked.allowed_networks or [])
            widens = network_acl_widens(old_networks, new_networks)
            if not widens:
                self._save_network_acl(locked, new_networks)

        if widens:
            # guarded() must open the outermost transaction: it records a
            # refusal after leaving its own, and an enclosing one would roll
            # that record back with the 401. So the row is locked again in it,
            # and read again for the audit event. With a grant any list may be
            # set, so what the row holds by then needs no second look.
            with reauthentication.guarded(
                request, ReauthenticationAction.WIDEN_PERSONAL_ACCESS_TOKEN_NETWORKS
            ):
                locked = self._lock_for_network_acl(pat)
                old_networks = list(locked.allowed_networks or [])
                self._save_network_acl(locked, new_networks)

        pat = locked

        # See the create emitter: name is user-controlled and emit() formats
        # the template, so it goes through a placeholder, not the template body.
        event_logger.emit(
            "Network ACL of personal access token {pat_name} has been updated "
            "for user {affected_user_username}.",
            event_type=EventType.PAT_NETWORK_ACL_UPDATED,
            event_context={
                "affected_user": request.user,
                "pat_uuid": pat.uuid.hex,
                "pat_name": pat.name,
                "old_allowed_networks": old_networks,
                "new_allowed_networks": new_networks,
            },
            scopes=[request.user],
        )

        return Response(PersonalAccessTokenSerializer(pat).data)

    @extend_schema(
        summary="List available scopes for PAT creation",
        responses={200: AvailableScopeSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def available_scopes(self, request):
        """Return permissions the current user can delegate to a PAT.

        Staff users can delegate any permission (they bypass UserRole checks).
        For other users only the permissions granted by their active roles are
        offered, plus SUPPORT.ACCESS for support users — mirroring what the
        create serializer would accept.
        """
        user = request.user
        if user.is_staff:
            allowed = {perm.value for perm in PermissionEnum}
        else:
            allowed = set(
                UserRole.objects.filter(user=user, is_active=True)
                .values_list("role__permissions__permission", flat=True)
                .distinct()
            )
            allowed.discard(None)
            allowed.discard("")
            # Global scopes are gated on user flags, not roles.
            allowed.discard(PermissionEnum.STAFF_ACCESS.value)
            allowed.discard(PermissionEnum.SUPPORT_ACCESS.value)
            if user.is_support:
                allowed.add(PermissionEnum.SUPPORT_ACCESS.value)
        result = [
            {"permission": perm.value, "description": perm.value}
            for perm in PermissionEnum
            if perm.value in allowed
        ]
        return Response(AvailableScopeSerializer(result, many=True).data)

    @extend_schema(
        summary="List entity types the caller can bind each permission to",
        responses={200: AvailableBindingTargetSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def available_binding_targets(self, request):
        """For each permission, which scope types the caller could bind a PAT to.

        Drives the create-PAT frontend's type picker. For staff users every
        type is offered for every permission (they bypass UserRole checks).
        For other users, the type a role granting the permission is held on
        and the types below it (an organization's projects, offerings and
        resources, say), as the create serializer accepts a binding below the
        role; every type for a permission held site-wide.
        """
        user = request.user
        perm_to_types: dict[str, set[str]] = defaultdict(set)
        if user.is_staff:
            type_keys = set(BINDABLE_TYPE_MAP)
            for perm in PermissionEnum:
                if perm in (PermissionEnum.STAFF_ACCESS, PermissionEnum.SUPPORT_ACCESS):
                    continue
                perm_to_types[perm.value] = set(type_keys)
        else:
            rows = (
                UserRole.objects.filter(user=user, is_active=True)
                .values_list(
                    "content_type__app_label",
                    "content_type__model",
                    "role__permissions__permission",
                )
                .distinct()
            )
            for app_label, model_name, perm_value in rows:
                if not perm_value:
                    continue
                type_key = TYPE_KEY_BY_CT.get((app_label, model_name))
                if type_key == "global":
                    perm_to_types[perm_value] |= set(BINDABLE_TYPE_MAP)
                elif type_key in BINDABLE_TYPE_MAP:
                    perm_to_types[perm_value] |= binding_entities.descendant_types(
                        type_key
                    )
            for perm in (PermissionEnum.STAFF_ACCESS, PermissionEnum.SUPPORT_ACCESS):
                perm_to_types.pop(perm.value, None)

        result = [
            {"permission": perm, "types": sorted(types)}
            for perm, types in sorted(perm_to_types.items())
        ]
        return Response(AvailableBindingTargetSerializer(result, many=True).data)

    @extend_schema(
        summary="List entities the caller can restrict a token to",
        parameters=[
            OpenApiParameter(
                "type",
                str,
                required=True,
                enum=sorted(BINDABLE_TYPE_MAP),
                description="Entity type.",
            ),
            OpenApiParameter("query", str, description="Part of the name to match."),
        ],
        responses={200: BindableEntitySerializer(many=True)},
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def available_binding_entities(self, request):
        """The first matches, for a search-as-you-type picker: entities the
        create endpoint would accept as a binding, before the token's
        permissions are known."""
        type_key = request.query_params.get("type", "")
        if type_key not in BINDABLE_TYPE_MAP:
            raise exceptions.ValidationError({"type": f"Unknown type {type_key!r}."})
        entities = binding_entities.bindable_entities(
            request.user, type_key, request.query_params.get("query", "")
        )
        return Response(BindableEntitySerializer(entities, many=True).data)

    @extend_schema(
        summary="Create a dedicated user and its token for a template target",
        request=DedicatedUserTokenCreateSerializer,
        responses={
            201: DedicatedUserTokenCreatedSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    @action(detail=False, methods=["post"])
    def agent_user(self, request):
        """Staff: create a user that only holds the template's role on the
        target (an offering's manager, for a site agent), and a token for it
        with the template's scopes, restricted to the target.

        Unlike a staff user's own token, which works there only with
        STAFF.ACCESS and then reaches everything, this one reaches the target
        alone. The user has no usable password; it exists for the token.
        """
        if not has_staff_access(request):
            raise exceptions.PermissionDenied()
        serializer = DedicatedUserTokenCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        template, role_for = _dedicated_template(data["template"], data["target_type"])
        targets = _dedicated_targets(
            template, data["target_type"], data["target_uuids"]
        )
        unknown = set(data["features"]) - {f.key for f in template.optional_features}
        if unknown:
            raise exceptions.ValidationError(
                {"features": f"Unknown features: {', '.join(sorted(unknown))}."}
            )
        username = data.get("username") or pat_templates.dedicated_username(
            template, targets[0]
        )

        with (
            reauthentication.guarded(
                request,
                ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN,
                waive_without_methods=True,
            ),
            transaction.atomic(),
        ):
            # Cut to the columns' own lengths: several long target names
            # joined would otherwise fail the insert.
            user = models.User(
                username=username,
                first_name=template.name[
                    : cast(
                        CharField, models.User._meta.get_field("first_name")
                    ).max_length
                ],
                last_name=", ".join(getattr(target, "name", "") for target in targets)[
                    : cast(
                        CharField, models.User._meta.get_field("last_name")
                    ).max_length
                ],
                registration_method="dedicated_token_user",
                can_use_personal_access_tokens=True,
                is_service_account=True,
            )
            # Before the first save, so the audit log does not record a
            # password change for an account that never had one.
            user.set_unusable_password()
            user.save()
            role = role_for()
            # Every target, or none: a failure rolls the user back.
            allowed_scopes = [
                binding
                for target in targets
                for binding in _grant_dedicated_target(
                    template, role, user, target, data["features"], request.user
                )
            ]
            scopes = [scope.value for scope in template.required_scopes] + [
                scope.value
                for feature in template.optional_features
                if feature.key in data["features"]
                for scope in feature.scopes
            ]
            full_token, prefix, token_hash = models.PersonalAccessToken.generate_token(
                data["expires_at"]
            )
            pat = models.PersonalAccessToken.objects.create(
                user=user,
                name=data["name"],
                token_prefix=prefix,
                token_hash=token_hash,
                scopes=scopes,
                allowed_scopes=allowed_scopes,
                allowed_networks=data["allowed_networks"],
                expires_at=data["expires_at"],
            )

        for target in targets:
            event_logger.emit(
                "Service account {affected_user_username} has been created by "
                "{creator_username} for {template_name} on {target_name}.",
                event_type=EventType.DEDICATED_USER_CREATED,
                event_context={
                    "affected_user": user,
                    "creator_username": request.user.username,
                    "template_name": template.name,
                    "target_name": getattr(target, "name", ""),
                    "target_type": data["target_type"],
                    "target_uuid": target.uuid.hex,
                },
                scopes=[user, request.user],
            )
        event_logger.emit(
            "Personal access token {pat_name} has been created for user "
            "{affected_user_username} by {creator_username}.",
            event_type=EventType.PAT_CREATED,
            event_context={
                "affected_user": user,
                "pat_name": pat.name,
                "creator_username": request.user.username,
            },
            scopes=[user, request.user],
        )
        response = Response(
            DedicatedUserTokenCreatedSerializer(
                {
                    "uuid": pat.uuid,
                    "name": pat.name,
                    "token": full_token,
                    "scopes": pat.scopes,
                    "allowed_scopes": _serialize_allowed_scopes(pat.allowed_scopes),
                    "allowed_networks": pat.allowed_networks,
                    "expires_at": pat.expires_at,
                    "created": pat.created,
                    "user_uuid": user.uuid,
                    "username": user.username,
                }
            ).data,
            status=status.HTTP_201_CREATED,
        )
        response["Cache-Control"] = "no-store"
        return response

    def _can_create_tokens(self, user) -> bool:
        return can_use_personal_access_tokens(user)

    @extend_schema(
        summary="List token templates the caller can use",
        responses={200: PatTemplateSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def templates(self, request):
        """Suggested scopes for known integrations, such as the site agent.

        A template is listed only when the caller can bind a token from it to
        an entity where it would work. A token is still created with explicit
        scopes; a template grants nothing by itself.
        """
        max_days = PatSettings.load().max_lifetime_days
        result = [
            {
                "key": template.key,
                "name": template.name,
                "description": template.description,
                "required_scopes": [s.value for s in template.required_scopes],
                "optional_features": [
                    {
                        "key": feature.key,
                        "name": feature.name,
                        "description": feature.description,
                        "scopes": [s.value for s in feature.scopes],
                    }
                    for feature in template.optional_features
                ],
                "binding_types": template.binding_types,
                "default_lifetime_days": min(template.default_lifetime_days, max_days),
                "dedicated_user_types": sorted(template.dedicated_user_role),
            }
            for template in pat_templates.get_templates()
            if self._can_create_tokens(request.user)
            and pat_templates.has_targets(template, request.user)
        ]
        return Response(PatTemplateSerializer(result, many=True).data)

    @extend_schema(
        summary="List the entities a template's token can be bound to",
        parameters=[
            OpenApiParameter(
                "template",
                str,
                required=True,
                description="Key of the template.",
            ),
            OpenApiParameter(
                "name", str, description="Part of the entity's name to match."
            ),
            OpenApiParameter(
                "uuid",
                OpenApiTypes.UUID,
                description="Only the entity with this UUID, of any type.",
            ),
        ],
        responses={200: PatTemplateTargetSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def template_targets(self, request):
        """Entities where the caller holds every scope the template requires,
        with the optional features they can add on each."""
        key = request.query_params.get("template", "")
        template = pat_templates.get_template(key)
        if template is None:
            raise exceptions.ValidationError({"template": f"Unknown template {key!r}."})
        target_uuid = request.query_params.get("uuid", "")
        if target_uuid:
            try:
                target_uuid = UUID(target_uuid).hex
            except ValueError:
                raise exceptions.ValidationError({"uuid": "Not a valid UUID."})
        if not self._can_create_tokens(request.user):
            targets = []
        else:
            targets = pat_templates.get_targets(
                template,
                request.user,
                request.query_params.get("name", ""),
                target_uuid,
            )
        # Staff are shown the username a dedicated user would get.
        target_context = {
            "dedicated_username": (
                (lambda target: pat_templates.dedicated_username(template, target))
                if request.user.is_staff
                else None
            )
        }
        page = self.paginate_queryset(targets)
        if page is not None:
            return self.get_paginated_response(
                PatTemplateTargetSerializer(
                    page, many=True, context=target_context
                ).data
            )
        return Response(
            PatTemplateTargetSerializer(targets, many=True, context=target_context).data
        )


class ServiceAccountTokenViewSet(ActionsViewSet):
    """Staff: the personal access tokens of service accounts, such as the
    dedicated users created for site agents.

    Those tokens belong to the service account, so they are not among the
    caller's own personal access tokens; this is where staff list, rotate and
    revoke them.
    """

    queryset = models.PersonalAccessToken.objects.filter(
        user__is_service_account=True
    ).select_related("user")
    serializer_class = ServiceAccountTokenSerializer
    filterset_class = core_filters.ServiceAccountTokenFilter
    lookup_field = "uuid"
    permission_classes = [rf_permissions.IsAuthenticated, permissions.IsStaff]
    disabled_actions = ["create", "update", "partial_update"]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Only from staff's own sign-in: a personal access token, an OIDC
        # access token of another client, or impersonation could otherwise
        # take an agent offline or take over its token.
        if self.action in (
            "destroy",
            "rotate",
            "add_target",
            "remove_target",
        ) and is_delegated(request):
            raise exceptions.PermissionDenied(
                "Managing service-account tokens requires your own sign-in."
            )
        # Adding a target widens what the token reaches, as minting one does.
        if self.action in ("rotate", "add_target"):
            _refuse_unverified_minting(request)

    @extend_schema(summary="Revoke a service account's token", responses={204: None})
    def destroy(self, request, *args, **kwargs):
        pat = self.get_object()
        with transaction.atomic():
            locked = models.PersonalAccessToken.objects.select_for_update().get(
                pk=pat.pk
            )
            if not locked.is_active:
                return Response(status=status.HTTP_204_NO_CONTENT)
            locked.is_active = False
            locked.save(update_fields=["is_active"])

        event_logger.emit(
            "Personal access token {pat_name} has been revoked for user "
            "{affected_user_username} by {creator_username}.",
            event_type=EventType.PAT_REVOKED,
            event_context={
                "affected_user": pat.user,
                "pat_name": pat.name,
                "creator_username": request.user.username,
            },
            scopes=[pat.user, request.user],
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Rotate a service account's token",
        request=None,
        responses={
            201: DedicatedUserTokenCreatedSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    @action(detail=True, methods=["post"])
    def rotate(self, request, uuid=None):
        """Revoke the token and issue a new one for the same service account,
        with the same scopes, bindings, networks and expiry."""
        return rotate_personal_access_token(
            request,
            self.get_object(),
            response_serializer=DedicatedUserTokenCreatedSerializer,
        )

    def _locked_target_change(self, request, adding: bool):
        """The token (locked), its template, the role and the target named in
        the request.

        Adding needs a target the template can be bound to now. Removing only
        narrows the token, so it also finds a target that no longer qualifies,
        such as an archived offering, as long as the token is bound to it.
        """
        serializer = DedicatedUserTargetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        template, role_for = _dedicated_template(data["template"], data["target_type"])
        target_uuid = data["target_uuid"].hex
        if adding:
            (target,) = _dedicated_targets(template, data["target_type"], [target_uuid])
        else:
            model = apps.get_model(*BINDABLE_TYPE_MAP[data["target_type"]])
            target = model.objects.filter(uuid=target_uuid).first()
            if target is None:
                raise exceptions.ValidationError({"target_uuid": "Unknown target."})
        # One change to a user's roles and bindings at a time: a concurrent
        # add on another token must not miss a role this removal takes. The
        # user row first, then the token, as deactivation locks them.
        # all_objects: a deactivated account is still locked, then refused.
        unlocked = self.get_object()
        user = models.User.all_objects.select_for_update().get(pk=unlocked.user_id)
        pat = models.PersonalAccessToken.objects.select_for_update().get(pk=unlocked.pk)
        if not pat.is_active:
            raise ValidationError("The token is revoked.")
        if adding and not user.is_active:
            raise ValidationError("The service account is deactivated.")
        required = {scope.value for scope in template.required_scopes}
        if not required <= set(pat.scopes):
            raise ValidationError("The token was not made from this template.")
        return pat, template, role_for(), target, data

    def _emit_bindings_updated(self, request, pat, verb, target, data):
        event_logger.emit(
            "Personal access token {pat_name} of user {affected_user_username} "
            "has been {binding_change} {target_name} by {creator_username}.",
            event_type=EventType.PAT_BINDINGS_UPDATED,
            event_context={
                "affected_user": pat.user,
                "pat_name": pat.name,
                "binding_change": verb,
                "target_name": getattr(target, "name", ""),
                "target_type": data["target_type"],
                "target_uuid": target.uuid.hex,
                "creator_username": request.user.username,
            },
            scopes=[pat.user, request.user],
        )

    def _response(self, pat):
        return Response(ServiceAccountTokenSerializer(pat).data)

    @extend_schema(
        summary="Let a service account's token serve another target",
        request=DedicatedUserTargetSerializer,
        responses={
            200: ServiceAccountTokenSerializer,
            **reauthentication.CHALLENGE_RESPONSES,
        },
        parameters=[reauthentication.GRANT_PARAMETER],
    )
    @action(detail=True, methods=["post"])
    def add_target(self, request, uuid=None):
        """Give the service account the template's role on the target (an
        offering's manager, for a site agent) and bind its token there too.
        The secret does not change. The template's required scopes, and those
        of every optional feature the token carries, must be granted there; it
        widens the token, so it needs re-authentication."""
        with (
            reauthentication.guarded(
                request,
                ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN,
                waive_without_methods=reauthentication.may_waive_token(
                    self.get_object().scopes
                ),
            ),
            transaction.atomic(),
        ):
            pat, template, role, target, data = self._locked_target_change(
                request, adding=True
            )
            features = [
                feature.key
                for feature in template.optional_features
                if {scope.value for scope in feature.scopes} <= set(pat.scopes)
            ]
            bindings = _grant_dedicated_target(
                template, role, pat.user, target, features, request.user
            )
            added = [b for b in bindings if b not in pat.allowed_scopes]
            if not added:
                return self._response(pat)
            pat.allowed_scopes = [*pat.allowed_scopes, *added]
            pat.save(update_fields=["allowed_scopes"])

        self._emit_bindings_updated(request, pat, "bound to", target, data)
        return self._response(pat)

    @extend_schema(
        summary="Stop a service account's token serving a target",
        request=DedicatedUserTargetSerializer,
        responses={200: ServiceAccountTokenSerializer},
    )
    @action(detail=True, methods=["post"])
    def remove_target(self, request, uuid=None):
        """Unbind the token from the target, and take the template's role
        there from the service account unless another of its active tokens is
        still bound there. The last binding cannot be removed: a token with
        none is unrestricted."""
        with transaction.atomic():
            pat, _template, role, target, data = self._locked_target_change(
                request, adding=False
            )
            binding = _binding_of(target)
            if binding not in pat.allowed_scopes:
                raise ValidationError("The token is not bound to this target.")
            remaining = [b for b in pat.allowed_scopes if b != binding]
            if not remaining:
                raise ValidationError(
                    "This is the token's only target. Revoke the token instead: "
                    "without a target it would be unrestricted."
                )
            pat.allowed_scopes = remaining
            pat.save(update_fields=["allowed_scopes"])
            still_bound = (
                models.PersonalAccessToken.objects.filter(
                    user=pat.user,
                    is_active=True,
                    allowed_scopes__contains=[binding],
                )
                .exclude(pk=pat.pk)
                .exists()
            )
            if not still_bound and target.has_user(pat.user, role):
                target.remove_user(pat.user, role, removed_by=request.user)

        self._emit_bindings_updated(request, pat, "unbound from", target, data)
        return self._response(pat)
