from django.db import migrations

BATCH = 1000


def forget_notifications_never_sent(apps, schema_editor):
    """Take "notify" out of the log entries written so far.

    The mail had no template and was not registered, so none was sent. Left in
    place, the entries would keep the owners from being notified for the rest
    of the billing period, which may have no end.
    """
    Log = apps.get_model("policy", "SlurmPolicyEvaluationLog")
    entries = Log.objects.filter(actions_taken__contains="notify")
    last_pk = 0
    while True:
        batch = list(
            entries.filter(pk__gt=last_pk)
            .order_by("pk")
            .only("pk", "actions_taken")[:BATCH]
        )
        if not batch:
            return
        for entry in batch:
            entry.actions_taken = [
                action for action in entry.actions_taken if action != "notify"
            ]
        Log.objects.bulk_update(batch, ["actions_taken"])
        last_pk = batch[-1].pk


class Migration(migrations.Migration):
    dependencies = [("policy", "0022_correct_remote_flag_records")]

    operations = [
        migrations.RunPython(
            forget_notifications_never_sent,
            migrations.RunPython.noop,
            elidable=True,
        ),
    ]
