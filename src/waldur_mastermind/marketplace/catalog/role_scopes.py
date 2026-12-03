"""Where a role of an offering is held, as catalog sees it.

An offering's roles (its profile's roles, made available through
``RoleAvailability``) are granted on objects other domains own: the offering's
resources (``resources``) and their resource projects (``resource_projects``).
catalog decides which roles an offering has; when one leaves, it revokes the
grants on every scope registered here.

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


_scopes: list[RoleScope] = []


def register(scope: RoleScope) -> None:
    _scopes.append(scope)


def all_scopes() -> list[RoleScope]:
    return list(_scopes)
