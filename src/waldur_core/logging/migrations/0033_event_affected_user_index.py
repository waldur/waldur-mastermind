from django.db import migrations


class Migration(migrations.Migration):
    """Index the user an event affects, as `log_event_user` indexes its actor.

    Partial: most events affect no one, and only those that do are indexed.
    Built without blocking event writes: the event table can be large. A
    concurrent build that fails leaves an invalid index behind, which IF NOT
    EXISTS would then take for a built one; it is dropped first instead.
    """

    atomic = False

    dependencies = [
        ("logging", "0032_event_id_created_index"),
    ]

    operations = [
        migrations.RunSQL(
            sql="DROP INDEX CONCURRENTLY IF EXISTS log_event_affected_user",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            sql=(
                "CREATE INDEX CONCURRENTLY log_event_affected_user "
                "ON logging_event ((context->>'affected_user_uuid')) "
                "WHERE (context->>'affected_user_uuid') IS NOT NULL"
            ),
            reverse_sql="DROP INDEX CONCURRENTLY IF EXISTS log_event_affected_user",
        ),
    ]
