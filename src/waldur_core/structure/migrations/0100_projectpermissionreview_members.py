from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0099_customerpermissionreview_members"),
    ]

    operations = [
        migrations.AddField(
            model_name="projectpermissionreview",
            name="confirmed_members",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="projectpermissionreview",
            name="due_email_sent",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="projectpermissionreview",
            name="overdue_email_sent",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="projectpermissionreview",
            name="removed_members",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
