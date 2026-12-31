from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0096_unescape_html_cleaned_text"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="membership_review_emails",
            field=models.BooleanField(
                default=False,
                help_text="Email reviewers when a membership review is due and when it is overdue.",
            ),
        ),
        migrations.AddField(
            model_name="customer",
            name="membership_review_enabled",
            field=models.BooleanField(
                default=False,
                help_text="Every quarter, the people who may remove members of a project confirm who still belongs to it. A project's own setting wins.",
            ),
        ),
        migrations.AddField(
            model_name="customer",
            name="membership_review_popup",
            field=models.BooleanField(
                default=True,
                help_text="Show a due membership review as a pop-up when a reviewer opens the project, once per session.",
            ),
        ),
    ]
