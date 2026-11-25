import re

from django.db import migrations, models

# As drim.durations parses them: "30s", "30m", "4h", "2d" or plain seconds,
# positive and at most ten years.
DURATION = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$")
UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
MAX_SECONDS = 10 * 365 * 86400


def to_seconds(value):
    match = DURATION.match((value or "").lower())
    if not match:
        return None
    seconds = int(match.group(1)) * UNIT_SECONDS[match.group(2)]
    return seconds if 0 < seconds <= MAX_SECONDS else None


def convert(apps, schema_editor):
    DRPolicy = apps.get_model("infosystem", "DRPolicy")
    for policy in DRPolicy.objects.all():
        policy.rpo_seconds = to_seconds(policy.rpo)
        policy.rto_seconds = to_seconds(policy.rto)
        policy.save(update_fields=["rpo_seconds", "rto_seconds"])


class Migration(migrations.Migration):
    dependencies = [
        ("infosystem", "0006_remove_drpolicy_agent_user"),
    ]

    operations = [
        migrations.AddField(
            model_name="drpolicy",
            name="rpo_seconds",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Recovery point objective: the newest package may be this old.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="drpolicy",
            name="rto_seconds",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Recovery time objective: how long a recovery may take.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="drpolicy",
            name="rpo_breach_reported_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # A value that is not a duration is dropped: it never meant anything
        # the portal could check.
        migrations.RunPython(convert, migrations.RunPython.noop),
        migrations.RemoveField(model_name="drpolicy", name="rpo"),
        migrations.RemoveField(model_name="drpolicy", name="rto"),
    ]
