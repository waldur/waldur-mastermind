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
