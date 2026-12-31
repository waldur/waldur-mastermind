from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0097_customer_membership_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="membership_review_enabled",
            field=models.BooleanField(
                blank=True,
                help_text="Review project members every quarter. Empty follows the organization.",
                null=True,
            ),
        ),
    ]
