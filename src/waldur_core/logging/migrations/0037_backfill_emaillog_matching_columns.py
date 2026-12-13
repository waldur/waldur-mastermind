"""Fill in the folded recipients and the secret flag of the email log rows
written before EmailLog.save() set them (waldur/waldur-mastermind#1646).

The table is never purged, so it is updated in id ranges, each committed on
its own, by SQL alone: no row is read into Python. The markers are copied
here rather than imported, so that this migration keeps doing what it did
when it was written; a row with a marker added later is flagged by a new
migration.
"""

from django.db import migrations

BATCH_SIZE = 5000

ASCII_UPPERCASE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
ASCII_LOWERCASE = "abcdefghijklmnopqrstuvwxyz"

# waldur_core.core.utils.SECRET_MARKERS when this was written.
MARKERS = [
    "[removed]",
    "invitation/",
    "invitation_approve/",
    "invitation_reject/",
    "user_email_change/",
    "reviewer-invitation/",
    "chat-email/unsubscribe/",
    "support/feedback/?token=",
    "Your password is ",
]


def backfill_sql():
    # strpos, not LIKE: "_" in a marker would match any character.
    secret = " OR ".join(
        "strpos(subject, %s) > 0 OR strpos(body, %s) > 0" for _ in MARKERS
    )
    sql = (
        "UPDATE logging_emaillog SET "
        "recipients_folded = ARRAY("
        "SELECT DISTINCT translate(recipient, %s, %s) "
        "FROM unnest(emails) AS recipient), "
        f"may_carry_secret = ({secret}) "
        "WHERE id >= %s AND id < %s"
    )
    params = [ASCII_UPPERCASE, ASCII_LOWERCASE]
    for marker in MARKERS:
        params += [marker, marker]
    return sql, params


def backfill(connection, batch_size=BATCH_SIZE):
    sql, params = backfill_sql()
    with connection.cursor() as cursor:
        cursor.execute("SELECT min(id), max(id) FROM logging_emaillog")
        first, last = cursor.fetchone()
        if first is None:
            return
        for start in range(first, last + 1, batch_size):
            cursor.execute(sql, [*params, start, start + batch_size])


def backfill_email_log(apps, schema_editor):
    backfill(schema_editor.connection)


class Migration(migrations.Migration):
    # Each batch commits on its own; a rerun redoes the same updates.
    atomic = False

    dependencies = [
        ("logging", "0036_matched_notification_seen"),
    ]

    operations = [
        migrations.RunPython(backfill_email_log, migrations.RunPython.noop),
    ]
