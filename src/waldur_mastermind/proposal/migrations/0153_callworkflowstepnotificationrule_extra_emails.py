from django.db import migrations, models

import waldur_core.media.validators


class Migration(migrations.Migration):
    dependencies = [("proposal", "0152_callproposalfieldconfig_field_contact_emails")]

    operations = [
        migrations.AddField(
            model_name="callworkflowstepnotificationrule",
            name="extra_emails",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Comma-separated email addresses copied on every mail the rule sends, whatever its audience: a mailbox that does not change from one proposal to the next.",
                max_length=640,
                validators=[waldur_core.media.validators.validate_notification_emails],
            ),
        ),
    ]
