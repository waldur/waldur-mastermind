"""Runtime settings of the OpenPortal integration. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_openportal.enums import MembershipSyncModes

OPENPORTAL_MEMBERSHIP_SYNC_MODE_CHOICES = MembershipSyncModes.choices


@dataclass(frozen=True)
class MembershipSyncSettings(
    SettingsGroup,
    slug="openportal-membership-sync",
    fieldset="Project",
    prefix="OPENPORTAL_MEMBERSHIP_SYNC_",
):
    mode: str = setting(
        default=MembershipSyncModes.INVITATION.value,
        choices=OPENPORTAL_MEMBERSHIP_SYNC_MODE_CHOICES,
        help_text="How to add a user to a project when an OpenPortal award lists them as "
        "a member. "
        "'invitation': create a pending invitation, so the user accepts, agrees "
        "to the terms and is provisioned locally before gaining access. "
        "'direct': create the account if it does not exist and grant the role "
        "immediately. "
        "A pending invitation is reported back to the allocating portal as a "
        "member either way, so the award reaches a consistent state without "
        "waiting for the user to act.",
    )
