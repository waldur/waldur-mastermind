from django.db import models


class SupportBackendType(models.TextChoices):
    BASIC = "basic", "Basic"
    ATLASSIAN = "atlassian", "Atlassian"
    ZAMMAD = "zammad", "Zammad"
    SMAX = "smax", "SMAX"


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
