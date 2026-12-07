from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Built without blocking event writes: the event table can be large.

    A concurrent build that fails leaves an invalid index behind, which would
    stop a retry; it is dropped first.
    """

    atomic = False

    dependencies = [
        ("logging", "0031_eventconsumer_ephemeral"),
    ]

    operations = [
        migrations.RunSQL(
            sql="DROP INDEX CONCURRENTLY IF EXISTS logging_event_id_created_idx",
            reverse_sql=migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="event",
            index=models.Index(
                fields=["id"],
                include=["created", "event_type"],
                name="logging_event_id_created_idx",
            ),
        ),
    ]
