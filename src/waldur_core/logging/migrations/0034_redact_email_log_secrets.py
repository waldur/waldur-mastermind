"""Remove the secrets that the email log kept before sensitive notifications
were stored redacted: invitation, approval, email change, reviewer invitation,
feedback and unsubscribe links, and the generated password of an approved
invitation.

The patterns are copied here rather than imported, so that this migration
keeps doing what it did when it was written.
"""

import re

from django.db import migrations
from django.db.models import Q

REDACTED = "[removed]"

# A link that carries a secret has one of these in its path. They are
# matched without a leading slash: before HOMEPORT_URL was joined with a
# slash, a URL without a trailing one gave links such as
# ``https://portal.example.cominvitation/<uuid>/``.
SECRET_PATHS = [
    "invitation/",
    "invitation_approve/",
    "invitation_reject/",
    "user_email_change/",
    "reviewer-invitation/",
    "chat-email/unsubscribe/",
    "support/feedback/?token=",
]

# Each URL is one token up to whitespace or a delimiter, so a body is scanned
# once, however long a run without spaces is.
URL = re.compile(r"https?://[^\s<>\"']+")

# The generated password of an approved invitation.
PASSWORD = re.compile(r"(Your password is )\S+")

# Rows without one of these are not read.
MARKERS = [*SECRET_PATHS, "Your password is "]


def _redact_url(match):
    url = match.group(0)
    return REDACTED if any(path in url for path in SECRET_PATHS) else url


def redact(text):
    text = URL.sub(_redact_url, text)
    return PASSWORD.sub(r"\1" + REDACTED, text)


def redact_email_log(apps, schema_editor):
    EmailLog = apps.get_model("logging", "EmailLog")
    candidates = Q()
    for marker in MARKERS:
        candidates |= Q(body__contains=marker)
    changed = []
    for row in EmailLog.objects.filter(candidates).only("id", "body").iterator():
        body = redact(row.body)
        if body != row.body:
            row.body = body
            changed.append(row)
        if len(changed) >= 500:
            EmailLog.objects.bulk_update(changed, ["body"])
            changed = []
    if changed:
        EmailLog.objects.bulk_update(changed, ["body"])


class Migration(migrations.Migration):
    dependencies = [
        ("logging", "0033_event_affected_user_index"),
    ]

    operations = [
        migrations.RunPython(redact_email_log, migrations.RunPython.noop),
    ]
