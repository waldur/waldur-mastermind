import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def fill_user_from_reviewer(apps, schema_editor):
    ConflictOfInterest = apps.get_model("proposal", "ConflictOfInterest")
    ReviewerProfile = apps.get_model("proposal", "ReviewerProfile")
    ConflictOfInterest.objects.filter(user__isnull=True).update(
        user_id=Subquery(
            ReviewerProfile.objects.filter(pk=OuterRef("reviewer_id")).values(
                "user_id"
            )[:1]
        )
    )


class Migration(migrations.Migration):
    """A conflict of interest is recorded against the person, and against
    their reviewer profile when they have one: an evaluator role's holder
    without a profile can report a conflict too.

    The field is made required in the next migration: on PostgreSQL the
    backfill leaves the new foreign key's checks pending, and an ALTER TABLE
    in the same transaction would fail on them."""

    dependencies = [
        ("proposal", "0135_call_owned_forms"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="conflictofinterest",
            name="user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="conflicts_of_interest",
                to=settings.AUTH_USER_MODEL,
                help_text="The person whose conflict it is.",
            ),
        ),
        migrations.RunPython(fill_user_from_reviewer, migrations.RunPython.noop),
    ]
