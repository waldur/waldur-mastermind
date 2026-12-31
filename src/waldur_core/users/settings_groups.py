"""Runtime settings of invitations, of matching users and of SCIM. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.core.enums import UserAttributes
from waldur_core.users.enums import ScimMatchAttributes
from waldur_core.users.validators import validate_scim_match_attribute


@dataclass(frozen=True)
class UserAccountSettings(
    SettingsGroup,
    slug="user-accounts",
    fieldset="Invitation settings",
    prefix="",
):
    """How a person gets an account: by invitation, or matched by email."""

    enable_strict_check_accepting_invitation: bool = setting(
        default=False,
        help_text="If true, the email of the user accepting an invitation must match the "
        "invitation's (ignoring case), with no exceptions: staff accepting for a "
        "named user cannot bypass it with allow_email_mismatch. If false, users "
        "may accept with another address of their own, and staff accepting for a "
        "named user with a different address must pass allow_email_mismatch.",
    )
    invitation_reminder_hours_before_expiration: int = setting(
        default=72,
        help_text="How many hours before a pending invitation expires its reminder email "
        "is sent. Each invitation gets at most one reminder, and none once it "
        "has expired. No reminder is sent if this is not shorter than the "
        "invitation lifetime. Set to 0 to disable reminders.",
    )
    invitation_allowed_fields: tuple[str, ...] = setting(
        default=(
            UserAttributes.FULL_NAME.value,
            UserAttributes.ORGANIZATION.value,
            UserAttributes.JOB_TITLE.value,
        ),
        choices=UserAttributes.choices,
        public=True,
        help_text="Fields that can be provided in invitations for email personalization. These are NOT copied to user profile. "
        "A civil number also limits the invitation to the user who has it; "
        "it is ignored, and not asked for, unless it is listed here.",
    )
    oidc_matchmaking_by_email: bool = setting(
        default=False,
        fieldset="Authentication settings",
        help_text="If true, when OIDC login fails to find a user by the primary lookup field, "
        "attempt a secondary lookup by email before creating a new user. "
        "On successful email match, the user's primary lookup field is updated to the OIDC claim value. "
        "An email the user set themselves (a self-service email change) is not matched; "
        "a login that finds only such an account is refused, and staff setting the email makes it matchable.",
    )


@dataclass(frozen=True)
class ScimPushSettings(
    SettingsGroup,
    slug="scim-push",
    fieldset="SCIM Entitlements (outbound push)",
    prefix="SCIM_",
):
    """Entitlements that Waldur sends to an identity provider."""

    membership_sync_enabled: bool = setting(
        default=False,
        help_text="Enable SCIM entitlement synchronization to external identity provider.",
    )
    api_url: str = setting(default="", help_text="Base URL of the SCIM API service.")
    api_key: str = setting(
        default="", secret=True, help_text="SCIM API key for X-API-Key header."
    )
    urn_namespace: str = setting(
        default="", help_text="URN namespace for SCIM entitlements."
    )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_url and self.urn_namespace and self.api_key)


@dataclass(frozen=True)
class ScimInboundSettings(
    SettingsGroup,
    slug="scim-inbound",
    fieldset="SCIM Identity Provider",
    prefix="SCIM_INBOUND_",
):
    """Users and groups that an identity provider sends to Waldur."""

    enabled: bool = setting(
        default=False,
        help_text="Enable inbound SCIM 2.0 service provider at /scim/v2/. Allows external "
        "identity providers (Okta, Entra ID, Keycloak) to provision users and groups.",
    )
    source_name: str = setting(
        default="scim:default",
        help_text="Source label written to User.attribute_sources for inbound SCIM writes. "
        "Used by the multi-source attribute merge to track ownership.",
    )
    allowed_attributes: tuple[str, ...] = setting(
        default=(
            UserAttributes.FIRST_NAME.value,
            UserAttributes.LAST_NAME.value,
            UserAttributes.EMAIL.value,
            UserAttributes.ORGANIZATION.value,
            UserAttributes.AFFILIATIONS.value,
        ),
        choices=UserAttributes.choices,
        help_text="User attributes settable via inbound SCIM.",
    )
    ssh_keys_enabled: bool = setting(
        default=False,
        help_text="Allow inbound SCIM to manage user SSH public keys via the sshPublicKeys "
        "attribute of the Waldur User extension. When enabled, SCIM is authoritative: "
        "a full-replace (PUT / PATCH replace) that omits a key deletes it, including "
        "keys the user added via the UI. Off by default because SSH keys grant access.",
    )
    match_waldur_attribute: str = setting(
        key="SCIM_USER_MATCH_WALDUR_ATTRIBUTE",
        default=ScimMatchAttributes.USERNAME.value,
        choices=ScimMatchAttributes.choices,
        validator=validate_scim_match_attribute,
        help_text="Waldur user attribute that links an inbound SCIM user to an existing "
        "account. Must be username or an enabled identifying attribute. With "
        "username, new accounts are named after the matched value.",
    )
    match_scim_attribute: str = setting(
        key="SCIM_USER_MATCH_SCIM_ATTRIBUTE",
        default="userName",
        help_text="SCIM attribute holding the value matched against "
        "SCIM_USER_MATCH_WALDUR_ATTRIBUTE, e.g. userName, emails, or an extension "
        "path such as urn:mace:surf.nl:sram:scim:extension:User.eduPersonUniqueId.",
    )


@dataclass(frozen=True)
class ScimPullSettings(
    SettingsGroup,
    slug="scim-pull",
    fieldset="SCIM Identity Provider",
    prefix="SCIM_PULL_",
):
    """User attributes that Waldur fetches from an identity provider."""

    api_url: str = setting(
        default="",
        help_text="Base URL for outbound SCIM pull (fetching user attributes from an external IdP).",
    )
    api_key: str = setting(
        default="", secret=True, help_text="Bearer token for outbound SCIM pull."
    )
    source_name: str = setting(
        default="scim:pull",
        help_text="Source label written to User.attribute_sources for attributes pulled from a remote SCIM directory.",
    )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_url and self.api_key)
