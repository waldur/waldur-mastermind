from django.apps import apps
from django.core.checks import Error, register

from waldur_core.core.slots import has_app_listener
from waldur_mastermind.invoices import hooks
from waldur_mastermind.invoices import signals as invoices_signals
from waldur_mastermind.marketplace.usage import models as usage_models


@register()
def invoices_hooks_registered(app_configs, **kwargs):
    """Every installed app that backs an invoices hook must have registered it.

    Without the promotions provider resources are billed without their campaign
    discount; without the policy provider estimated-cost policies are not
    snapshotted into the invoice. Both fail silently, so a missing registration
    is stopped here.
    """
    return [
        Error(
            f"Invoices hook '{provider}' is not registered although "
            f"{app} is installed.",
            hint=f"Register it from {app}'s AppConfig.ready().",
            id="waldur.invoices.E001",
        )
        for provider, app in hooks.missing_providers()
    ]


# Signals invoices sends that an installed app must act on: without policy's
# listener, billed usage triggers no usage policy.
REQUIRED_LISTENERS = (
    (
        "component_usage_billed",
        invoices_signals.component_usage_billed,
        usage_models.ComponentUsage,
        "waldur_mastermind.policy",
    ),
)


@register()
def invoices_signal_listeners_connected(app_configs, **kwargs):
    """Every installed app that acts on an invoices signal must listen to it."""
    return [
        Error(
            f"Invoices signal '{name}' has no listener although {app} is installed.",
            hint=f"Connect it from {app}'s AppConfig.ready().",
            id="waldur.invoices.E002",
        )
        for name, signal, sender, app in REQUIRED_LISTENERS
        if apps.is_installed(app) and not has_app_listener(signal, sender, app)
    ]
