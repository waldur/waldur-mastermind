from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0091_project_end_date_help_text"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="allow_project_invitations_before_start",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "When enabled, project invitations are sent and can be accepted "
                    "before the project's start date. Turning this on sends "
                    "invitations that are already waiting. Turning it off does not "
                    "withdraw invitations already sent. Resource orders still wait "
                    "for the start date. An invitation sent early stays valid until "
                    "the invitation lifetime has passed after the start date."
                ),
            ),
        ),
    ]
