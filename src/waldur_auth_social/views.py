import base64
import hashlib
import logging
import secrets
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.shortcuts import redirect
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    NotFound,
    ParseError,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.reverse import reverse

from waldur_auth_social.claim_mapping import (
    generate_default_mapping,
    get_suggested_scopes,
    get_waldur_field_suggestions,
)
from waldur_auth_social.exceptions import OAuthException
from waldur_auth_social.id_token import validate_id_token
from waldur_auth_social.settings_groups import ProviderTokenSettings, SignInSettings
from waldur_auth_social.utils import (
    CIVIL_NUMBER_UNRESOLVED_MESSAGE,
    create_or_update_bridge_user,
    create_or_update_oauth_user,
    find_bridge_user,
    get_identity_bridge_stats,
    pull_remote_eduteams_user,
    remove_user_from_isd,
    validate_and_get_redirect_url,
)
from waldur_core.core import access
from waldur_core.core import permissions as core_permissions
from waldur_core.core.authentication import refresh_token, set_authentication_method
from waldur_core.core.enums import LOGIN_PROVIDERS, LoginFailureCode
from waldur_core.core.models import TokenExchangeCode, User
from waldur_core.core.permissions import PATScopeAwareIsAdminUser, has_staff_access
from waldur_core.core.serializers import EmptySerializer
from waldur_core.core.settings_groups import IdentityBridgeSettings
from waldur_core.core.user_attributes import get_federated_identity_sync_allowed_fields
from waldur_core.core.views import login_failed
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure.serializers import IdentityBridgeStatsSerializer

from . import discovery, models, oauth_tokens
from .serializers import (
    AuthSerializer,
    DiscoverMetadataRequestSerializer,
    DiscoverMetadataResponseSerializer,
    IdentityBridgeAllowedFieldsSerializer,
    IdentityBridgeRemoveResultSerializer,
    IdentityBridgeRemoveSerializer,
    IdentityBridgeRequestSerializer,
    IdentityBridgeResultSerializer,
    IdentityProviderSerializer,
    RemoteEduteamsRequestSerializer,
    RemoteEduteamsUUIDSerializer,
)

logger = logging.getLogger(__name__)

# The identity provider's token endpoint, while the user waits to sign in.
TOKEN_REQUEST_TIMEOUT = 15


OIDC_STATE_KEY = "oidc_state"

INVALID_STATE_MESSAGE = (
    "This sign-in has expired or was already used. Please sign in again."
)

MAX_FAILURE_REASON_LENGTH = 200

# The longest access token handed to the frontend, which sends it back in the
# Authorization header: gunicorn refuses a header field over 8190 bytes, and
# nginx reads one into an 8 KB buffer.
MAX_ACCESS_TOKEN_LENGTH = 8000

OIDC_CODE_VERIFIER_KEY = "oidc_code_verifier"

OIDC_REFERRER_KEY = "oidc_referrer"

OIDC_RETURN_URL_KEY = "oidc_return_url"


# The eduTEAMS and Identity Bridge views check the caller in the method body,
# and answer 403 with a message of their own. The Identity Bridge writes also
# require a non-staff caller to manage the ISD named, so this does not fit them.
# None of them narrows `is_identity_manager` by a personal access token's scopes,
# the writes included.
STAFF_OR_IDENTITY_MANAGER = access.any_of(
    access.staff(),
    access.custom(
        "An identity manager (`is_identity_manager`), with a personal access "
        "token of any scopes: a token narrows only the staff and support flags."
    ),
)

# The Identity Bridge push and remove: checked in the view body, after the
# feature switch, against the request's source.
CHANGES_ISD_USERS = access.any_of(
    access.staff(),
    access.custom(
        "An identity manager (`is_identity_manager`) whose `managed_isds` "
        "include the request's `source`, with a personal access token of any "
        "scopes. Only staff may change or remove staff, support or identity "
        "manager accounts."
    ),
)

PRIVILEGED_ACCOUNT_MESSAGE = (
    "Only staff may remove staff, support or identity manager accounts."
)


def is_privileged_account(user):
    """An account an identity manager may not change or remove: an ISD could
    otherwise claim it, overwrite its attributes and then deactivate it."""
    return user.is_staff or user.is_support or user.is_identity_manager


def generate_code_challenge(code_verifier):
    """
    Generate a code challenge from the code verifier using S256 method.
    """
    code_challenge = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(code_challenge).decode("utf-8").replace("=", "")


class BaseOAuthView(generics.GenericAPIView):
    permission_classes = []
    authentication_classes = []
    throttle_scope = "oauth"
    serializer_class = EmptySerializer
    # The OIDC sign-in, for anonymous callers. Its state lives in the caller's
    # own session, and it signs in only the user the identity provider
    # authenticated, so it cannot act for anybody else.
    access_declarations = {"get": [access.public()]}

    def validate_config(self, provider):
        if not self.request.user.is_anonymous:
            raise ValidationError("This view is for anonymous users only.")

        if provider not in LOGIN_PROVIDERS:
            raise ValidationError(
                f"provider parameter is invalid. Valid choices are: {tuple(map(str, LOGIN_PROVIDERS))}"
            )
        try:
            self.config = models.IdentityProvider.objects.get(provider=provider)
        except models.IdentityProvider.DoesNotExist:
            raise AuthenticationFailed("Identity provider is not defined.")

        if not self.config.is_active:
            raise AuthenticationFailed("Identity provider is disabled.")


class OAuthViewInit(BaseOAuthView):
    def get(self, request, provider, format=None):
        """
        Redirect user to OIDC authorization endpoint
        """
        self.validate_config(provider)
        redirect_uri = reverse(f"auth_{provider}_complete", request=request)
        scope = f"openid {self.config.extra_scope or ''}".strip()

        # Flush the old session before writing the new OIDC state.
        # This creates a fresh session key so concurrent requests that already cannot overwrite the state.
        request.session.flush()

        oidc_state = secrets.token_urlsafe(32)
        request.session[OIDC_STATE_KEY] = oidc_state

        # Store return URL from query parameter (higher priority) or referrer header
        return_url = request.query_params.get("return_url")
        if return_url:
            request.session[OIDC_RETURN_URL_KEY] = return_url
        else:
            # Fall back to HTTP Referer header
            referrer = request.META.get("HTTP_REFERER")
            if referrer:
                request.session[OIDC_REFERRER_KEY] = referrer

        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": oidc_state,
        }

        # Pass ui_locales for Keycloak language hint (OIDC standard parameter)
        ui_locales = request.query_params.get("ui_locales")
        if ui_locales:
            params["ui_locales"] = ui_locales

        if self.config.enable_pkce:
            code_verifier = secrets.token_urlsafe(32)
            code_challenge = generate_code_challenge(code_verifier)

            request.session[OIDC_CODE_VERIFIER_KEY] = code_verifier

            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"

        authorization_url = f"{self.config.auth_url}?{urlencode(params)}"
        return redirect(authorization_url)


class OAuthViewDefaultInit(OAuthViewInit):
    """
    Start the OIDC flow with the identity provider configured as DEFAULT_IDP.

    Lets the frontend, or any plain link, begin sign-in without first fetching
    the public configuration to learn the provider name. Without an active
    default provider it answers 404 rather than redirecting anywhere: the
    frontend probes this endpoint before navigating and falls back to its own
    login page, and a redirect would have to trust either the caller's
    unvalidated return_url or HOMEPORT_URL, whose default is a placeholder.

    Two kinds of caller, told apart by _is_probe(). A probe only asks whether
    a default provider exists and is answered with 204 or 404, writing nothing;
    a navigation is a sign-in attempt and gets the full OIDC init. They also
    get separate throttle budgets: a probe happens on every anonymous landing
    on the portal root, so it must not compete with real sign-ins.
    """

    throttle_scope = "oauth_default"

    @staticmethod
    def _is_probe(request):
        """
        True when the caller only wants to know whether a default provider is
        configured, rather than to start signing in.

        The frontend's boot script sets probe=1 before it navigates (see
        homeport's public/boot-redirect.js). Sec-Fetch-Mode is honoured as
        well, so any fetch avoids the session write even without the
        parameter. A missing header counts as a navigation: a browser too old
        to send it is far more likely to be following a link than probing.
        """
        if request.query_params.get("probe"):
            return True
        mode = request.headers.get("Sec-Fetch-Mode")
        return bool(mode) and mode != "navigate"

    def initial(self, request, *args, **kwargs):
        # Chosen before super() runs the throttle check, which reads this
        # attribute off the view.
        self.throttle_scope = (
            "oauth_probe" if self._is_probe(request) else "oauth_default"
        )
        super().initial(request, *args, **kwargs)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "return_url",
                description="Origin to send the browser back to after login.",
            ),
            OpenApiParameter(
                "ui_locales",
                description="Language hint forwarded to the identity provider.",
            ),
            OpenApiParameter(
                "probe",
                description=(
                    "Ask whether a default provider is configured instead of "
                    "starting the flow: answers 204 or 404 and writes no "
                    "session state."
                ),
            ),
        ],
        responses={302: None, 204: None, 404: None},
    )
    def get(self, request, format=None):
        """
        Redirect user to the authorization endpoint of the default identity provider
        """
        provider = SignInSettings.load().default_idp
        if not (
            provider
            and models.IdentityProvider.objects.filter(
                provider=provider, is_active=True
            ).exists()
        ):
            raise NotFound("No default identity provider is configured.")
        if self._is_probe(request):
            # No session flush, OIDC state or PKCE verifier here on purpose.
            # A probe is not a sign-in, and starting one would leave an
            # unusable session row behind on every anonymous page view.
            return Response(status=status.HTTP_204_NO_CONTENT)
        return super().get(request, provider, format)


class OAuthViewComplete(BaseOAuthView):
    @extend_schema(
        parameters=[
            OpenApiParameter(name="state", type=str, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="code", type=str, location=OpenApiParameter.QUERY),
        ]
    )
    def get(self, request, provider, format=None):
        self.validate_config(provider)
        try:
            return self._complete_login(request, provider)
        except APIException as e:
            reason = self.get_failure_reason(request, e)
            # error and error_description come from the query string, so only
            # the short error code keys the deduplication.
            error = request.query_params.get("error", "")[:MAX_FAILURE_REASON_LENGTH]
            event_logger.emit_failed_login(
                "OAuth authentication with {provider} failed: {reason}",
                event_type=EventType.AUTH_LOGIN_FAILED_WITH_OAUTH,
                event_context={"provider": provider, "reason": reason},
                identity=f"{provider}:{error or reason}",
            )
            # The complete endpoint is reached via a top-level browser navigation
            # (the IdP redirects here directly), so raising a DRF exception would
            # render raw JSON in the browser. A failure with a code goes to the
            # Homeport login-failed page, which shows its own text for the code
            # (the configured message, for the block codes). Other errors keep
            # their default rendering.
            if isinstance(e, OAuthException) and e.code:
                return login_failed(e.code)
            raise

    @staticmethod
    def get_failure_reason(request, exc):
        # An IdP that rejects the request (e.g. the user declined consent)
        # redirects back with error/error_description and no code, which only
        # surfaces here as a validation error about the missing code.
        error = request.query_params.get("error")
        if error:
            description = request.query_params.get("error_description")
            reason = f"{error} ({description})" if description else error
        elif isinstance(exc, OAuthException):
            reason = exc.user_message
        else:
            reason = str(exc.detail)
        return reason[:MAX_FAILURE_REASON_LENGTH]

    def _complete_login(self, request, provider):
        stored_state = self.request.session.get(OIDC_STATE_KEY)
        returned_state = request.query_params.get("state")
        if not stored_state or stored_state != returned_state:
            # Potential CSRF attack - reject the request
            logger.warning(
                "Invalid auth state for provider %s: "
                "stored_state=%r, returned_state=%r, session_key=%r",
                provider,
                stored_state,
                returned_state,
                request.session.session_key,
            )
            # A used, expired or lost state is reached in ordinary ways (Back
            # to the IdP page, a bookmarked IdP URL, a stale tab), so the
            # browser lands on the login-failed page rather than a bare 401.
            raise OAuthException(
                self.config.provider,
                INVALID_STATE_MESSAGE,
                code=LoginFailureCode.OIDC_INVALID_STATE,
            )
        # A state is good for one callback. The session survives sign-in
        # (set_authentication_method only cycles its key), so without this a
        # replayed callback URL would pass the check again.
        del self.request.session[OIDC_STATE_KEY]
        redirect_uri = reverse(f"auth_{provider}_complete", request=request)
        serializer = AuthSerializer(
            data={
                "client_id": self.config.client_id,
                "redirect_uri": redirect_uri,
                "code": request.query_params.get("code"),
            }
        )
        serializer.is_valid(raise_exception=True)

        user, created, access_token = self.authenticate_user(serializer.validated_data)
        token = refresh_token(user)
        user.last_login = timezone.now()
        user.save(update_fields=["last_login"])
        set_authentication_method(request, provider, user)

        event_logger.emit(
            "User {user_username} with full name {user_full_name} authenticated successfully with {provider}.",
            event_type=EventType.AUTH_LOGGED_IN_WITH_OAUTH,
            event_context={
                "provider": provider,
                "user": user,
            },
            scopes=[user],
        )
        if ProviderTokenSettings.load().oidc_access_token_enabled:
            exchange_code = TokenExchangeCode.generate_code(
                user=user, external_token=access_token
            )
        else:
            exchange_code = TokenExchangeCode.generate_code(user=user, token=token)
        params = {"code": exchange_code.uuid.hex}

        # Get the stored return_url or referrer from session
        stored_return_url = request.session.get(OIDC_RETURN_URL_KEY)
        stored_referrer = request.session.get(OIDC_REFERRER_KEY)

        # Validate and get the appropriate redirect URL (return_url takes priority)
        redirect_base_url = validate_and_get_redirect_url(
            self.config, stored_referrer, stored_return_url
        )

        # Build the full redirect URL
        redirect_path = f"oauth_login_completed/{provider}/?{urlencode(params)}"
        full_redirect_url = f"{redirect_base_url.rstrip('/')}/{redirect_path}"

        return redirect(full_redirect_url)

    def authenticate_user(self, validated_data):
        token_data = self.get_token_data(validated_data)
        try:
            access_token = token_data["access_token"]
        except KeyError:
            raise OAuthException(
                self.config.provider, "Authentication response does not contain token."
            )
        if (
            len(access_token) > MAX_ACCESS_TOKEN_LENGTH
            and ProviderTokenSettings.load().oidc_access_token_enabled
        ):
            # Before the user is created: every request of the session would
            # be refused by the web server.
            raise OAuthException(
                self.config.provider,
                f"Access token of {len(access_token)} characters does not fit in "
                f"a request header (at most {MAX_ACCESS_TOKEN_LENGTH}).",
                code=LoginFailureCode.OIDC_TOKEN_TOO_LONG,
            )

        id_token_claims = validate_id_token(self.config, token_data.get("id_token"))
        refresh_token = token_data.get("refresh_token", "")
        user_info = self.get_user_info(access_token)
        logger.debug("Received user info: %s", user_info)
        if user_info.get("sub") != id_token_claims["sub"]:
            logger.warning(
                "Subject of user info does not match ID token for provider %s.",
                self.config.provider,
            )
            raise OAuthException(
                self.config.provider, "User info does not match ID token."
            )

        # attribute_mapping also reads the validated ID token, so a claim a
        # provider issues only there (Entra ID's preferred_username) can be
        # mapped; UserInfo wins on overlap.
        user, created = create_or_update_oauth_user(
            self.config, user_info, id_token_claims=id_token_claims
        )

        if SignInSettings.load().auto_approve_user_tos and user.agreement_date is None:
            user.agreement_date = timezone.now()
            user._change_source = "AUTO_APPROVE_USER_TOS"
            user.save(update_fields=["agreement_date"])

        oauth_tokens.store_tokens(
            user, self.config.provider, access_token, refresh_token
        )
        return user, created, access_token

    def check_response(self, response, valid_response=requests.codes.ok):
        if response.status_code != valid_response:
            try:
                data = response.json()
                error_message = data["error"]
                error_description = data.get("error_description", "")
            except (requests.JSONDecodeError, TypeError, KeyError):
                values = (response.reason, response.status_code)
                error_message = "Message: {}, status code: {}".format(*values)
                error_description = ""
            raise OAuthException(self.config.provider, error_message, error_description)

    def get_user_info(self, access_token):
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            user_response = requests.get(
                self.config.userinfo_url, headers=headers, verify=self.config.verify_ssl
            )
        except requests.exceptions.RequestException as e:
            logger.warning("Unable to send user info request. Error is %s", e)
            raise OAuthException(
                self.config.provider, "Unable to send user info request."
            )
        self.check_response(user_response)

        try:
            return user_response.json()
        except requests.JSONDecodeError:
            raise OAuthException(
                self.config.provider, "Unable to parse JSON in user info response."
            )

    def get_token_data(self, validated_data):
        data = {
            "grant_type": "authorization_code",
            "redirect_uri": validated_data["redirect_uri"],
            "code": validated_data["code"],
        }
        if self.config.enable_pkce:
            code_verifier = self.request.session.get(OIDC_CODE_VERIFIER_KEY)
            if not code_verifier:
                raise OAuthException(self.config.provider, "PKCE verification failed.")
            data["code_verifier"] = code_verifier
        try:
            token_response = discovery.post_with_client_auth(
                self.config,
                self.config.token_url,
                data,
                timeout=TOKEN_REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            logger.warning("Unable to send authentication request. Error is %s", e)
            raise OAuthException(
                self.config.provider, "Unable to send authentication request."
            )

        self.check_response(token_response)

        try:
            return token_response.json()
        except requests.JSONDecodeError:
            raise OAuthException(
                self.config.provider, "Unable to parse JSON in authentication response."
            )


class IdentityProvidersViewSet(viewsets.ModelViewSet):
    queryset = models.IdentityProvider.objects.all()
    serializer_class = IdentityProviderSerializer
    lookup_field = "provider"
    permission_classes = (core_permissions.IsAdminOrReadOnly,)

    def get_queryset(self):
        qs = super().get_queryset()
        if not has_staff_access(self.request):
            return qs.filter(is_active=True)
        return qs

    @extend_schema(
        summary="Discover OIDC provider metadata",
        description="Fetches OIDC discovery metadata from the provider and returns "
        "supported claims, scopes, and suggested mappings to Waldur User fields. "
        "Use this to configure attribute_mapping when setting up a new identity provider.",
        request=DiscoverMetadataRequestSerializer,
        responses={200: DiscoverMetadataResponseSerializer},
    )
    @action(
        detail=False,
        methods=["post"],
        permission_classes=[PATScopeAwareIsAdminUser],
    )
    def discover_metadata(self, request):
        serializer = DiscoverMetadataRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        discovery_url = serializer.validated_data["discovery_url"]
        verify_ssl = serializer.validated_data["verify_ssl"]

        # Fetch OIDC discovery document
        try:
            response = requests.get(discovery_url, verify=verify_ssl, timeout=10)
            response.raise_for_status()
        except requests.exceptions.SSLError:
            raise ValidationError(
                {
                    "discovery_url": "SSL certificate verification failed. "
                    "Set verify_ssl to false if using a self-signed certificate."
                }
            )
        except requests.exceptions.ConnectionError:
            raise ValidationError(
                {"discovery_url": "Unable to connect to the discovery URL."}
            )
        except requests.exceptions.Timeout:
            raise ValidationError(
                {
                    "discovery_url": "Request timed out while fetching discovery document."
                }
            )
        except requests.exceptions.RequestException as e:
            raise ValidationError(
                {"discovery_url": f"Unable to fetch discovery document: {e}"}
            )

        try:
            discovery_doc = response.json()
        except requests.JSONDecodeError:
            raise ValidationError(
                {"discovery_url": "Invalid JSON in discovery response."}
            )

        # Extract claims and scopes (these are optional in OIDC spec)
        claims_supported = discovery_doc.get("claims_supported", [])
        scopes_supported = discovery_doc.get("scopes_supported", [])

        # Extract endpoints
        try:
            endpoints = {
                "authorization_endpoint": discovery_doc["authorization_endpoint"],
                "token_endpoint": discovery_doc["token_endpoint"],
                "userinfo_endpoint": discovery_doc["userinfo_endpoint"],
            }
            # Optional endpoints
            if "end_session_endpoint" in discovery_doc:
                endpoints["end_session_endpoint"] = discovery_doc[
                    "end_session_endpoint"
                ]
            if "jwks_uri" in discovery_doc:
                endpoints["jwks_uri"] = discovery_doc["jwks_uri"]
        except KeyError as e:
            raise ValidationError(
                {
                    "discovery_url": f"Missing required endpoint in discovery document: {e}"
                }
            )

        # Generate suggestions
        waldur_fields = get_waldur_field_suggestions(claims_supported)
        suggested_scopes = get_suggested_scopes(claims_supported, scopes_supported)

        response_data = {
            "claims_supported": claims_supported,
            "scopes_supported": scopes_supported,
            "endpoints": endpoints,
            "waldur_fields": waldur_fields,
            "suggested_scopes": suggested_scopes,
        }

        response_serializer = DiscoverMetadataResponseSerializer(response_data)
        return Response(response_serializer.data)

    discover_metadata_serializer_class = DiscoverMetadataRequestSerializer

    @extend_schema(
        summary="Generate default attribute mapping",
        description="Generates a suggested attribute_mapping configuration based on "
        "the claims supported by an OIDC provider. This can be used as a starting "
        "point when creating a new identity provider.",
        request=DiscoverMetadataRequestSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "attribute_mapping": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Suggested mapping of Waldur fields to OIDC claims",
                    },
                    "extra_scope": {
                        "type": "string",
                        "description": "Suggested scopes to request (space-separated)",
                    },
                },
            }
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="generate-mapping",
        permission_classes=[PATScopeAwareIsAdminUser],
    )
    def generate_mapping(self, request):
        serializer = DiscoverMetadataRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        discovery_url = serializer.validated_data["discovery_url"]
        verify_ssl = serializer.validated_data["verify_ssl"]

        # Fetch OIDC discovery document
        try:
            response = requests.get(discovery_url, verify=verify_ssl, timeout=10)
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise ValidationError(
                {"discovery_url": f"Unable to fetch discovery document: {e}"}
            )

        try:
            discovery_doc = response.json()
        except requests.JSONDecodeError:
            raise ValidationError(
                {"discovery_url": "Invalid JSON in discovery response."}
            )

        claims_supported = discovery_doc.get("claims_supported", [])
        scopes_supported = discovery_doc.get("scopes_supported", [])

        # Generate mapping and scopes
        attribute_mapping = generate_default_mapping(claims_supported)
        suggested_scopes = get_suggested_scopes(claims_supported, scopes_supported)

        # Format extra_scope as space-separated string (excluding 'openid' which is implicit)
        extra_scope = " ".join(s for s in suggested_scopes if s != "openid")

        return Response(
            {
                "attribute_mapping": attribute_mapping,
                "extra_scope": extra_scope,
            }
        )

    generate_mapping_serializer_class = DiscoverMetadataRequestSerializer


class RemoteEduteamsView(generics.GenericAPIView):
    filter_backends = []
    pagination_class = None
    access_declarations = {"post": [STAFF_OR_IDENTITY_MANAGER]}

    @extend_schema(
        description="Allows to pull user details from remote eduTEAMS instance.",
        request=RemoteEduteamsRequestSerializer,
        responses={200: RemoteEduteamsUUIDSerializer},
    )
    def post(self, request, *args, **kwargs):
        if not has_staff_access(request) and not request.user.is_identity_manager:
            return Response(
                "Only staff and identity manager are allowed to sync remote users.",
                status=status.HTTP_403_FORBIDDEN,
            )

        if not settings.WALDUR_AUTH_SOCIAL["REMOTE_EDUTEAMS_ENABLED"]:
            return Response(
                "Remote eduTEAMS user sync is disabled.",
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = RemoteEduteamsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cuid = serializer.validated_data["cuid"]

        user, created = pull_remote_eduteams_user(cuid)
        if user is None:
            raise NotFound("User %s has not been found" % cuid)

        # Disable notifications for newly created users
        if created and user.notifications_enabled:
            user.notifications_enabled = False
            user.save(update_fields=["notifications_enabled"])

        return Response({"uuid": user.uuid.hex})


class IdentityBridgeView(generics.GenericAPIView):
    """Push-based Identity Bridge API for ISD user attribute synchronization."""

    filter_backends = []
    pagination_class = None
    access_declarations = {"post": [CHANGES_ISD_USERS]}
    serializer_class = IdentityBridgeRequestSerializer

    @extend_schema(
        summary="Push user attributes from an ISD",
        description=(
            "Allows Identity Service Domains (ISDs) to push user attributes to Waldur. "
            "Creates or updates a user based on username (CUID). "
            "When no user has the username and the push carries a civil_number "
            "the bridge may set, an existing user with that civil number "
            "(ignoring case) is returned unchanged instead of a second account "
            "being created: no attributes are written, no ISD is added and the "
            "pushed username is not stored. A caller without staff access is "
            "never given a staff, support or identity manager account this way. "
            "When the civil number does not resolve to exactly one active account "
            "it may be given, the push is refused with 400 and one generic "
            "message; the same answer is given when an update would set a civil "
            "number another account holds. The endpoint therefore resolves civil "
            "numbers to account UUIDs for its callers. "
            "Requires FEDERATED_IDENTITY_SYNC_ENABLED to be True. "
            "Caller must be staff or an identity manager with the declared source in managed_isds. "
            "Only staff may change staff, support or identity manager accounts: "
            "anyone else pushing an existing one gets it back unchanged "
            "(`created` false, no `updated_fields`)."
        ),
        request=IdentityBridgeRequestSerializer,
        responses={200: IdentityBridgeResultSerializer},
    )
    def post(self, request, *args, **kwargs):
        # 1. Check feature flag
        if not IdentityBridgeSettings.load().sync_enabled:
            return Response(
                "Identity Bridge is disabled.",
                status=status.HTTP_403_FORBIDDEN,
            )

        # 2. Check caller permissions
        caller = request.user
        if not has_staff_access(request) and not caller.is_identity_manager:
            return Response(
                "Only staff and identity managers are allowed to use the Identity Bridge.",
                status=status.HTTP_403_FORBIDDEN,
            )

        # 3. Validate request
        serializer = IdentityBridgeRequestSerializer(
            data=request.data, context={"request": request, "view": self}
        )
        serializer.is_valid(raise_exception=True)

        username = serializer.validated_data["username"]
        source = serializer.validated_data["source"]

        # 4. Check ISD scope: non-staff must have source in managed_isds
        if not has_staff_access(request):
            managed_isds = getattr(caller, "managed_isds", []) or []
            if source not in managed_isds:
                return Response(
                    f"Source '{source}' is not in your managed ISDs.",
                    status=status.HTTP_403_FORBIDDEN,
                )

        # 5. Extract attribute payload (exclude meta fields)
        attributes = {
            k: v
            for k, v in serializer.validated_data.items()
            if k not in ("username", "source")
        }

        # 6. Only staff may change a privileged account. A non-staff caller gets
        # it back unchanged: its UUID lets the caller give it project roles,
        # while its attributes, ISDs and active state stay as they are.
        if not has_staff_access(request):
            existing, by_civil_number = find_bridge_user(username, attributes)
            if existing and by_civil_number and is_privileged_account(existing):
                # A civil number is not the caller's to choose the account
                # by: answering with a privileged account would hand an ISD
                # the staff account behind any national identity code.
                raise ParseError(CIVIL_NUMBER_UNRESOLVED_MESSAGE)
            if existing and is_privileged_account(existing):
                if not existing.is_active:
                    raise ParseError(f"User {username} is deactivated.")
                return Response(
                    {
                        "uuid": existing.uuid.hex,
                        "created": False,
                        "updated_fields": [],
                    },
                    status=status.HTTP_200_OK,
                )

        # 7. Create or update user
        user, created, updated_fields = create_or_update_bridge_user(
            username, attributes, source
        )

        # 8. Return response
        response_data = {
            "uuid": user.uuid.hex,
            "created": created,
            "updated_fields": sorted(updated_fields),
        }
        return Response(response_data, status=status.HTTP_200_OK)


class IdentityBridgeRemoveView(generics.GenericAPIView):
    """Remove a user from an ISD via the Identity Bridge."""

    filter_backends = []
    pagination_class = None
    access_declarations = {"post": [CHANGES_ISD_USERS]}
    serializer_class = IdentityBridgeRemoveSerializer

    @extend_schema(
        summary="Remove a user from an ISD",
        description=(
            "Signals that a user has been removed from an ISD. "
            "Removes the source from active_isds, clears attributes owned by that source, "
            "and deactivates the user if no ISDs remain (configurable via FEDERATED_IDENTITY_DEACTIVATION_POLICY). "
            "Requires FEDERATED_IDENTITY_SYNC_ENABLED to be True. "
            "Caller must be staff or an identity manager with the declared source in managed_isds. "
            "Only staff may remove staff, support or identity manager accounts. "
            "A user who is not in the source ISD is answered with 404 and left unchanged."
        ),
        request=IdentityBridgeRemoveSerializer,
        responses={200: IdentityBridgeRemoveResultSerializer},
    )
    def post(self, request, *args, **kwargs):
        # 1. Check feature flag
        if not IdentityBridgeSettings.load().sync_enabled:
            return Response(
                "Identity Bridge is disabled.",
                status=status.HTTP_403_FORBIDDEN,
            )

        # 2. Check caller permissions
        caller = request.user
        if not has_staff_access(request) and not caller.is_identity_manager:
            return Response(
                "Only staff and identity managers are allowed to use the Identity Bridge.",
                status=status.HTTP_403_FORBIDDEN,
            )

        # 3. Validate request
        serializer = IdentityBridgeRemoveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        username = serializer.validated_data["username"]
        source = serializer.validated_data["source"]

        # 4. Check ISD scope: non-staff must have source in managed_isds
        if not has_staff_access(request):
            managed_isds = getattr(caller, "managed_isds", []) or []
            if source not in managed_isds:
                return Response(
                    f"Source '{source}' is not in your managed ISDs.",
                    status=status.HTTP_403_FORBIDDEN,
                )

        # 5. Look up the user
        try:
            user = User.all_objects.get(username=username)
        except User.DoesNotExist:
            raise NotFound(f"User {username} not found.")

        # 6. Only staff may remove a privileged account
        if not has_staff_access(request) and is_privileged_account(user):
            return Response(
                PRIVILEGED_ACCOUNT_MESSAGE, status=status.HTTP_403_FORBIDDEN
            )

        # 7. Only a member of the ISD can be removed from it: removing anybody
        # else would deactivate users the ISD never had.
        if source not in (user.active_isds or []):
            raise NotFound(f"User {username} is not in ISD '{source}'.")

        # 8. Remove from ISD
        deactivated = remove_user_from_isd(user, source)

        # 9. Return response
        response_data = {
            "uuid": user.uuid.hex,
            "deactivated": deactivated,
        }
        return Response(response_data, status=status.HTTP_200_OK)


class IdentityBridgeStatsView(generics.GenericAPIView):
    """System-wide Identity Bridge statistics for staff users."""

    filter_backends = []
    pagination_class = None
    access_declarations = {"get": [access.staff()]}
    serializer_class = IdentityBridgeStatsSerializer

    @extend_schema(
        summary="Get Identity Bridge statistics",
        description=(
            "Returns system-wide statistics about the Identity Bridge: "
            "feature configuration, per-ISD user counts, stale attribute detection, "
            "and total federated user counts. Staff only."
        ),
        responses={200: IdentityBridgeStatsSerializer},
    )
    def get(self, request, *args, **kwargs):
        if not has_staff_access(request):
            return Response(
                "Only staff users can view Identity Bridge statistics.",
                status=status.HTTP_403_FORBIDDEN,
            )

        data = get_identity_bridge_stats()
        return Response(data, status=status.HTTP_200_OK)


class IdentityBridgeAllowedFieldsView(generics.GenericAPIView):
    """Returns the list of attribute fields accepted by the Identity Bridge."""

    filter_backends = []
    pagination_class = None
    access_declarations = {"get": [STAFF_OR_IDENTITY_MANAGER]}
    serializer_class = IdentityBridgeAllowedFieldsSerializer

    @extend_schema(
        summary="Get allowed Identity Bridge fields",
        description=(
            "Returns the list of user attribute fields that the Identity Bridge "
            "currently accepts. Useful for clients to pre-filter payloads. "
            "Requires staff or identity manager permissions."
        ),
        responses={200: IdentityBridgeAllowedFieldsSerializer},
    )
    def get(self, request, *args, **kwargs):
        if not IdentityBridgeSettings.load().sync_enabled:
            return Response(
                "Identity Bridge is disabled.",
                status=status.HTTP_403_FORBIDDEN,
            )
        caller = request.user
        if not has_staff_access(request) and not caller.is_identity_manager:
            return Response(
                "Only staff and identity managers can access this.",
                status=status.HTTP_403_FORBIDDEN,
            )
        allowed = sorted(get_federated_identity_sync_allowed_fields())
        serializer = IdentityBridgeAllowedFieldsSerializer({"allowed_fields": allowed})
        return Response(serializer.data)
