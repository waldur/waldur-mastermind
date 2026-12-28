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


class PendingActionKinds(models.TextChoices):
    """What can wait for the user."""

    CONSUMER_ORDER = "consumer_order"
    PROVIDER_ORDER = "provider_order"
    JOIN_REQUEST = "join_request"
    PROPOSAL_TASK = "proposal_task"
    EXPIRING_ROLE = "expiring_role"
    OVERDUE_INVOICE = "overdue_invoice"


class UncheckedReasons(models.TextChoices):
    """Why a kind of pending action was not checked, or checked only in part."""

    CONCEALED = "concealed", "hidden by a portal setting"
    TOKEN_PERMISSION = "token_permission", "the access token lacks the permission"
    TOKEN_PERMISSION_PARTIAL = (
        "token_permission_partial",
        "checked only in part, the access token lacks a permission",
    )
    TOKEN_BOUND = "token_bound", "the access token is bound to particular objects"
