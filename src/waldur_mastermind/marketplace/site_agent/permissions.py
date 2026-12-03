"""Who may act on the marketplace's site agent."""

from waldur_core.permissions.enums import PermissionEnum
from waldur_mastermind.marketplace.catalog.permissions import (
    has_offering_admin_permission,
)


def can_update_agent_configuration(request, instance) -> bool:
    """Whether the user may change where an offering's site agent connects or
    what it runs: the trust-sensitive part of its agent configuration."""
    return has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_AGENT_CONFIGURATION, instance
    )
