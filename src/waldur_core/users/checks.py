from django.core.checks import Error, register

from waldur_core.core.slots import missing
from waldur_core.users import utils


@register()
def users_hooks_registered(app_configs, **kwargs):
    """An installed directory app must have registered its profile provider.

    Without it, invitations create no directory profile and offerings whose
    username policy follows the directory give their accounts no username,
    without an error; this check stops that at ``migrate``.
    """
    return [
        Error(
            f"Users hook '{slot.name}' is not registered although "
            f"{slot.providing_app} is installed.",
            hint=f"Register it from {slot.providing_app}'s AppConfig.ready().",
            id="waldur.users.E001",
        )
        for slot in missing([utils.external_profile_provider])
    ]
