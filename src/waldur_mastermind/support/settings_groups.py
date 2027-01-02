"""Runtime settings of the service desk. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_mastermind.support.enums import ZammadArticleTypes


@dataclass(frozen=True)
class BuiltInDeskSettings(
    SettingsGroup,
    slug="built-in-service-desk",
    fieldset="Service desk integration settings",
    prefix="WALDUR_SUPPORT_",
):
    auto_assign: bool = setting(
        default=False,
        public=True,
        help_text="Enable automatic assignment of tickets to support users.",
    )
    auto_assign_strategy: str = setting(
        default="least_loaded",
        public=True,
        help_text="Strategy for auto-assignment. Possible values: least_loaded, round_robin.",
    )
    sla_enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable SLA deadline tracking for the basic support backend.",
    )
    sla_response_hours: int = setting(
        default=4,
        public=True,
        help_text="SLA deadline for first response in hours.",
    )
    sla_resolution_hours: int = setting(
        default=24,
        public=True,
        help_text="SLA deadline for issue resolution in hours.",
    )


@dataclass(frozen=True)
class AtlassianConnectionSettings(
    SettingsGroup,
    slug="atlassian-connection",
    fieldset="Atlassian settings",
    prefix="ATLASSIAN_",
):
    """Where Atlassian is, and how the two sign in to each other."""

    api_url: str = setting(
        default="https://example.com/",
        kind=SettingKind.URL,
        help_text="Atlassian API server URL",
    )
    username: str = setting(
        default="USERNAME",
        help_text="Username for access user",
    )
    password: str = setting(
        default="PASSWORD",
        secret=True,
        help_text="Password for access user",
    )
    email: str = setting(
        default="",
        kind=SettingKind.EMAIL,
        help_text="Email for access user",
    )
    token: str = setting(
        default="",
        secret=True,
        help_text="Token for access user",
    )
    personal_access_token: str = setting(
        default="",
        secret=True,
        help_text="Personal Access Token for user",
    )
    oauth2_client_id: str = setting(
        default="",
        secret=True,
        help_text="OAuth 2.0 Client ID",
    )
    oauth2_client_secret: str = setting(
        default="",
        secret=True,
        help_text="OAuth 2.0 Client Secret. With the client ID set, Waldur obtains and renews "
        "access tokens itself (client credentials grant).",
    )
    oauth2_access_token: str = setting(
        default="",
        secret=True,
        help_text="OAuth 2.0 Access Token",
    )
    oauth2_token_type: str = setting(
        default="Bearer",
        help_text="OAuth 2.0 Token Type",
    )
    verify_ssl: bool = setting(
        default=True,
        help_text="Toggler for SSL verification",
    )
    webhook_shared_secret: str = setting(
        key="JIRA_WEBHOOK_SHARED_SECRET",
        default="",
        secret=True,
        help_text="Shared secret expected in the X-Webhook-Secret header of inbound "
        "JIRA webhook deliveries. If empty, authentication is not enforced "
        "and the receiver accepts unauthenticated requests (legacy "
        "behavior). Configure your JIRA automation/webhook to send the "
        "same value to enable authentication.",
    )


@dataclass(frozen=True)
class AtlassianSettings(
    SettingsGroup,
    slug="atlassian",
    fieldset="Atlassian settings",
    prefix="ATLASSIAN_",
):
    """How tickets are kept in Atlassian: no secrets, as it is read often."""

    project_id: str = setting(
        default="",
        help_text="Service desk ID or key",
    )
    default_offering_issue_type: str = setting(
        default="Service Request",
        help_text="Issue type used for request-based item processing.",
    )
    excluded_attachment_types: str = setting(
        default="",
        help_text="Comma-separated list of file extensions not allowed for attachment.",
    )
    affected_resource_field: str = setting(
        default="",
        help_text="Affected resource field name",
    )
    description_template: str = setting(
        default="",
        help_text="Template for issue description",
    )
    summary_template: str = setting(
        default="",
        help_text="Template for issue summary",
    )
    impact_field: str = setting(
        default="Impact",
        help_text="Impact field name",
    )
    organisation_field: str = setting(
        default="",
        help_text="Organization field name",
    )
    resolution_sla_field: str = setting(
        default="",
        help_text="Resolution SLA field name",
    )
    project_field: str = setting(
        default="",
        help_text="Project field name",
    )
    reporter_field: str = setting(
        default="Original Reporter",
        help_text="Reporter field name",
    )
    caller_field: str = setting(
        default="Caller",
        help_text="Caller field name",
    )
    sla_field: str = setting(
        default="Time to first response",
        help_text="SLA field name",
    )
    linked_issue_type: str = setting(
        default="Relates",
        help_text="Type of linked issue field name",
    )
    satisfaction_field: str = setting(
        default="Customer satisfaction",
        help_text="Customer satisfaction field name",
    )
    request_feedback_field: str = setting(
        default="Request feedback",
        help_text="Request feedback field name",
    )
    template_field: str = setting(
        default="",
        help_text="Template field name",
    )
    waldur_backend_id_field: str = setting(
        default="customfield_10200",
        help_text="Waldur backend ID custom field ID (fallback when field lookup by name fails)",
    )
    custom_issue_field_mapping_enabled: bool = setting(
        default=True,
        help_text="Should extra issue field mappings be applied",
    )
    shared_username: bool = setting(
        default=False,
        help_text="Is Service Desk username the same as in Waldur",
    )
    use_old_api: bool = setting(
        default=False,
        help_text="Toggler for legacy API usage.",
    )
    # Atlassian settings
    map_waldur_users_to_servicedesk_agents: bool = setting(
        default=False,
        help_text="Toggler for mapping between waldur user and service desk agents.",
    )


@dataclass(frozen=True)
class ZammadConnectionSettings(
    SettingsGroup,
    slug="zammad-connection",
    fieldset="Zammad settings",
    prefix="ZAMMAD_",
):
    api_url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="Zammad API server URL. For example <https://localhost:8080/>",
    )
    token: str = setting(
        default="",
        secret=True,
        help_text="Authorization token.",
    )
    webhook_shared_secret: str = setting(
        default="",
        secret=True,
        help_text="Secret that proves a webhook delivery comes from Zammad. Enter "
        "the same value in Zammad as the webhook's HMAC signature token. A "
        "proxy may send it in the X-Webhook-Secret header instead. "
        "If empty, authentication is not "
        "enforced and the receiver accepts unauthenticated requests "
        "(legacy behavior).",
    )


@dataclass(frozen=True)
class ZammadSettings(
    SettingsGroup,
    slug="zammad",
    fieldset="Zammad settings",
    prefix="ZAMMAD_",
):
    group: str = setting(
        default="",
        help_text="The name of the group to which the ticket will be added. "
        "If not specified, the first group will be used.",
    )
    article_type: str = setting(
        default=ZammadArticleTypes.EMAIL.value,
        choices=ZammadArticleTypes.choices,
        help_text="Type of a comment.",
    )
    comment_marker: str = setting(
        default="Created by Waldur",
        help_text="Marker for comment. "
        "Used for separating comments made via Waldur from natively added "
        "comments.",
    )
    comment_prefix: str = setting(
        default="User: {name}",
        help_text="Comment prefix with user info.",
    )
    comment_cooldown_duration: int = setting(
        default=5,
        help_text="Time in minutes. "
        "Time in minutes while comment deletion is available "
        "<https://github.com/zammad/zammad/issues/2687/>, "
        "<https://github.com/zammad/zammad/issues/3086/>",
    )


@dataclass(frozen=True)
class SmaxConnectionSettings(
    SettingsGroup,
    slug="smax-connection",
    fieldset="SMAX settings",
    prefix="SMAX_",
):
    api_url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="SMAX API server URL. For example <https://localhost:8080/>",
    )
    tenant_id: str = setting(
        default="",
        help_text="User tenant ID.",
    )
    login: str = setting(
        default="",
        help_text="Authorization login.",
    )
    password: str = setting(
        default="",
        secret=True,
        help_text="Authorization password.",
    )
    verify_ssl: bool = setting(
        default=True,
        help_text="Toggler for SSL verification",
    )
    certificate: str = setting(
        default="",
        kind=SettingKind.TEXT,
        help_text="Custom CA certificate (PEM format) used to verify the TLS connection "
        "to the SMAX server. When set, it overrides the default CA bundle. "
        "Ignored if SSL verification is disabled.",
    )
    webhook_shared_secret: str = setting(
        default="",
        secret=True,
        help_text="Shared secret expected in the X-Webhook-Secret header of inbound "
        "SMAX webhook deliveries. If empty, authentication is not enforced "
        "and the receiver accepts unauthenticated requests (legacy "
        "behavior).",
    )


@dataclass(frozen=True)
class SmaxSettings(
    SettingsGroup,
    slug="smax",
    fieldset="SMAX settings",
    prefix="SMAX_",
):
    organisation_field: str = setting(
        default="",
        help_text="Organization field name.",
    )
    project_field: str = setting(
        default="",
        help_text="Project field name.",
    )
    affected_resource_field: str = setting(
        default="",
        help_text="Resource field name.",
    )
    requests_offering: str = setting(
        default="",
        help_text="Requests offering code for all issues.",
    )
    seconds_to_wait: int = setting(
        default=1,
        help_text="Duration in seconds of delay between pull user attempts.",
    )
    times_to_pull: int = setting(
        default=10,
        help_text="The maximum number of attempts to pull user from backend.",
    )
    creation_source_name: str = setting(
        default="",
        help_text="Creation source name.",
    )
