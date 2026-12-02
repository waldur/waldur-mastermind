import datetime
import logging
import random
import re
import traceback
import uuid
from collections.abc import Callable
from urllib.parse import quote

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError

from waldur_core.configuration import config
from waldur_core.core import models as core_models
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.enums import (
    CourseAccountState,
    ResourceStates,
    ServiceAccountState,
)
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)


# Mock data generators for service accounts
def generate_mock_service_account_response(username: str) -> dict:
    """Generate a mock service account response that matches the GetServiceAccountResponse schema."""
    now = datetime.datetime.now()
    return {
        "serviceAccount": {
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
            "type": "service_account",
            "status": "active",
            "disabledDate": None,
            "username": username,
            "email": "mock@example.com",
            "description": "Mock service account for testing",
            "unixUid": 5000 + hash(username) % 1000,  # Generate consistent UID
            "homeDir": f"/home/{username}",
            "shell": "/bin/bash",
            "targetType": "project",
            "targetIdentifier": f"mock-project-{username[:8]}",
            "apiKeyExpiresAt": (now + datetime.timedelta(days=90)).isoformat(),
            "apiKeyTtl": 7776000,  # 90 days in seconds
            "owner": None,
            "project": None,
        }
    }


def generate_mock_api_key_rotation_response(username: str) -> dict:
    """Generate a mock API key rotation response that matches GetServiceAccountWithApiKeyResponse schema."""
    now = datetime.datetime.now()
    expires_at = now + datetime.timedelta(days=90)
    ttl = 7776000  # 90 days in seconds

    return {
        "serviceAccount": {
            "createdAt": (now - datetime.timedelta(days=30)).isoformat(),
            "updatedAt": now.isoformat(),
            "type": "service_account",
            "status": "active",
            "disabledDate": None,
            "username": username,
            "email": "mock@example.com",
            "description": "Mock service account for testing",
            "unixUid": 5000 + hash(username) % 1000,
            "homeDir": f"/home/{username}",
            "shell": "/bin/bash",
            "targetType": "project",
            "targetIdentifier": f"mock-project-{username[:8]}",
            "apiKeyExpiresAt": expires_at.isoformat(),
            "apiKeyTtl": ttl,
            "owner": None,
            "project": None,
        },
        "apiKey": {
            "apiKey": f"rotated-mock-api-key-{username}-{uuid.uuid4().hex[:8]}",
            "createdAt": now.isoformat(),
            "expiresAt": expires_at.isoformat(),
            "ttl": ttl,
        },
    }


def generate_mock_service_account_creation_response(
    service_account: dict, username: str, scope_type: str
) -> dict:
    """Generate a mock service account creation response that matches GetServiceAccountWithApiKeyResponse schema."""
    now = datetime.datetime.now()
    expires_at = now + datetime.timedelta(days=90)
    ttl = 7776000  # 90 days in seconds
    mock_username = service_account.get(
        "preferred_identifier", f"mock-{uuid.uuid4().hex[:8]}"
    )

    return {
        "serviceAccount": {
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
            "type": "service_account",
            "status": "active",
            "disabledDate": None,
            "username": mock_username,
            "email": service_account.get("email", "mock@example.com"),
            "description": service_account.get("description", "Mock service account"),
            "unixUid": 5000 + hash(mock_username) % 1000,
            "homeDir": f"/home/{mock_username}",
            "shell": "/bin/bash",
            "targetType": scope_type,
            "targetIdentifier": service_account.get("scope_slug", "mock-scope"),
            "apiKeyExpiresAt": expires_at.isoformat(),
            "apiKeyTtl": ttl,
            "owner": None,
            "project": None,
        },
        "apiKey": {
            "apiKey": f"mock-api-key-{uuid.uuid4().hex[:16]}",
            "createdAt": now.isoformat(),
            "expiresAt": expires_at.isoformat(),
            "ttl": ttl,
        },
    }


def generate_mock_service_account_update_response(service_account) -> dict:
    """Generate a mock service account update response that matches GetServiceAccountResponse schema."""
    now = datetime.datetime.now()
    return {
        "serviceAccount": {
            "createdAt": (now - datetime.timedelta(days=30)).isoformat(),
            "updatedAt": now.isoformat(),
            "type": "service_account",
            "status": "active",
            "disabledDate": None,
            "username": service_account.username,
            "email": service_account.email,
            "description": service_account.description,
            "unixUid": 5000 + hash(service_account.username) % 1000,
            "homeDir": f"/home/{service_account.username}",
            "shell": "/bin/bash",
            "targetType": "project",
            "targetIdentifier": f"mock-project-{service_account.username[:8]}",
            "apiKeyExpiresAt": (now + datetime.timedelta(days=90)).isoformat(),
            "apiKeyTtl": 7776000,
            "owner": None,
            "project": None,
        }
    }


# Mock data generators for course accounts
def generate_mock_course_account_response(username: str) -> dict:
    """Generate a mock course account response that matches the course account request schema."""
    now = datetime.datetime.now()
    return {
        "tempAccount": {
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
            "type": "user",
            "status": "active",
            "lifecyclePhase": "available",
            "purpose": "course",
            "disabledDate": (now + datetime.timedelta(weeks=1)).isoformat(),
            "username": username,
            "email": "mock@example.com",
            "description": "Mock course account for testing",
            "unixUid": 5000 + hash(username) % 1000,  # Generate consistent UID
            "homeDir": f"/home/{username}",
            "shell": "/bin/bash",
            "targetType": "project",
            "targetIdentifier": f"mock-course-{username[:8]}",
            "owner": None,
            "project": None,
        }
    }


def generate_mock_course_account_creation_response(
    course_account: dict, username: str
) -> dict:
    """Generate a mock course account creation response that matches course account schema."""
    del course_account, username
    mock_username = f"course_{random.randint(1000, 9999)}"

    return generate_mock_course_account_response(mock_username)


def user_management_api_timeout() -> float:
    """Timeout, in seconds, for every call to the account API backends.

    Shared with the invitation webhook (waldur_core.users.utils).

    WALDUR_CORE["USER_MANAGEMENT_API_TIMEOUT"], read per call so an override
    applies without a restart of anything that imported this module. Its
    default matches httpx's implicit Timeout(5.0) - 5s on each of
    connect/read/write/pool - but is passed explicitly so the ceiling is
    visible here rather than left to a library default.

    Like that default, it bounds each individual I/O operation, not the
    call's total duration: a backend that trickles bytes just under the
    ceiling per chunk can still keep a call "alive" indefinitely.

    Only some of these calls run in Celery (bulk course account creation and
    account closing, see marketplace/tasks.py). Service account create,
    update, close and key rotation, and single course account creation, run
    inside the API request, where a token call plus one or two API calls
    share gunicorn's 30-second worker timeout. That is why the setting is
    capped at 30 seconds, and why raising it towards the cap trades
    tolerance of a slow backend for API workers held longer.
    """
    return settings.WALDUR_CORE["USER_MANAGEMENT_API_TIMEOUT"]


def get_account_api_token(token_url, client_id, client_secret):
    token_url = token_url.rstrip("/")

    token_request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    token_params = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }
    try:
        token_response = httpx.post(
            token_url,
            data=token_params,
            headers=token_request_headers,
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        token_response.raise_for_status()
        # Extract the token
        token_data = token_response.json()
        access_token = token_data.get("access_token")
        if not access_token:
            raise ValueError("Access token not found in token response.")
        return access_token
    except httpx.HTTPError as e:
        logger.error("Error obtaining token: %s", e)
        raise


def get_service_account_api_token():
    token_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_TOKEN_URL"]
    client_id = settings.WALDUR_CORE["SERVICE_ACCOUNT_TOKEN_CLIENT_ID"]
    client_secret = settings.WALDUR_CORE["SERVICE_ACCOUNT_TOKEN_SECRET"]
    return get_account_api_token(token_url, client_id, client_secret)


def get_course_account_api_token():
    token_url = settings.WALDUR_CORE["COURSE_ACCOUNT_TOKEN_URL"]
    client_id = settings.WALDUR_CORE["COURSE_ACCOUNT_TOKEN_CLIENT_ID"]
    client_secret = settings.WALDUR_CORE["COURSE_ACCOUNT_TOKEN_SECRET"]
    return get_account_api_token(token_url, client_id, client_secret)


class AccountApiRefusal(ValueError):
    """Waldur refuses to call the account backend for this account.

    A ValueError, so the account API functions' existing handling marks the
    account ERRED; views turn exactly these into a 400, and nothing else.
    """


class InvalidAccountUsername(AccountApiRefusal):
    """A username that can't safely name an account at the account backend."""


class AccountUsernameConflict(AccountApiRefusal):
    """Another open service account claims the same backend username."""


# What the account backends issue: the characters of a URL path segment that
# nothing between Waldur and the backend will reinterpret. Escaping alone isn't
# enough: a proxy or framework may decode %2F back into "/" before routing.
ACCOUNT_USERNAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def validate_account_username(username, max_length: int | None = None) -> str:
    """Return username if it can name an account at the backend, else raise.

    "." and "..", though made of allowed characters, are dot segments: in a
    URL they address base_url itself or its parent, not an account.
    """
    if (
        not isinstance(username, str)
        or username in (".", "..")
        or not ACCOUNT_USERNAME_RE.fullmatch(username)
    ):
        raise InvalidAccountUsername(f"Invalid account username: {username!r}")
    if max_length is not None and len(username) > max_length:
        raise InvalidAccountUsername(
            f"Account username is longer than {max_length} characters: {username!r}"
        )
    return username


def account_needs_backend(username) -> bool:
    """Whether closing this account calls the backend at all.

    Not without a username (never created there), nor with one no backend
    call may carry (closed in Waldur only).
    """
    if not username:
        return False
    try:
        validate_account_username(username)
    except InvalidAccountUsername:
        return False
    return True


# The account's row is closed, but its backend account may still be open:
# no call could address it, or another account still uses it.
CLOSED_IN_WALDUR_ONLY = "Closed in Waldur only"

ACCOUNT_BACKEND_SETTINGS = {
    "course": ("COURSE_ACCOUNT_USE_API", "ENABLE_MOCK_COURSE_ACCOUNT_BACKEND"),
    "service": ("SERVICE_ACCOUNT_USE_API", "ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND"),
}


def account_closing_enabled(kind: str) -> bool:
    """Whether accounts of this kind are closed at all: by the API or the mock."""
    use_api, mock = ACCOUNT_BACKEND_SETTINGS[kind]
    return bool(settings.WALDUR_CORE.get(use_api)) or bool(getattr(config, mock))


def account_api_enabled(kind: str) -> bool:
    """Whether closing accounts of this kind calls the real API, with a token."""
    use_api, mock = ACCOUNT_BACKEND_SETTINGS[kind]
    return bool(settings.WALDUR_CORE.get(use_api)) and not getattr(config, mock)


# The two builders below are the contract of close_course_accounts_task and
# close_service_accounts_task, shared by the deletion handlers and the nightly
# reconcile. Each account is captured while its row exists, because a hard
# delete CASCADEs the rows away before the task runs.


def course_account_close_payload(course_accounts) -> list[dict]:
    """What close_course_accounts_task needs of each of these course accounts."""
    return [
        {
            "uuid": account["uuid"].hex,
            "username": account["user__username"],
            "user_id": account["user_id"],
        }
        for account in course_accounts.values("uuid", "user__username", "user_id")
    ]


def service_account_close_payload(service_accounts) -> list[dict]:
    """What close_service_accounts_task needs of each of these service accounts."""
    return [
        {
            "uuid": account["uuid"].hex,
            "username": account["username"],
            "state": account["state"],
        }
        for account in service_accounts.values("uuid", "username", "state")
    ]


def validate_service_account_username(username) -> str:
    """Check a username the backend returned for a new service account."""
    return validate_account_username(
        username,
        max_length=accounts_models.ScopedServiceAccount._meta.get_field(
            "username"
        ).max_length,
    )


def discard_unusable_account(
    username, reason: Exception, close_by_username: Callable[[str], None]
):
    """Best-effort close of a backend account Waldur won't store.

    The backend has already created the account (and, for a service account,
    its key) when Waldur sees the username it chose. Only a username that can
    still be addressed safely (too long for the column, say) can be closed,
    with close_by_username; anything else is left for the backend's
    operators, which the log says.
    """
    try:
        validate_account_username(username)
    except InvalidAccountUsername:
        logger.error(
            "Account backend returned an unusable username %r (%s); "
            "the backend account can't be closed from Waldur and needs manual cleanup",
            username,
            reason,
        )
        return
    logger.error(
        "Account backend returned a username Waldur can't store (%s); "
        "closing it at the backend",
        reason,
    )
    try:
        close_by_username(username)
    except Exception as exc:
        logger.error(
            "Failed to close discarded account %s at backend: %s",
            username,
            exc,
        )


def validate_course_account_username(username) -> str:
    """Check a username the backend returned for a new course account.

    It becomes a Waldur User's username, so it must fit that column too.
    """
    return validate_account_username(
        username, max_length=core_models.User._meta.get_field("username").max_length
    )


def account_api_url(base_url: str, username: str, action: str = "") -> str:
    """URL of one account at a service or course account backend.

    The username comes from outside Waldur, so it must stay one path segment
    under base_url, whatever sits in front of the backend. Raises
    InvalidAccountUsername for one that might not. Callers pass base_url
    without a trailing slash.
    """
    validate_account_username(username)
    url = f"{base_url}/{quote(username, safe='')}"
    return f"{url}/{action}" if action else url


def ensure_sole_owner_of_username(
    username: str,
    service_account: accounts_models.ScopedServiceAccount | None = None,
    closing: bool = False,
):
    """Refuse to act on a username another open service account also claims.

    The backend assigns each username once, so two open rows sharing one can
    only come from a username rewritten through the API before it became
    read-only - pointing one tenant's row at another tenant's account. Which
    row is genuine can't be told here, so neither may close, update or rotate
    the account until staff resolve it (see check_service_account_usernames).

    Without service_account (closing by username, after a hard delete took
    the row), any open row that claims the username is the account's owner.

    When closing, a row under a removed project claims nothing: closing is
    what it needs too, so rows whose projects are all gone don't block each
    other forever.
    """
    for model in (
        accounts_models.ProjectServiceAccount,
        accounts_models.CustomerServiceAccount,
    ):
        others = model.objects.filter(username=username).exclude(
            state=ServiceAccountState.CLOSED
        )
        if closing and model is accounts_models.ProjectServiceAccount:
            others = others.exclude(project__is_removed=True)
        if isinstance(service_account, model):
            others = others.exclude(pk=service_account.pk)
        if others.exists():
            raise AccountUsernameConflict(
                f"Another open service account uses the username "
                f"{username!r}; staff must resolve it first."
            )


def get_backend_account(base_url: str, username: str, api_access_token: str):
    """Fetch one account from a service or course account backend.

    Returns the parsed response, or None when the backend doesn't know the
    account (404). Any other failure is raised.
    """
    try:
        response = httpx.get(
            account_api_url(base_url, username),
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            logger.warning("Account %s not found at %s", username, base_url)
            return None
        raise


def is_closed_at_backend(account_data, envelope: str) -> bool:
    """Whether a backend GET response describes an account that is closed.

    The backend wraps the account in an envelope - "serviceAccount" or
    "tempAccount" - whose "status" is "closed" once it is. Closing such an
    account again is refused by the backend, so callers treat it as closed
    rather than sending the close.
    """
    if not isinstance(account_data, dict):
        return False
    account = account_data.get(envelope)
    if not isinstance(account, dict):
        return False
    return str(account.get("status", "")).lower() == "closed"


def rotate_service_account_api_key(
    service_account: accounts_models.ScopedServiceAccount,
):
    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for rotate_service_account_api_key: {service_account.username}"
        )
        return generate_mock_api_key_rotation_response(service_account.username)

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValueError("URL for service accounts is not configured")

    service_account_url = service_account_url.rstrip("/")
    try:
        # Before the token: a refused account never reaches the backend.
        url = account_api_url(
            service_account_url, service_account.username, "rotate-api-key"
        )
        ensure_sole_owner_of_username(service_account.username, service_account)
        api_access_token = get_service_account_api_token()
        response = httpx.put(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error(
            "Unable to rotate the API key of service account %s: %s",
            service_account.uuid,
            e,
        )
        raise


def get_scope_offering_identifiers(resource_queryset) -> list[str]:
    """Return each resource's offering backend_id, falling back to slug if not yet set.

    backend_id is only populated once a processing agent has provisioned the
    resource, so a project/customer with not-yet-provisioned resources still
    needs the slug fallback.
    """
    offering_ids = set(
        resource_queryset.values_list("offering__backend_id", "offering__slug")
    )
    return list({backend_id or slug for backend_id, slug in offering_ids})


def post_service_account_to_url(
    url: str, service_account: dict, owner_username: str = "", scope_type: str = ""
):
    try:
        api_access_token = get_service_account_api_token()
        if scope_type == "project":
            project: structure_models.Project = service_account["project"]
            customer = project.customer
            scope_name = project.name
            scope_slug = project.slug
            scope_offering_slugs = get_scope_offering_identifiers(
                project.resource_set.exclude(state=ResourceStates.TERMINATED)
            )
        elif scope_type == "customer":
            customer: structure_models.Customer = service_account["customer"]
            scope_name = customer.name
            scope_slug = customer.slug
            scope_offering_slugs = get_scope_offering_identifiers(
                resources_models.Resource.objects.exclude(
                    state=ResourceStates.TERMINATED
                ).filter(project__customer=customer)
            )
        else:
            raise ValueError(f"Unsupported service account type: {scope_type}")

        payload = {
            "ownerUsername": owner_username,
            "preferredIdentifier": service_account["preferred_identifier"],
            "email": service_account.get("email", customer.email),
            "description": service_account.get("description", ""),
            "scopeType": scope_type,
            "scopeName": scope_name,
            "scopeSlug": scope_slug,
            "scopeOfferingSlugs": scope_offering_slugs,
        }

        headers = {"Authorization": f"Bearer {api_access_token}"}
        response = httpx.post(
            url,
            json=payload,
            headers=headers,
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        logger.info("Service account has been successfully updated at %s", url)
        return response
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.error("Request to %s failed: %s", url, e)
        raise


def extract_error_details_from_httpx_error(exc: httpx.HTTPError) -> str:
    """Extract error details from an HTTPx error depending on the error type.

    Always includes the HTTP status code so a stored error_message is
    identifiable even when the backend's body is empty, unparseable, or
    just an opaque wrapper - without this, `str(exc)` on a raw
    HTTPStatusError only shows the generic "Server error '500 ...'"
    request-line text, discarding whatever detail the backend actually
    returned (or forcing a crash here if that detail isn't valid JSON).
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return str(exc)

    response = exc.response
    status_code = response.status_code
    if not response.text:
        return f"Status code: {status_code}, empty body"

    try:
        body = response.json()
    except ValueError:
        return f"Status code: {status_code}, message: {response.text}"

    message = body
    if isinstance(body, dict):
        message = body.get("detail") or body.get("message") or body

    return f"Status code: {status_code}, message: {message}"


def create_service_account(service_account: dict, owner_username: str, scope_type: str):
    """
    Makes a synchronous call to the webhook URL to create a service account.
    Raises exceptions on failure which should be handled by the viewset.
    """
    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info("Mock mode enabled for create_service_account")
        return generate_mock_service_account_creation_response(
            service_account, owner_username, scope_type
        )

    if not settings.WALDUR_CORE.get("SERVICE_ACCOUNT_USE_API"):
        return

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValueError("URL for service accounts is not configured")

    service_account_url = service_account_url.rstrip("/")

    try:
        response = post_service_account_to_url(
            service_account_url, service_account, owner_username, scope_type
        )
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        error_details = extract_error_details_from_httpx_error(exc)
        logger.error(
            "Unable to create a service account for %s",
            error_details,
        )
        raise


def close_service_account(
    service_account: accounts_models.ScopedServiceAccount,
    api_access_token: str | None = None,
):
    """
    Makes a synchronous call to the webhook URL to remove a service account.
    Raises exceptions on failure which should be handled by the caller.

    An account the backend doesn't have, or has closed already, is closed
    locally without calling close: that is the outcome being asked for, not
    an error.
    """
    # CLOSED is terminal and the FSM forbids CLOSED->CLOSED, so a repeat
    # (a project deleted after its account was closed by hand) is a no-op.
    if service_account.state == ServiceAccountState.CLOSED:
        return

    # No username: the backend never created this account, so there is
    # nothing to close there - and an empty path segment would address the
    # collection endpoint instead.
    if not service_account.username:
        _mark_service_account_closed(service_account)
        return

    # A username no backend call may carry can never be closed there either.
    # Left ERRED, the row would keep counting against max_service_accounts
    # and be retried every night, so close it here and say why.
    try:
        validate_account_username(service_account.username)
    except InvalidAccountUsername as exc:
        logger.warning(
            "Closing service account %s in Waldur only: %s", service_account.uuid, exc
        )
        _mark_service_account_closed(
            service_account, reason=f"{CLOSED_IN_WALDUR_ONLY}: {exc}"
        )
        return

    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for delete_service_account: {service_account.username}"
        )
        # Generate a response showing the account as closed before deleting
        response = generate_mock_service_account_response(service_account.username)
        response["serviceAccount"]["status"] = "closed"
        response["serviceAccount"]["disabledDate"] = datetime.datetime.now().isoformat()
        _mark_service_account_closed(service_account)
        return response

    if not settings.WALDUR_CORE.get("SERVICE_ACCOUNT_USE_API"):
        return

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValidationError("URL for service accounts is not configured")

    service_account_url = service_account_url.rstrip("/")

    try:
        ensure_sole_owner_of_username(
            service_account.username, service_account, closing=True
        )
        if api_access_token is None:
            api_access_token = get_service_account_api_token()
        existing_service_account = get_backend_account(
            service_account_url, service_account.username, api_access_token
        )
        if existing_service_account is None:
            logger.warning(
                "Service account %s not found at backend, closing locally",
                service_account.username,
            )
            _mark_service_account_closed(service_account)
            return
        if is_closed_at_backend(existing_service_account, "serviceAccount"):
            logger.info(
                "Service account %s is already closed at backend, closing locally",
                service_account.username,
            )
            _mark_service_account_closed(service_account)
            return

        url = account_api_url(service_account_url, service_account.username, "close")
        response = httpx.put(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        if response.status_code == 200:
            _mark_service_account_closed(service_account)
    except (httpx.HTTPError, ValueError) as exc:
        error_details = extract_error_details_from_httpx_error(exc)
        logger.error(
            "Unable to close the service account %s: %s",
            service_account.username,
            error_details,
        )
        service_account.set_state_erred()
        service_account.error_message = str(error_details)
        service_account.error_traceback = traceback.format_exc()
        service_account.save(
            update_fields=["state", "error_message", "error_traceback"]
        )
        raise


def _mark_service_account_closed(
    service_account: accounts_models.ScopedServiceAccount, reason: str = ""
):
    service_account.set_state_closed()
    service_account.error_message = reason
    service_account.error_traceback = ""
    service_account.save(update_fields=["state", "error_message", "error_traceback"])


def close_service_account_by_username(
    username: str, api_access_token: str | None = None
):
    """Close a service account at the backend by username alone, with no local row.

    Used when a hard project or customer delete has CASCADEd the local row
    away before the close task runs. An account the backend doesn't have, or
    has closed already, needs nothing and is not an error. One that an open
    row still claims belongs to that row's scope, not the deleted one, and is
    refused with AccountUsernameConflict.
    """
    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for close_service_account_by_username: {username}"
        )
        return

    if not settings.WALDUR_CORE.get("SERVICE_ACCOUNT_USE_API"):
        return

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValidationError("URL for service accounts is not configured")
    service_account_url = service_account_url.rstrip("/")

    # Before the token: a refused account never reaches the backend.
    validate_account_username(username)
    ensure_sole_owner_of_username(username, closing=True)
    if api_access_token is None:
        api_access_token = get_service_account_api_token()

    existing = get_backend_account(service_account_url, username, api_access_token)
    if existing is None or is_closed_at_backend(existing, "serviceAccount"):
        return

    response = httpx.put(
        account_api_url(service_account_url, username, "close"),
        headers={"Authorization": f"Bearer {api_access_token}"},
        follow_redirects=True,
        timeout=user_management_api_timeout(),
    )
    response.raise_for_status()


def get_service_account(service_account: accounts_models.ScopedServiceAccount):
    """
    Makes a synchronous call to the webhook URL to get a service account.
    Raises exceptions on failure which should be handled by the viewset.
    """
    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for get_service_account: {service_account.username}"
        )
        return generate_mock_service_account_response(service_account.username)

    if not settings.WALDUR_CORE.get("SERVICE_ACCOUNT_USE_API"):
        return

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValidationError("URL for service accounts is not configured")

    service_account_url = service_account_url.rstrip("/")

    try:
        api_access_token = get_service_account_api_token()
        url = account_api_url(service_account_url, service_account.username)
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            logger.warning("Service account %s not found", service_account.username)
            return None
        raise
    except (httpx.HTTPError, ValueError) as exc:
        logger.error(exc)
        raise


def get_course_account(
    course_account: accounts_models.CourseAccount, api_access_token: str | None = None
):
    if not settings.WALDUR_CORE.get("COURSE_ACCOUNT_USE_API"):
        return

    course_account_url = settings.WALDUR_CORE["COURSE_ACCOUNT_URL"]
    if not course_account_url:
        raise ValidationError("URL for course accounts is not configured")

    course_account_url = course_account_url.rstrip("/")
    username = course_account.user.username
    try:
        if api_access_token is None:
            api_access_token = get_course_account_api_token()
        url = account_api_url(course_account_url, username)
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            logger.warning("Course account %s not found", username)
            return None
        raise
    except (httpx.HTTPError, ValueError) as exc:
        logger.error(exc)
        raise


def update_service_account(service_account: accounts_models.ScopedServiceAccount):
    """
    Makes a synchronous call to the webhook URL to update a service account email or/and description fields.
    Raises exceptions on failure which should be handled by the viewset.
    """
    if config.ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for update_service_account: {service_account.username}"
        )
        return generate_mock_service_account_update_response(service_account)

    if not settings.WALDUR_CORE.get("SERVICE_ACCOUNT_USE_API"):
        return

    service_account_url = settings.WALDUR_CORE["SERVICE_ACCOUNT_URL"]
    if not service_account_url:
        raise ValidationError("URL for service accounts is not configured")

    service_account_url = service_account_url.rstrip("/")

    try:
        # Before the token: a refused account never reaches the backend.
        url = account_api_url(service_account_url, service_account.username)
        ensure_sole_owner_of_username(service_account.username, service_account)
        api_access_token = get_service_account_api_token()

        response = httpx.put(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
            json={
                "email": service_account.email,
                "description": service_account.description,
            },
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        error_details = extract_error_details_from_httpx_error(exc)
        logger.error(
            "Unable to update service account %s: %s",
            service_account.username,
            error_details,
        )
        service_account.set_state_erred()
        service_account.error_message = str(error_details)
        service_account.error_traceback = traceback.format_exc()
        service_account.save(
            update_fields=["state", "error_message", "error_traceback"]
        )
        raise


def post_course_account_to_url(
    url: str,
    course_account: dict,
    owner_username: str = "",
    api_access_token: str | None = None,
):
    try:
        if api_access_token is None:
            api_access_token = get_course_account_api_token()
        project: structure_models.Project = course_account["project"]
        offering_slugs = get_scope_offering_identifiers(
            project.resource_set.exclude(state=ResourceStates.TERMINATED)
        )

        payload = {
            "ownerUsername": owner_username,
            "email": course_account["email"],
            "description": course_account.get("description", ""),
            "scopeType": "project",
            "scopeName": project.name,
            "scopeSlug": project.slug,
            "scopeOfferingSlugs": offering_slugs,
            "scopeValidTo": project.end_date.isoformat(),
            "scopeValidFrom": project.start_date.isoformat()
            if project.start_date
            else project.created.date().isoformat(),
        }

        headers = {"Authorization": f"Bearer {api_access_token}"}
        response = httpx.post(
            url,
            json=payload,
            headers=headers,
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        logger.info("Course account has been successfully updated at %s", url)
        return response
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.error("Request to %s failed: %s", url, e)
        raise


def create_course_account(
    course_account: dict, owner_username: str, api_access_token: str | None = None
):
    if config.ENABLE_MOCK_COURSE_ACCOUNT_BACKEND:
        logger.info("Mock mode enabled for create_course_account")
        return generate_mock_course_account_creation_response(
            course_account, owner_username
        )

    if not settings.WALDUR_CORE.get("COURSE_ACCOUNT_USE_API"):
        return

    course_account_url = settings.WALDUR_CORE["COURSE_ACCOUNT_URL"]
    if not course_account_url:
        raise ValidationError("URL for course accounts is not configured")

    course_account_url = course_account_url.rstrip("/")

    try:
        response = post_course_account_to_url(
            course_account_url, course_account, owner_username, api_access_token
        )
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        error_details = extract_error_details_from_httpx_error(exc)
        logger.error(
            "Unable to create a course account for %s",
            error_details,
        )
        raise


def create_multiple_course_accounts(
    course_accounts_data: list[dict], owner_username: str
):
    if config.ENABLE_MOCK_COURSE_ACCOUNT_BACKEND:
        logger.info("Mock mode enabled for create_multiple_course_accounts")
        course_accounts_created = []
        for course_account_data in course_accounts_data:
            response_data = generate_mock_course_account_creation_response(
                course_account_data, owner_username
            )
            # Add email from request to the mock response for consistency
            response_data["email"] = course_account_data["email"]
            response_data["project_uuid"] = str(course_account_data["project"].uuid)
            response_data["project_name"] = course_account_data["project"].name
            course_accounts_created.append(response_data)
        return course_accounts_created

    if not settings.WALDUR_CORE.get("COURSE_ACCOUNT_USE_API"):
        return

    course_account_url = settings.WALDUR_CORE["COURSE_ACCOUNT_URL"]
    if not course_account_url:
        raise ValidationError("URL for course accounts is not configured")

    course_account_url = course_account_url.rstrip("/")
    course_accounts_created = []

    try:
        api_access_token = get_course_account_api_token()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.error("Request to %s failed: %s", course_account_url, e)
        return course_accounts_created

    for course_account_data in course_accounts_data:
        try:
            response = post_course_account_to_url(
                course_account_url,
                course_account_data,
                owner_username,
                api_access_token,
            )
            response_data = response.json()
            username = response_data["tempAccount"].get("username")
            try:
                validate_course_account_username(username)
            except InvalidAccountUsername as exc:
                discard_unusable_account(
                    username,
                    exc,
                    lambda name: close_course_account_by_username(
                        name, api_access_token
                    ),
                )
                raise
            user = core_models.User.objects.create(
                username=username,
                email=response_data["tempAccount"]["email"],
                description="Course Account",
            )
            course_account = accounts_models.CourseAccount.objects.create(
                user=user,
                email=course_account_data["email"],
                project=course_account_data["project"],
            )
            course_accounts_created.append(course_account)
        except (httpx.HTTPError, ValueError) as exc:
            logger.error(exc)

    return course_accounts_created


def course_user_in_use(
    user_id, course_account: accounts_models.CourseAccount | None = None
) -> bool:
    """Whether another open course account under a live project uses this user.

    Creating a course account reuses a Waldur user that has the backend's
    username, so several accounts can share one user and its backend account.
    Closing that, or deactivating the user, would break the other account. One
    under a removed project needs the account closed too, so it doesn't count.
    """
    others = (
        accounts_models.CourseAccount.objects.filter(user_id=user_id)
        .exclude(state=CourseAccountState.CLOSED)
        .exclude(project__is_removed=True)
    )
    if course_account is not None:
        others = others.exclude(pk=course_account.pk)
    return others.exists()


def close_course_account(
    course_account: accounts_models.CourseAccount, api_access_token: str | None = None
):
    # Already closed — nothing to do. CLOSED is terminal and the FSM forbids
    # CLOSED→CLOSED, so re-entry (e.g. via project pre_delete signal after a
    # prior manual close) would raise TransitionNotAllowed and bubble up as 500.
    if course_account.state == CourseAccountState.CLOSED:
        return

    # No backend account was ever created — nothing to close remotely.
    if course_account.user is None:
        course_account.set_state_closed()
        course_account.save(update_fields=["state"])
        return

    if course_user_in_use(course_account.user_id, course_account):
        logger.warning(
            "Closing course account %s in Waldur only: another open course "
            "account uses its user %s",
            course_account.uuid,
            course_account.user.username,
        )
        _mark_course_account_closed(
            course_account,
            deactivation_reason=None,
            reason=f"{CLOSED_IN_WALDUR_ONLY}: another open course account uses "
            f"the user {course_account.user.username!r}",
        )
        return

    # As for service accounts: a username no backend call may carry can never
    # be closed there, so close it here and say why rather than retry forever.
    try:
        validate_account_username(course_account.user.username)
    except InvalidAccountUsername as exc:
        logger.warning(
            "Closing course account %s in Waldur only: %s", course_account.uuid, exc
        )
        _mark_course_account_closed(
            course_account,
            f"Course account {course_account.uuid} closed in Waldur only",
            reason=f"{CLOSED_IN_WALDUR_ONLY}: {exc}",
        )
        return

    if config.ENABLE_MOCK_COURSE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for delete_course_account: {course_account.user.username}"
        )
        # Generate a response showing the account as closed before deleting
        response = generate_mock_course_account_response(course_account.user.username)
        response["tempAccount"]["status"] = "closed"
        response["tempAccount"]["disabledDate"] = datetime.datetime.now().isoformat()
        course_account.set_state_closed()
        course_account.save(update_fields=["state"])
        return response

    if not settings.WALDUR_CORE.get("COURSE_ACCOUNT_USE_API"):
        return

    course_account_url = settings.WALDUR_CORE["COURSE_ACCOUNT_URL"]
    if not course_account_url:
        raise ValidationError("URL for course accounts is not configured")

    course_account_url = course_account_url.rstrip("/")
    username = course_account.user.username

    try:
        if api_access_token is None:
            api_access_token = get_course_account_api_token()
        existing_course_account = get_course_account(course_account, api_access_token)
        if existing_course_account is None:
            logger.warning(
                "Course account %s not found at backend, closing locally",
                username,
            )
            _mark_course_account_closed(
                course_account,
                f"Course account {course_account.uuid} not found at backend",
            )
            return
        if is_closed_at_backend(existing_course_account, "tempAccount"):
            # Closed at the backend already, e.g. by an earlier attempt whose
            # local state was lost. Closing again would be refused there.
            logger.info(
                "Course account %s is already closed at backend, closing locally",
                username,
            )
            _mark_course_account_closed(
                course_account, f"Course account {course_account.uuid} closed"
            )
            return

        url = account_api_url(course_account_url, username, "close")
        response = httpx.put(
            url,
            headers={"Authorization": f"Bearer {api_access_token}"},
            follow_redirects=True,
            timeout=user_management_api_timeout(),
        )
        response.raise_for_status()
        if response.status_code == 200:
            _mark_course_account_closed(
                course_account, f"Course account {course_account.uuid} closed"
            )
    except (httpx.HTTPError, ValueError) as exc:
        error_details = extract_error_details_from_httpx_error(exc)
        logger.error(
            "Unable to close the course account %s: %s",
            course_account.email,
            error_details,
        )
        course_account.set_state_erred()
        course_account.error_message = str(error_details)
        course_account.error_traceback = traceback.format_exc()
        course_account.save(update_fields=["state", "error_message", "error_traceback"])
        raise


def _mark_course_account_closed(
    course_account: accounts_models.CourseAccount,
    deactivation_reason: str | None,
    reason: str = "",
):
    """Close the row and deactivate its user, unless deactivation_reason is None
    because another account still uses that user."""
    course_account.set_state_closed()
    course_account.error_message = reason
    course_account.error_traceback = ""
    course_account.save(update_fields=["state", "error_message", "error_traceback"])
    user = course_account.user
    if user and deactivation_reason is not None:
        user.is_active = False
        user.deactivation_reason = deactivation_reason
        user.save(update_fields=["is_active", "deactivation_reason"])


def close_course_account_by_username(
    username: str, api_access_token: str | None = None
):
    """Close a course account at the backend by username alone, with no local row.

    Used when the local CourseAccount row is already gone - a hard project
    or customer delete CASCADEs it away before the close task runs - but
    the backend account still needs to be closed. Unlike close_course_account,
    this never touches a CourseAccount instance or its state. An account the
    backend doesn't have, or has closed already, needs nothing and is not an
    error.
    """
    if config.ENABLE_MOCK_COURSE_ACCOUNT_BACKEND:
        logger.info(
            f"Mock mode enabled for close_course_account_by_username: {username}"
        )
        return

    if not settings.WALDUR_CORE.get("COURSE_ACCOUNT_USE_API"):
        return

    course_account_url = settings.WALDUR_CORE["COURSE_ACCOUNT_URL"]
    if not course_account_url:
        raise ValidationError("URL for course accounts is not configured")
    course_account_url = course_account_url.rstrip("/")

    # Before the token: a refused account never reaches the backend.
    validate_account_username(username)
    if api_access_token is None:
        api_access_token = get_course_account_api_token()

    existing = get_backend_account(course_account_url, username, api_access_token)
    if existing is None or is_closed_at_backend(existing, "tempAccount"):
        return

    url = account_api_url(course_account_url, username, "close")
    response = httpx.put(
        url,
        headers={"Authorization": f"Bearer {api_access_token}"},
        follow_redirects=True,
        timeout=user_management_api_timeout(),
    )
    response.raise_for_status()
