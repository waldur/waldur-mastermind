from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Built without blocking the sync's writes: the history table can be large."""

    atomic = False

    dependencies = [
        ("policy", "0018_alter_slurmcommandhistory_options_and_more"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="slurmcommandhistory",
            index=models.Index(
                fields=["policy", "resource", "-executed_at"],
                name="slurm_cmd_hist_newest_idx",
            ),
        ),
    ]
