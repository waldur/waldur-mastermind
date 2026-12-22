from django.db import models
from django.utils.translation import gettext_lazy as _


class AssistantEnabledRoles(models.TextChoices):
    """Who may use the AI assistant."""

    DISABLED = "disabled", "Disabled"
    STAFF = "staff", "Staff users"
    STAFF_AND_SUPPORT = "staff_and_support", "Staff and support users"
    ALL = "all", "All users"
    ANONYMOUS = "anonymous", "All users including anonymous"


class FeedbackCategory(models.TextChoices):
    """Valid categories for negative assistant-message feedback."""

    INACCURATE = "inaccurate", _("Inaccurate")
    INCOMPLETE = "incomplete", _("Incomplete")
    MISUNDERSTOOD = "misunderstood", _("Misunderstood")
    SLOW_OR_FAILED = "slow_or_failed", _("Slow or failed")
    OTHER = "other", _("Other")
