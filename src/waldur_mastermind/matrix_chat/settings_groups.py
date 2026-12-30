"""Runtime settings of Matrix chat. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_mastermind.matrix_chat.enums import ExternalLoginMethods


@dataclass(frozen=True)
class MatrixSettings(
    SettingsGroup,
    slug="matrix-chat",
    fieldset="Matrix chat",
    prefix="MATRIX_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable Matrix chat integration.",
    )
    chat_notifications_enabled: bool = setting(
        default=False,
        public=True,
        help_text="Notify members of chat activity: in-app toasts, desktop notifications "
        "and the chat mail. The mail also needs its notification type "
        "(matrix_chat.chat_digest) enabled. Nothing is recorded for the mail "
        "while this is off. Notifications while Waldur is closed also need push "
        "notifications (PUSH_NOTIFICATIONS_ENABLED).",
    )
    auto_create_project_rooms: bool = setting(
        default=False,
        help_text="Automatically create a Matrix room for every newly created project. "
        "Off by default; existing projects are backfilled with the "
        "provision_matrix_rooms management command.",
    )
    tokens_managed_by: str = setting(
        default="",
        help_text="Set to 'deployment' by the init_matrix_settings management command to "
        "record that the appservice tokens come from the deployment's own "
        "secret and are re-seeded on every sync. While it is set, the Setup "
        "wizard refuses to rotate them, because the rotation would be reverted "
        "at the next deploy while the homeserver kept the old registration. "
        "Blank means the deployment was configured by hand and the wizard owns "
        "the tokens. Clear it when the deployment stops seeding Matrix, so the "
        "wizard can rotate them again.",
    )
    history_export_enabled: bool = setting(
        default=False,
        help_text="Enable periodic history export of Matrix rooms.",
    )
    export_media: bool = setting(
        default=False,
        help_text="Include media files when exporting Matrix room history.",
    )
    history_export_retention_days: int = setting(
        default=90,
        help_text="Days to keep Matrix room history exports, files included, before they "
        "are deleted. Each room's newest completed export is kept regardless of "
        "age. Set to 0 or less to keep them forever.",
    )
    ticket_context_messages: int = setting(
        default=20,
        help_text="How many messages the !ticket bot command reads as its context: the "
        "latest of its thread, or the replied-to message and those before it.",
    )
    ticket_draft_ttl_minutes: int = setting(
        default=15,
        help_text="Minutes a support ticket draft made by the !ticket bot command can be "
        "sent before it expires; its content is then erased.",
    )
    chat_mail_morning_hour: int = setting(
        default=8,
        min_value=0,
        max_value=23,
        help_text="Hour of the day, 0 to 23 in UTC, of the daily chat mail check for "
        "members at email level All: unread messages alone are mailed then.",
    )
    user_id_format: str = setting(
        default="username",
        help_text="Format for generating Matrix user IDs: username, uuid, or email_local. "
        "Applies only to users provisioned afterwards; existing users keep their "
        "Matrix ID.",
    )
    external_login_method: str = setting(
        default=ExternalLoginMethods.NONE.value,
        public=True,
        choices=ExternalLoginMethods.choices,
        help_text="How users sign in to an external Matrix client such as Element: "
        "'none' (Waldur offers no external sign-in), 'password' (for testing "
        "and sites without an identity provider: users generate a password in "
        "Waldur; needs the Waldur bot to be a homeserver admin), or 'oidc' "
        "(single sign-on configured on the homeserver; use this in production). "
        "Switching away from 'password' revokes no generated password and signs "
        "out no external client; to refuse password logins, set "
        "login_with_password = false on the homeserver.",
    )
    sso_registration_method: str = setting(
        default="",
        help_text="With MATRIX_EXTERNAL_LOGIN_METHOD 'oidc': the registration method of "
        "the Waldur users who sign in to Waldur through the identity provider "
        "the homeserver's single sign-on uses, i.e. that identity provider's "
        "name in Waldur, such as 'keycloak'. Waldur gives a Matrix account only "
        "to those users, because the homeserver signs in any subject of that "
        "provider to the account its claim names. While blank, no user is "
        "given a Matrix account.",
    )


@dataclass(frozen=True)
class MatrixHomeserverSettings(
    SettingsGroup,
    slug="matrix-homeserver",
    fieldset="Matrix chat",
    prefix="MATRIX_",
):
    """Where the homeserver is, Waldur's name on it, and what the two sign in to each
    other with.
    """

    homeserver_url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="Matrix homeserver base URL, e.g. https://matrix.example.com",
    )
    homeserver_public_url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="Matrix homeserver URL used by browser clients. Falls back to "
        "MATRIX_HOMESERVER_URL when blank. Set this when the homeserver is "
        "reachable from servers and browsers at different addresses (e.g. a "
        "Docker-internal name vs. a public Caddy-proxied URL).",
    )
    homeserver_domain: str = setting(
        default="",
        help_text="Matrix homeserver domain name, e.g. matrix.example.com",
    )
    appservice_sender_localpart: str = setting(
        default="waldur-bot",
        help_text="Localpart for the appservice bot user.",
    )
    appservice_as_token: str = setting(
        default="",
        secret=True,
        help_text="Application service token for authenticating to the homeserver.",
    )
    appservice_hs_token: str = setting(
        default="",
        secret=True,
        help_text="Homeserver token for authenticating webhook requests.",
    )
    user_registration_secret: str = setting(
        default="",
        secret=True,
        help_text="Registration token the homeserver requires for sign-up (its "
        "registration_token). With zero-touch setup it is also the homeserver's "
        "registration_shared_secret, which can create homeserver admins. "
        "Protect it like the appservice tokens.",
    )


@dataclass(frozen=True)
class LivekitSettings(
    SettingsGroup,
    slug="matrix-livekit",
    fieldset="Matrix chat",
    prefix="MATRIX_LIVEKIT_",
):
    key: str = setting(
        default="",
        help_text="LiveKit API key for the call SFU.",
    )
    secret: str = setting(
        default="",
        secret=True,
        help_text="LiveKit API secret used to mint admin and call tokens.",
    )
    url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="Internal LiveKit base URL. Falls back to http://livekit:7880 when blank.",
    )
    public_url: str = setting(
        default="",
        help_text="Public LiveKit signaling URL that browsers connect to for calls, "
        "e.g. wss://matrix.example.org. Waldur issues call tokens only when "
        "this and the LiveKit key and secret are set.",
    )
