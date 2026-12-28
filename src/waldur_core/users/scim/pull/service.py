"""Service-level helpers for the on-demand outbound SCIM pull.

Reuses the shared mapping module + ``update_user_attributes_from_source`` so
pulled attributes participate in the same multi-source provenance bookkeeping
as everything else.
"""

from __future__ import annotations

import logging

from waldur_core.core import events as domain_events
from waldur_core.core import identity_events
from waldur_core.core.models import User
from waldur_core.core.user_attributes import update_user_attributes_from_source
from waldur_core.users.scim.pull.client import ScimError, ScimPullClient
from waldur_core.users.scim.server.mapping import (
    scim_to_waldur_payload,
    set_scim_external_id,
)
from waldur_core.users.settings_groups import ScimInboundSettings, ScimPullSettings

logger = logging.getLogger(__name__)


class ScimPullConfigError(Exception):
    """Raised when SCIM_PULL_API_URL / API_KEY are not configured."""


def build_pull_client() -> ScimPullClient:
    pull = ScimPullSettings.load()
    if not pull.is_configured:
        raise ScimPullConfigError(
            "SCIM_PULL_API_URL and SCIM_PULL_API_KEY must be set in the settings."
        )
    return ScimPullClient(
        api_url=pull.api_url,
        api_key=pull.api_key,
    )


def pull_user_attributes(
    user: User,
    *,
    client: ScimPullClient | None = None,
    source: str | None = None,
) -> set[str]:
    """Fetch a single user's SCIM record and merge it into ``user``.

    Returns the set of Waldur User fields that were actually changed.
    Raises ``ScimError`` if the remote returns a non-2xx response.
    Returns an empty set when the remote has no matching user.
    """
    if client is None:
        client = build_pull_client()
    source = source or ScimPullSettings.load().source_name or "scim:pull"

    remote = client.get_user_by_username(user.username)
    if remote is None:
        logger.info(
            "SCIM pull: remote has no user with userName=%s; skipping.",
            user.username,
        )
        return set()

    payload = scim_to_waldur_payload(remote)
    allowed = set(ScimInboundSettings.load().allowed_attributes)
    changed = update_user_attributes_from_source(
        user, payload, source=source, allowed_fields=allowed
    )

    external_id = remote.get("externalId")
    if external_id:
        set_scim_external_id(user, str(external_id), source=source)
        user.save(update_fields=["attribute_sources"])
        changed = changed | {"externalId"}

    # Same hook the OIDC login path uses, so a pull refreshes claim-derived
    # roles rather than only attributes.
    domain_events.publish(
        identity_events.UserIdentitySynced(user=user, source=source, created=False)
    )

    return changed


__all__ = [
    "ScimError",
    "ScimPullConfigError",
    "build_pull_client",
    "pull_user_attributes",
]
