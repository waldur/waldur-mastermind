import django.contrib.postgres.indexes
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations


class Migration(migrations.Migration):
    """Built after the backfill and without blocking mail: the email log is
    never purged and can be large.

    A concurrent build that fails leaves an invalid index behind, which would
    stop a retry; it is dropped first.
    """

    atomic = False

    dependencies = [
        ("logging", "0037_backfill_emaillog_matching_columns"),
    ]

    operations = [
        migrations.RunSQL(
            sql="DROP INDEX CONCURRENTLY IF EXISTS logging_emaillog_rcpt_gin",
            reverse_sql=migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="emaillog",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["recipients_folded"], name="logging_emaillog_rcpt_gin"
            ),
        ),
    ]
