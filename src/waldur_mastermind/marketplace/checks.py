from django.apps import apps
from django.core.checks import Error, register

from waldur_core.core.slots import has_app_listener
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace import signals as marketplace_signals
from waldur_mastermind.marketplace.resources import models as resources_models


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
        for provider, app in hooks.missing_providers()
    ]


# Signals marketplace sends that an installed app must act on. A signal nobody
# hears is as silent as an unregistered hook: no agent learns of a grace period,
# no policy lifts a restriction the new limits no longer warrant.
REQUIRED_LISTENERS = (
    (
        "resource_grace_period_changed",
        marketplace_signals.resource_grace_period_changed,
        resources_models.Resource,
        "waldur_mastermind.marketplace_site_agent",
    ),
    (
        "resource_limits_updated",
        marketplace_signals.resource_limits_updated,
        resources_models.Resource,
        "waldur_mastermind.policy",
    ),
)


@register()
def marketplace_signal_listeners_connected(app_configs, **kwargs):
    """Every installed app that acts on a marketplace signal must listen to it."""
    return [
        Error(
            f"Marketplace signal '{name}' has no listener although {app} is installed.",
            hint=f"Connect it from {app}'s AppConfig.ready().",
            id="waldur.marketplace.E002",
        )
        for name, signal, sender, app in REQUIRED_LISTENERS
        if apps.is_installed(app) and not has_app_listener(signal, sender, app)
    ]
