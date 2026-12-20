from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("proposal", "0151_proposal_contact_emails")]

    operations = [
        migrations.AddField(
            model_name="callproposalfieldconfig",
            name="field_contact_emails",
            field=models.CharField(
                choices=[
                    ("hidden", "Hidden"),
                    ("optional", "Optional"),
                    ("required", "Required"),
                ],
                default="hidden",
                max_length=10,
            ),
        ),
    ]
