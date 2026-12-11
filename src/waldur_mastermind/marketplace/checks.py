from django.core.checks import Error, register

from waldur_core.core.slots import Slot, missing
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.catalog.options import k8s_sites

# The kernel's hooks, and the ports a domain declares for an app above the
# marketplace (the OpenStack side of the Kubernetes site checks).
SLOTS: tuple[Slot, ...] = (*hooks.SLOTS, *k8s_sites.SLOTS)


def missing_providers() -> list[tuple[str, str]]:
    """``(slot, app)`` for each slot whose app is installed but never filled it."""
    return [(slot.name, slot.providing_app) for slot in missing(SLOTS)]


@register()
def marketplace_hooks_registered(app_configs, **kwargs):
    """Every installed app that backs a marketplace hook must have registered it.

    The hooks fall back to a harmless-looking default when nothing is
    registered: a renewal that bills nothing, a discount of zero, a validation
    that passes. Those defaults are only right when the app is absent; an
    installed app whose ``ready()`` did not register means a broken deployment,
    which this check stops at ``migrate`` instead of letting it bill wrongly.
    """
    return [
        Error(
            f"Marketplace hook '{provider}' is not registered although "
            f"{app} is installed.",
            hint=f"Register it from {app}'s AppConfig.ready().",
            id="waldur.marketplace.E001",
        )
        for provider, app in missing_providers()
    ]
