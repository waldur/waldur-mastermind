from django.db import migrations, models

import waldur_core.media.validators


class Migration(migrations.Migration):
    dependencies = [("proposal", "0150_alter_stepcontribution_review")]

    operations = [
        migrations.AddField(
            model_name="proposal",
            name="contact_emails",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Comma-separated email addresses copied on every mail to the applicant about the proposal, while its call asks for them (field_contact_emails).",
                max_length=640,
                validators=[waldur_core.media.validators.validate_notification_emails],
            ),
        ),
    ]
