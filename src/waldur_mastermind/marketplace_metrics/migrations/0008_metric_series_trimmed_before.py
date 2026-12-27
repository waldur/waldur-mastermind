from django.db import migrations, models

# The trim marks are backfilled in 0009: AddField locks metricseries until
# this migration commits, and the backfill reads every series' points.


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace_metrics", "0007_metric_definition_late_data_days"),
    ]

    operations = [
        migrations.AddField(
            model_name="metricseries",
            name="trimmed_before",
            field=models.DateTimeField(
                blank=True,
                help_text="Retention has deleted raw points of this series before this midnight; no point before it is accepted or rolled up again.",
                null=True,
            ),
        ),
    ]
