from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("checklist", "0027_question_export_alias_autofill_source")]

    operations = [
        migrations.AddField(
            model_name="question",
            name="hidden_from_applicant",
            field=models.BooleanField(
                default=False,
                help_text="Keep the question's answers from the applicant team, such as a confidential note to the call team in an evaluation form. On a section it applies to every question in it.",
            ),
        ),
    ]
