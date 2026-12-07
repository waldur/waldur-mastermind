from django.db import migrations


def unrated_to_null(apps, schema_editor):
    """A review not rated yet had a summary score of 0. A call's scale may
    now start at 0, so an unrated review has none instead."""
    Review = apps.get_model("proposal", "Review")
    Review.objects.filter(summary_score=0).update(summary_score=None)


def null_to_unrated(apps, schema_editor):
    Review = apps.get_model("proposal", "Review")
    Review.objects.filter(summary_score__isnull=True).update(summary_score=0)


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0112_review_score_decimal"),
    ]

    operations = [
        migrations.RunPython(unrated_to_null, reverse_code=null_to_unrated),
    ]
