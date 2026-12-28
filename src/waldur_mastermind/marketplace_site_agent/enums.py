from django.db import models
from django.utils.translation import gettext_lazy as _

# Re-exported. Defined in marketplace.enums next to the User-Agent mark
# ``waldur-site-agent-<mode>``, so the service mode and the request that
# refreshes usage reporting stay the same word. A quiet report service is
# waiting for the provider's next accounting run, so the idle check skips it.
from waldur_mastermind.marketplace.enums import (
    REPORT_SERVICE_MODE as REPORT_SERVICE_MODE,
)

# The service modes that process orders: polling and event-driven.
ORDER_PROCESS_SERVICE_MODE = "order_process"
EVENT_PROCESS_SERVICE_MODE = "event_process"
ORDER_SERVICE_MODES = (ORDER_PROCESS_SERVICE_MODE, EVENT_PROCESS_SERVICE_MODE)


class ProcessorCapabilities:
    """What an agent processor reports its backend can carry out."""

    # The backend moves a resource to another release of its offering.
    RELEASE_CHANGES = "release_changes"


class LogLevel(models.TextChoices):
    DEBUG = "DEBUG", "Debug"
    INFO = "INFO", "Info"
    WARNING = "WARNING", "Warning"
    ERROR = "ERROR", "Error"
    CRITICAL = "CRITICAL", "Critical"


class AgentServiceState(models.IntegerChoices):
    ACTIVE = 1, "Active"
    IDLE = 2, "Idle"
    ERROR = 3, "Error"


class AgentHealthProblems(models.TextChoices):
    """Why an agent cannot be relied on to recover what it missed."""

    OUTDATED = "outdated", "Outdated"
    SILENT = "silent", "Silent"
    UNKNOWN_VERSION = "unknown_version", "Unknown version"


class ResourceSyncStatuses(models.TextChoices):
    """How the periodic sync of an offering's resources is doing."""

    UP_TO_DATE = "up_to_date", _("Up to date")
    BEHIND = "behind", _("Behind")
    STALLED = "stalled", _("Stalled")
    NOT_SERVED = "not_served", _("Not served")


class ConfigChangeSections(models.TextChoices):
    """Sections of a change, in the order changes are listed."""

    OFFERING = "offering"
    ROLE = "role"
    SETTING = "setting"
    BACKEND_SETTING = "backend_setting"
    COMPONENT = "component"
    POLICY = "policy"


class ConfigChangeKinds(models.TextChoices):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class AgentProcessModes(models.TextChoices):
    """The modes a site agent process runs in (waldur_site_agent AgentMode)."""

    ORDER_PROCESS = "order_process"
    REPORT = "report"
    MEMBERSHIP_SYNC = "membership_sync"
    EVENT_PROCESS = "event_process"
