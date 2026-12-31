from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0098_project_membership_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="customerpermissionreview",
            name="confirmed_members",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="customerpermissionreview",
            name="removed_members",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
