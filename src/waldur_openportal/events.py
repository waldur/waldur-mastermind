"""What the OpenPortal backends found out about a user's access to an
allocation.

The backends publish these (``waldur_core.core.events``) right after they
create or delete the association that records it. ``marketplace_openportal``
and ``marketplace_openportal_remote`` subscribe in the transaction to create or
drop the matching offering user, so it changes together with the association,
as it did when these were signals.

The events carry the instances. Nothing is published under
``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_core.core.models import User
    from waldur_openportal.models import Allocation, RemoteAllocation


@dataclasses.dataclass(frozen=True, kw_only=True)
class AssociationCreated:
    """The user was given an account on the allocation."""

    allocation: "Allocation"
    user: "User"


@dataclasses.dataclass(frozen=True, kw_only=True)
class AssociationDeleted:
    """The user's account on the allocation was removed."""

    allocation: "Allocation"
    user: "User"


@dataclasses.dataclass(frozen=True, kw_only=True)
class RemoteAssociationCreated:
    """The user was given an account on the remote allocation."""

    allocation: "RemoteAllocation"
    user: "User"


@dataclasses.dataclass(frozen=True, kw_only=True)
class RemoteAssociationDeleted:
    """The user's account on the remote allocation was removed."""

    allocation: "RemoteAllocation"
    user: "User"
