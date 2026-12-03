"""Where a role of an offering is held, as catalog sees it.

An offering's roles (its profile's roles, made available through
``RoleAvailability``) are granted on objects other domains own: the offering's
resources (``resources``) and their resource projects (``resource_projects``).
catalog decides which roles an offering has; when one leaves, it revokes the
grants on every scope registered here, and before a role is made for a scope,
it asks that scope whether the offering can give roles on it.

The domains register their scopes from ``MarketplaceConfig.ready()``, so
catalog imports none of them.
"""

from typing import Protocol

from django.db import models


class RoleScope(Protocol):
    @property
    def model(self) -> type[models.Model]:
        """The model a role of the offering is granted on."""

    def offering_object_ids(self, offering) -> list[int]:
        """The ids of the offering's objects a role may be granted on."""

    def unavailable_reason(self, offering) -> str | None:
        """Why the offering cannot have roles on this scope, or None."""


_scopes: list[RoleScope] = []


def register(scope: RoleScope) -> None:
    _scopes.append(scope)


def all_scopes() -> list[RoleScope]:
    return list(_scopes)


def for_model(model_class) -> RoleScope | None:
    """The registered scope of ``model_class``, if any."""
    return next((scope for scope in _scopes if scope.model is model_class), None)
