"""What the site agents behind an offering can carry out, as they reported it.

An agent reports the capabilities of each processor's backend when it
registers the processor, on every start. What Waldur knows is therefore the
running agent, not the agent version Waldur shipped with: an agent older than
a capability reports nothing and is treated as lacking it.
"""

from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace_site_agent import enums, models

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


def _carries_out_releases(offering: catalog_models.Offering) -> bool:
    """Whether every processor that handles the offering's orders reports the
    capability, and at least one is registered."""
    reported = list(
        models.AgentProcessor.objects.filter(
            service__identity__offering=offering,
            service__mode__in=enums.ORDER_SERVICE_MODES,
        ).values_list("capabilities", flat=True)
    )
    return bool(reported) and all(
        enums.ProcessorCapabilities.RELEASE_CHANGES in (capabilities or [])
        for capabilities in reported
    )


def get_release_change_refusal(
    offering: catalog_models.Offering,
) -> "StrOrPromise | None":
    """Why the agents of ``offering`` cannot carry out release changes, or None.

    The agent completes update orders on its own. One whose backend does not
    move a resource between releases would mark a release change done without
    making it, and Waldur would record a release the resource does not run.
    Customers see the reason.
    """
    if _carries_out_releases(offering):
        return None
    return _(
        "The site agent of this offering does not report support for release "
        "changes, so the release of an existing resource cannot be changed."
    )


def get_release_advisory(offering: catalog_models.Offering) -> str | None:
    """Warn a provider whose agent does not deliver the releases they publish.

    An order that names a release is still taken: the release is what the
    customer asked for, and the provider may deliver it themselves.
    """
    if _carries_out_releases(offering):
        return None
    return _(
        "The site agent of this offering does not report the %(capability)s "
        "capability. Customers can order a release, but the agent does not "
        "install it: make sure each new resource runs the release its order "
        "names. Customers cannot change the release of an existing resource. "
        "If the agent's backend supports releases, also turn on "
        "release_changes_enabled in the agent's settings; until then the agent "
        "fails orders that name a release. Site agent 1.0.8 fails them for any "
        "backend without release support: use a later version."
    ) % {"capability": enums.ProcessorCapabilities.RELEASE_CHANGES}
