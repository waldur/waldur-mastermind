from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0350_software_catalog_push_and_availability"),
    ]

    operations = [
        migrations.AddField(
            model_name="softwarecatalog",
            name="pushed",
            field=models.BooleanField(
                default=False,
                editable=False,
                help_text="Whether this catalog was created by push_catalog",
            ),
        ),
    ]
