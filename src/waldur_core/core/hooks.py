"""Extension hooks allowing higher layers to plug into ``waldur_core.core``.

``waldur_core.core`` sits in the ``kernel`` layer and must not import from
``tenancy`` (e.g. ``waldur_core.structure``, ``waldur_core.users``,
``waldur_core.changelog``) or higher layers. Higher-layer apps register
typed providers or callbacks in their ``AppConfig.ready()`` hooks.

Security- and visibility-related hooks fail closed when unregistered.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from django.db.models import Model


@dataclass(frozen=True)
class TenancyProvider:
    """Capabilities supplied by ``waldur_core.structure`` to kernel apps."""

    get_customer_model: "Callable[[], type[Model]]"
    get_project_model: "Callable[[], type[Model]]"
    filter_visible_users: Callable[[Any, Any], Any]
    filter_queryset_for_user: Callable[[Any, Any], Any]
    get_connected_customers: Callable[..., Any]
    get_connected_projects: Callable[..., Any]
    filter_customer_by_ip_address: Callable[[str | None], Any]


_tenancy_provider: TenancyProvider | None = None
_scim_match_attribute_validator: Callable[[str], None] | None = None
_changelog_version_populator: (
    Callable[[dict, str, Callable[[], str | None]], None] | None
) = None
_notifications_registry: dict | None = None


def register_tenancy_provider(provider: TenancyProvider) -> None:
    """Register the tenancy provider (called by ``StructureConfig.ready()``)."""
    global _tenancy_provider
    _tenancy_provider = provider


def get_customer_model() -> "type[Model] | None":
    if _tenancy_provider is None:
        return None
    return _tenancy_provider.get_customer_model()


def get_project_model() -> "type[Model] | None":
    if _tenancy_provider is None:
        return None
    return _tenancy_provider.get_project_model()


def filter_visible_users(queryset, user):
    if _tenancy_provider is None:
        return queryset.none()
    return _tenancy_provider.filter_visible_users(queryset, user)


def filter_queryset_for_user(queryset, user):
    if _tenancy_provider is None:
        return queryset.none()
    return _tenancy_provider.filter_queryset_for_user(queryset, user)


def get_connected_customers(user, role=None):
    if _tenancy_provider is None:
        return set()
    return _tenancy_provider.get_connected_customers(user, role)


def get_connected_projects(user, role=None):
    if _tenancy_provider is None:
        return set()
    return _tenancy_provider.get_connected_projects(user, role)


def filter_customer_by_ip_address(user_ip: str | None):
    if _tenancy_provider is None:
        return set()
    return _tenancy_provider.filter_customer_by_ip_address(user_ip)


def register_scim_match_attribute_validator(
    validator: Callable[[str], None] | None,
) -> None:
    """Register validator for ``SCIM_USER_MATCH_WALDUR_ATTRIBUTE``."""
    global _scim_match_attribute_validator
    _scim_match_attribute_validator = validator


def validate_scim_match_attribute(attribute: str) -> None:
    if _scim_match_attribute_validator is None:
        raise ValueError("SCIM match attribute validation is not available.")
    _scim_match_attribute_validator(attribute)


def register_changelog_version_populator(
    populator: Callable[[dict, str, Callable[[], str | None]], None] | None,
) -> None:
    """Register callback populating changelog fields on ``/api/version/``."""
    global _changelog_version_populator
    _changelog_version_populator = populator


def populate_changelog_version_fields(
    response_data: dict,
    current_version: str,
    fallback_latest_tag: Callable[[], str | None],
) -> bool:
    """Invoke the registered changelog version populator, if any.

    Returns ``True`` when handled by a registered populator, ``False`` otherwise.
    """
    if _changelog_version_populator is None:
        return False
    _changelog_version_populator(response_data, current_version, fallback_latest_tag)
    return True


def register_notifications(notifications: dict | None) -> None:
    """Register the notification metadata registry (called by ``StructureConfig``)."""
    global _notifications_registry
    _notifications_registry = notifications


def get_notifications() -> dict:
    if _notifications_registry is None:
        return {}
    return _notifications_registry
