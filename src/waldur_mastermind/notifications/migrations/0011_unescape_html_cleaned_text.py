from django.db import migrations

from waldur_core.core.clean_html import unescape_stored_text

# Cleaning used to store text with its characters escaped as HTML (R&amp;D for
# R&D), which Markdown and plain-text views showed as it was stored.
FIELDS = {
    "MessageTemplate": ("subject", "body"),
}


def unescape_text(apps, schema_editor):
    unescape_stored_text(apps, "notifications", FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0010_adminannouncement_visible_to_anonymous_users"),
    ]

    operations = [
        migrations.RunPython(unescape_text, migrations.RunPython.noop),
    ]
