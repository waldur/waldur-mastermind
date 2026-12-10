# Split from 0122_call_team_scope: one table per migration, so that the
# previous release, still serving, cannot deadlock with it.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0122_call_team_scope"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="round",
            name="panel_chair",
            field=models.ForeignKey(
                blank=True,
                help_text="Panel member of the round who chairs its panel, on a call whose team is per round. Cleared when their panel member role on the round is revoked.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="round",
            name="panel_vice_chair",
            field=models.ForeignKey(
                blank=True,
                help_text="Panel member of the round who deputises for its panel chair.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
