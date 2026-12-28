import logging
import re

from django.utils.translation import gettext_lazy as _

from waldur_core.structure.settings_groups import ProjectSettings

logger = logging.getLogger(__name__)


def get_project_name_regex_error(value):
    """Check a user-supplied project name against the configurable pattern.

    Returns an error message if ``PROJECT_NAME_REGEX`` is set and the whole name
    does not match it, otherwise ``None``. The check is intentionally applied
    only to user-facing project create/rename paths; system-generated project
    names (auto-provisioning, imports, proposal/Rancher composed names) are not
    subject to it. A malformed pattern is treated as an admin misconfiguration
    and skipped rather than blocking project creation.
    """
    project_settings = ProjectSettings.load()
    pattern = project_settings.name_regex
    if not pattern or not value:
        return None
    try:
        matches = re.fullmatch(pattern, value)
    except re.error:
        logger.warning(
            "PROJECT_NAME_REGEX is not a valid regular expression: %r", pattern
        )
        return None
    if matches:
        return None
    return project_settings.name_regex_error_message or _(
        "Project name does not match the required pattern."
    )
