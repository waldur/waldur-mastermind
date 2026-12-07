from django.db import migrations, models


class Migration(migrations.Migration):
    # The review table on its own: one migration per table keeps the call and
    # review locks in separate transactions.
    dependencies = [
        ("proposal", "0111_call_review_score_scale"),
    ]

    operations = [
        migrations.AlterField(
            model_name="review",
            name="criteria_scores",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="The reviewer's score per criterion of the step the review is given in, on its call's review scale, keyed by criterion UUID.",
            ),
        ),
        migrations.AlterField(
            model_name="review",
            name="summary_score",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                help_text="The review's overall score on its call's review scale; null until rated. When the step has criteria, it is their weighted average, rounded half up to the nearest score of the scale.",
                max_digits=5,
                null=True,
            ),
        ),
    ]
