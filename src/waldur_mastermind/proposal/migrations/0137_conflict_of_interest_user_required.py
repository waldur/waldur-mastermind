import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Every conflict of interest now names its person (filled in by 0136),
    and outlives the reviewer profile it may also name."""

    dependencies = [
        ("proposal", "0136_conflict_of_interest_user"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="conflictofinterest",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="conflicts_of_interest",
                to=settings.AUTH_USER_MODEL,
                help_text="The person whose conflict it is.",
            ),
        ),
        migrations.AlterField(
            model_name="conflictofinterest",
            name="reviewer",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="conflicts",
                to="proposal.reviewerprofile",
            ),
        ),
        migrations.AddIndex(
            model_name="conflictofinterest",
            index=models.Index(
                fields=["user", "proposal"], name="proposal_co_user_id_e3ea60_idx"
            ),
        ),
    ]
