"""Runtime settings of roles and invitations. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class RoleSettings(
    SettingsGroup,
    slug="roles",
    fieldset="Invitation settings",
    prefix="",
):
    deactivate_user_if_no_roles: bool = setting(
        default=False,
        fieldset="Authentication settings",
        help_text="Deactivate user if all roles are revoked (except staff/support)",
    )
    invitation_disable_multiple_roles: bool = setting(
        default=False,
        public=True,
        help_text="Do not allow a user to hold multiple roles within the same scope (project or organization). Applies to invitations, permission requests and direct role assignment. When enabled, users can still get roles in different scopes but cannot have multiple roles in the same scope.",
    )
    only_one_project_manager: bool = setting(
        default=False,
        public=True,
        help_text="If true, a project may have at most one active project manager (PROJECT.MANAGER).",
    )
