from django.db import migrations

from waldur_core.core.clean_html import unescape_stored_text

# Cleaning used to store text with its characters escaped as HTML (R&amp;D for
# R&D), which Markdown and plain-text views showed as it was stored.
FIELDS = {
    "Call": ("description",),
    "Proposal": ("description",),
}


def unescape_text(apps, schema_editor):
    unescape_stored_text(apps, "proposal", FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0144_proposal_administrative_checks_run"),
    ]

    operations = [
        migrations.RunPython(unescape_text, migrations.RunPython.noop),
    ]
