from django.db import models

from waldur_mastermind.marketplace.enums import SupportBackendType  # noqa: F401


class ProviderHelpdeskBackendTypes(models.TextChoices):
    BASIC = "basic", "Basic (built-in)"
    EMAIL = "email", "Email"
    ATLASSIAN = "atlassian", "Atlassian JIRA"
    ZAMMAD = "zammad", "Zammad"
    SMAX = "smax", "SMAX"


class ProviderSupportUserRoles(models.TextChoices):
    AGENT = "agent", "Agent"
    MANAGER = "manager", "Manager"


class IssueLinkTypes(models.TextChoices):
    RELATED = "related", "Related"
    BLOCKED_BY = "blocked_by", "Blocked by"
    DUPLICATES = "duplicates", "Duplicates"


class TemplateIssueTypes(models.TextChoices):
    INFORMATIONAL = "INFORMATIONAL", "Informational"
    SERVICE_REQUEST = "SERVICE_REQUEST", "Service request"
    CHANGE_REQUEST = "CHANGE_REQUEST", "Change request"
    INCIDENT = "INCIDENT", "Incident"


class IssueStatusTypes(models.IntegerChoices):
    RESOLVED = 0, "Resolved"
    CANCELED = 1, "Canceled"


class SupportWebhookEvent(models.IntegerChoices):
    ISSUE_UPDATE = 2, "jira:issue_updated"
    ISSUE_DELETE = 4, "jira:issue_deleted"
    COMMENT_CREATE = 5, "comment_created"
    COMMENT_UPDATE = 6, "comment_updated"
    COMMENT_DELETE = 7, "comment_deleted"


JIRA_WEBHOOK_EVENT_MAP = {label: value for value, label in SupportWebhookEvent.choices}


class ZammadArticleTypes(models.TextChoices):
    """The article types of Zammad, by its names."""

    EMAIL = "email", "email"
    PHONE = "phone", "phone"
    WEB = "web", "web"
    NOTE = "note", "note"
    SMS = "sms", "sms"
    CHAT = "chat", "chat"
    FAX = "fax", "fax"
    TWITTER_STATUS = "twitter status", "twitter status"
    TWITTER_DIRECT_MESSAGE = "twitter direct-message", "twitter direct-message"
    FACEBOOK_FEED_POST = "facebook feed post", "facebook feed post"
    FACEBOOK_FEED_COMMENT = "facebook feed comment", "facebook feed comment"
    TELEGRAM_PERSONAL_MESSAGE = "telegram personal-message", "telegram personal-message"


class AtlassianAuthMethods(models.TextChoices):
    API_TOKEN = "api_token", "API Token (Cloud)"
    PERSONAL_ACCESS_TOKEN = "personal_access_token", "Personal Access Token (Server)"
    BASIC = "basic", "Basic Authentication"
    OAUTH2_CLIENT_CREDENTIALS = (
        "oauth2_client_credentials",
        "OAuth 2.0 client credentials (Cloud service account)",
    )
