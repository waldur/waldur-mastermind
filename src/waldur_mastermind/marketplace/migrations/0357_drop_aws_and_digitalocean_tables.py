from django.db import migrations

# Django removes only tables it is told to remove, and an app it no longer knows
# about cannot be told. Left behind, these tables would keep foreign keys to
# projects and service settings. Django cascades in Python, so once the apps are
# gone it does not see the rows, and deleting such a project or its settings fails
# in the database.
DROP_TABLES = """
DROP TABLE IF EXISTS waldur_aws_volume CASCADE;
DROP TABLE IF EXISTS waldur_aws_instance CASCADE;
DROP TABLE IF EXISTS waldur_aws_size_regions CASCADE;
DROP TABLE IF EXISTS waldur_aws_size CASCADE;
DROP TABLE IF EXISTS waldur_aws_image CASCADE;
DROP TABLE IF EXISTS waldur_aws_region CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_droplet CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_size_regions CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_size CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_image_regions CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_image CASCADE;
DROP TABLE IF EXISTS waldur_digitalocean_region CASCADE;
"""


def drop_content_types(apps, schema_editor):
    """Remove the apps' content types, and with them their admin permissions.

    The previous migration needed them to find what pointed at the records.
    """
    apps.get_model("contenttypes", "ContentType").objects.filter(
        app_label__in=("waldur_aws", "waldur_digitalocean")
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0356_retire_aws_and_digitalocean"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        # Reversing restores the migration record, not the data.
        migrations.RunSQL(DROP_TABLES, migrations.RunSQL.noop),
        migrations.RunPython(drop_content_types, migrations.RunPython.noop),
    ]
