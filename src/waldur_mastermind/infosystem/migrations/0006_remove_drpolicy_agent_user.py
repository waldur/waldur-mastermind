from django.db import migrations


class Migration(migrations.Migration):
    """The DR service is now whoever holds the DR service role on the
    infosystem, so the policy no longer names a user."""

    dependencies = [
        ("infosystem", "0005_disaster_recovery"),
    ]

    operations = [
        migrations.RemoveField(model_name="drpolicy", name="agent_user"),
    ]
