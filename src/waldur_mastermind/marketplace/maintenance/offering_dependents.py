"""What maintenance refuses to have changed under it, for the actions that would
change the offering (``marketplace.dependents``).

Registered in ``MarketplaceConfig.ready()``.
"""

from django.utils.translation import gettext as _

from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.enums import MaintenanceState

from . import models


def provider(change, obj, user=None):
    if change != dependents.Changes.OFFERING_MOVED:
        return None
    # The announcement stays with the old provider and would no longer count
    # for the offering: its cluster would be released in mid-maintenance.
    if (
        not models.MaintenanceAnnouncementOffering.objects.of_own_provider()
        .filter(
            offering=obj,
            maintenance__state__in=(
                MaintenanceState.SCHEDULED,
                MaintenanceState.IN_PROGRESS,
            ),
        )
        .exists()
    ):
        return None
    return dependents.Dependent(
        _(
            "Offering %s cannot be moved while maintenance of it is scheduled or "
            "in progress. Finish the maintenance or unlink the offering first."
        )
        % obj.name,
        blocks_staff=True,
    )
