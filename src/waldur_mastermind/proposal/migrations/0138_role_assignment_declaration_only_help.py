from django.db import migrations, models


class Migration(migrations.Migration):
    """What a declaration-only confirmation means, now that recorded
    conflicts are checked on the person; on its own, so no migration locks
    two tables together."""

    dependencies = [
        ("proposal", "0137_conflict_of_interest_user_required"),
    ]

    operations = [
        migrations.AlterField(
            model_name="proposalroleassignment",
            name="coi_declaration_only",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "The holder had no reviewer profile, so automatic conflict "
                    "detection had nothing to check them against: their own "
                    "declaration is all there is."
                ),
            ),
        ),
    ]
