"""What the site agents behind an offering can carry out, as they reported it.

An agent reports the capabilities of each processor's backend when it
registers the processor, on every start. What Waldur knows is therefore the
running agent, not the agent version Waldur shipped with: an agent older than
a capability reports nothing and is treated as lacking it.
"""

from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace_site_agent import enums, models


def get_release_refusal(offering: catalog_models.Offering) -> str | None:
    """Why the agents of ``offering`` cannot carry out release changes, or None.

    The agent completes update orders on its own. One whose backend does not
    move a resource between releases would mark a release change done without
    making it, so every processor that handles the offering's orders has to
    report the capability, and at least one has to be registered.
    """
    reported = (
        list(
            models.AgentProcessor.objects.filter(
                service__identity__offering=offering,
                service__mode__in=enums.ORDER_SERVICE_MODES,
            ).values_list("capabilities", flat=True)
        )
        if offering.pk
        else []
    )
    if reported and all(
        enums.ProcessorCapabilities.RELEASE_CHANGES in (capabilities or [])
        for capabilities in reported
    ):
        return None
    return _(
        "The site agent of this offering does not report support for release "
        "changes, so it would complete them without making them. Releases can "
        "be turned on once every agent processing its orders reports the "
        "%(capability)s capability."
    ) % {"capability": enums.ProcessorCapabilities.RELEASE_CHANGES}
