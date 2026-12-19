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


class LogLevel:
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"

    CHOICES = (
        (DEBUG, "Debug"),
        (INFO, "Info"),
        (WARNING, "Warning"),
        (ERROR, "Error"),
        (CRITICAL, "Critical"),
    )

    VALUES = [val for (val, _) in CHOICES]


class AgentServiceState:
    ACTIVE = 1
    IDLE = 2
    ERROR = 3

    CHOICES = ((ACTIVE, "Active"), (IDLE, "Idle"), (ERROR, "Error"))

    VALUES = [val for (_, val) in CHOICES]


class AgentHealthProblems:
    """Why an agent cannot be relied on to recover what it missed."""

    OUTDATED = "outdated"
    SILENT = "silent"
    UNKNOWN_VERSION = "unknown_version"

    CHOICES = (
        (OUTDATED, "Outdated"),
        (SILENT, "Silent"),
        (UNKNOWN_VERSION, "Unknown version"),
    )
