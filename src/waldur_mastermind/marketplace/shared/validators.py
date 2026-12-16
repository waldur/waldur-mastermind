"""Value checks with no domain knowledge, shared by marketplace serializers."""

import re

from django.core.exceptions import ValidationError

_POSIX_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]+")


def validate_posix_path(value, field):
    if value and (not _POSIX_PATH_RE.fullmatch(value) or ".." in value):
        raise ValidationError(
            f"{field} must be an absolute path containing only letters, digits, "
            "'_', '-', '.' and '/', with no '..'."
        )
    return value
