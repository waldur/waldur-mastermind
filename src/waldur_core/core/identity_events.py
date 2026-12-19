"""What an identity provider told Waldur about a user.

``UserIdentitySynced`` is published (``waldur_core.core.events``) once a user's
attributes have been refreshed from an identity provider: after an OIDC login
(``waldur_auth_social``) and after a SCIM pull (``waldur_core.users.scim``).
Unlike ``post_save`` on ``User`` it fires only when identity data arrived,
which is the moment claims may have changed. Optional apps hook in here rather
than being imported from the authentication code, which must keep working
when they are not installed:

- ``waldur_autoprovisioning`` grants the projects and roles its rules give,
  in the transaction, as the signal receiver it replaces did;
- ``waldur_openstack`` queues the sync of the user's federated tenant access,
  on commit.

It lives in ``waldur_core.core``, beside the dispatcher, because neither
subscriber depends on ``waldur_core.users``. The event carries the instance.
Nothing is published under ``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_core.core.models import User


@dataclasses.dataclass(frozen=True, kw_only=True)
class UserIdentitySynced:
    """``source`` names the identity provider; ``created`` is whether this
    sync created the account."""

    user: "User"
    source: str
    created: bool
