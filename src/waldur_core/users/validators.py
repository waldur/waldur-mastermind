"""Checks of runtime settings. Imported while Django settings load: no models here."""

from django.core.exceptions import ValidationError

from waldur_core.core.settings_groups import UserProfileSettings
from waldur_core.users.enums import ScimMatchAttributes

# Every account has them; they cannot be switched off.
ALWAYS_ENABLED = frozenset({ScimMatchAttributes.USERNAME, ScimMatchAttributes.EMAIL})


def validate_scim_match_attribute(name: str) -> None:
    """Refuse a user attribute that inbound SCIM users may not be matched by.

    Matching links SCIM identities to existing accounts. The choices of the setting
    are the attributes that identify a person; the one used must also be enabled.
    """
    if name in ALWAYS_ENABLED:
        return
    if name not in UserProfileSettings.load().enabled_user_profile_attributes:
        raise ValidationError(
            f"{name!r} is not an enabled user attribute "
            "(see ENABLED_USER_PROFILE_ATTRIBUTES)."
        )
