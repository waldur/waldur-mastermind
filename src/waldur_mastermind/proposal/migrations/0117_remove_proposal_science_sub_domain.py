from django.db import migrations


class Migration(migrations.Migration):
    """Contract: the single sub-domain is gone; 0116 copied it to the list
    that replaced it. The config column is renamed in 0118, apart, so that
    no migration locks both tables at once."""

    dependencies = [
        ("proposal", "0116_backfill_science_fields"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="proposal",
            name="science_sub_domain",
        ),
    ]
