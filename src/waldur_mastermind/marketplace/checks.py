from django.core.checks import Error, register

from waldur_mastermind.marketplace import hooks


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
