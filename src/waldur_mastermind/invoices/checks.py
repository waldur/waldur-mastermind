from django.core.checks import Error, register

from waldur_mastermind.invoices import hooks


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
