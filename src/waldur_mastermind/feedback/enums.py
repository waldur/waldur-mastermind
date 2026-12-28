from django.db import models
from django.utils.translation import gettext_lazy as _


class BackendIdImportStatuses(models.TextChoices):
    """What importing a vendor ticket id does to a report."""

    SET = "set", _("Set")
    UNCHANGED = "unchanged", _("Unchanged")
    # The report has a different id already.
    CONFLICT = "conflict", _("Conflict")
    UNKNOWN = "unknown", _("Unknown")
    INVALID = "invalid", _("Invalid")


class ExportAuthorModes(models.TextChoices):
    """What an export says about who wrote a report."""

    PSEUDONYM = "pseudonym", _("Pseudonym")
    DROP = "drop", _("Leave out")


class ExportOrganizationModes(models.TextChoices):
    """What an export says about the organizations of a report's author."""

    PSEUDONYM = "pseudonym", _("Pseudonym")
    DROP = "drop", _("Leave out")
    KEEP = "keep", _("Keep")


class ExportCommentModes(models.TextChoices):
    """Whether personal data is removed from an export's texts."""

    SCRUB = "scrub", _("Scrubbed")
    AS_WRITTEN = "as_written", _("As written")


class ExportScreenshotModes(models.TextChoices):
    """The screenshots an export includes."""

    SHAREABLE = "shareable", _("Flagged as shareable")
    NONE = "none", _("None")


class ExportTimestampModes(models.TextChoices):
    """How exact the timestamps of an export are."""

    DATE = "date", _("Date")
    DATETIME = "datetime", _("Date and time")


class ExportTriageFields(models.TextChoices):
    """Triage fields an export adds on request."""

    INTERNAL_NOTE = "internal_note", _("Internal note")
    ASSIGNEE = "assignee", _("Assignee")
    RESOLUTION_MESSAGE = "resolution_message", _("Resolution message")
