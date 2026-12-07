from django.db import migrations


class Migration(migrations.Migration):
    """The config column takes the name of the list that replaced the single
    sub-domain. It keeps each call's state."""

    dependencies = [
        ("proposal", "0117_remove_proposal_science_sub_domain"),
    ]

    operations = [
        migrations.RenameField(
            model_name="callproposalfieldconfig",
            old_name="field_science_sub_domain",
            new_name="field_science_fields",
        ),
    ]
