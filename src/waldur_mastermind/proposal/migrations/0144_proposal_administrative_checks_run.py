from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("proposal", "0143_administrative_checks")]

    operations = [
        migrations.AddField(
            model_name="proposal",
            name="administrative_checks_run",
            field=models.PositiveIntegerField(
                default=0,
                editable=False,
                help_text="Number of the latest run of the administrative checks to start on this proposal. Only that run stores its results.",
            ),
        ),
    ]
