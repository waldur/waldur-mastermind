from django.db import migrations

from waldur_core.core.clean_html import unescape_stored_text

# Cleaning used to store text with its characters escaped as HTML (R&amp;D for
# R&D), which Markdown and plain-text views showed as it was stored.
FIELDS = {
    "Offering": ("description", "full_description", "vendor_details"),
    "Plan": ("description",),
    "OfferingUser": ("service_provider_comment",),
    "Order": ("provider_message", "consumer_message"),
}


def unescape_text(apps, schema_editor):
    unescape_stored_text(apps, "marketplace", FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0352_software_catalog_owner"),
    ]

    operations = [
        migrations.RunPython(unescape_text, migrations.RunPython.noop),
    ]
