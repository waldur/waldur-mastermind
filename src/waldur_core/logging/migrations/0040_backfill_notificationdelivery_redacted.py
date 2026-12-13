"""Mark the notification records written before ``redacted`` was set as
redacted where a stored part shows the marker a removed secret leaves
(waldur/waldur-mastermind#1656).

The table can be large, so it is updated in id ranges, each committed on its
own, by SQL alone: no row is read into Python. The marker is copied here
rather than imported, so that this migration keeps doing what it did when it
was written.
"""

from django.db import migrations

BATCH_SIZE = 5000

# waldur_core.core.utils.REDACTED when this was written.
REDACTED = "[removed]"

# strpos, not LIKE: "[" and "_" are no wildcards to it.
SQL = (
    "UPDATE logging_notificationdelivery SET redacted = TRUE "
    "WHERE id >= %s AND id < %s AND NOT redacted AND ("
    "strpos(subject, %s) > 0 OR strpos(body_text, %s) > 0 "
    "OR strpos(body_html, %s) > 0)"
)


def backfill(connection, batch_size=BATCH_SIZE):
    with connection.cursor() as cursor:
        cursor.execute("SELECT min(id), max(id) FROM logging_notificationdelivery")
        first, last = cursor.fetchone()
        if first is None:
            return
        for start in range(first, last + 1, batch_size):
            cursor.execute(
                SQL, [start, start + batch_size, REDACTED, REDACTED, REDACTED]
            )


def backfill_redacted(apps, schema_editor):
    backfill(schema_editor.connection)


class Migration(migrations.Migration):
    # Each batch commits on its own; a rerun finds nothing left to do.
    atomic = False

    dependencies = [
        ("logging", "0039_notificationdelivery_redacted"),
    ]

    operations = [
        migrations.RunPython(backfill_redacted, migrations.RunPython.noop),
    ]
