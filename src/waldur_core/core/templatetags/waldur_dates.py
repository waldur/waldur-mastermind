"""Dates and times in mails, with their zone.

A mail is rendered in the deployment's TIME_ZONE, while the portal shows a
time in its reader's own zone: a time written without a zone is read as local
time and is wrong by the difference. ``datetime_tz`` writes the zone.

The library is a template builtin (``TEMPLATES[...]["OPTIONS"]["builtins"]``),
used without ``{% load %}``: a call's own wording of a mail starts from the
shipped template and renders in a sandbox that refuses ``load``
(``waldur_mastermind.proposal.notification_overrides``).
"""

import datetime

from django import template
from django.utils import dateformat, timezone

register = template.Library()

DATETIME_FORMAT = "Y-m-d H:i T"
DATE_FORMAT = "Y-m-d"


@register.filter
def datetime_tz(value):
    """A datetime as ``2026-10-06 10:24 UTC``, in the current time zone; a
    date as ``2026-10-06``. Anything else, such as "no cut-off", is kept as
    it is, and nothing renders as nothing.

    A naive datetime is read in the current time zone, as Django reads one
    under ``USE_TZ``.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, datetime.datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value)
        return dateformat.format(timezone.localtime(value), DATETIME_FORMAT)
    if isinstance(value, datetime.date):
        return dateformat.format(value, DATE_FORMAT)
    return value
