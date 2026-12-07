import hashlib
import json

from django.db import migrations

from waldur_core.configuration.migration_utils import (
    CONSTANCE_TABLE,
    MISSING,
    decode_constance,
    encode_constance,
    table_exists,
)

OLD, NEW = "science_sub_domain", "science_fields"
PART_PREFIX = "field:"
COLUMN_PREFIX = "field_"
SETTINGS = ("DEFAULT_PROPOSAL_REQUIRED_FIELDS", "DEFAULT_PROPOSAL_HIDDEN_FIELDS")


def _renamed_list(values, old, new):
    if not isinstance(values, list) or old not in values:
        return None
    return [new if value == old else value for value in values]


def _rename_parts(apps, old, new):
    """Requests for changes name the parts they unlocked."""
    ProposalChangeRequest = apps.get_model("proposal", "ProposalChangeRequest")
    for request in ProposalChangeRequest.objects.filter(
        unlocked_parts__contains=[PART_PREFIX + old]
    ).iterator():
        request.unlocked_parts = _renamed_list(
            request.unlocked_parts, PART_PREFIX + old, PART_PREFIX + new
        )
        request.save(update_fields=["unlocked_parts"])


def _document_hash(document):
    """models.document_hash as of this migration."""
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def _rename_documents(apps, old, new):
    """Call templates and workflow versions keep a call's settings as an
    exported document: the field config column is named there too, and a
    version compared with the call would otherwise show the rename as a
    change. A version's hash follows its document, or the next recording
    would take the renamed call for an edit."""
    for model_name in ("CallTemplate", "WorkflowVersion"):
        model = apps.get_model("proposal", model_name)
        hashed = model_name == "WorkflowVersion"
        for row in model.objects.filter(
            document__proposal_field_config__has_key=COLUMN_PREFIX + old
        ).iterator():
            config = row.document["proposal_field_config"]
            value = config.pop(COLUMN_PREFIX + old)
            config.setdefault(COLUMN_PREFIX + new, value)
            fields = ["document"]
            if hashed:
                row.document_hash = _document_hash(row.document)
                fields.append("document_hash")
            row.save(update_fields=fields)


def _rename_settings(apps, schema_editor, old, new):
    """The installation's defaults for new calls name the fields they cover.
    Only the value changes: who set it, and whether it is locked, stay."""
    Setting = apps.get_model("configuration", "Setting")
    for setting in Setting.objects.filter(key__in=SETTINGS):
        renamed = _renamed_list(setting.value, old, new)
        if renamed is not None:
            setting.value = renamed
            setting.save(update_fields=["value"])
    connection = schema_editor.connection
    if not table_exists(connection, CONSTANCE_TABLE):
        return
    with connection.cursor() as cursor:
        for key in SETTINGS:
            cursor.execute(f"SELECT value FROM {CONSTANCE_TABLE} WHERE key = %s", [key])
            row = cursor.fetchone()
            value = decode_constance(row[0]) if row else MISSING
            renamed = None if value is MISSING else _renamed_list(value, old, new)
            if renamed is not None:
                cursor.execute(
                    f"UPDATE {CONSTANCE_TABLE} SET value = %s WHERE key = %s",
                    [encode_constance(renamed), key],
                )


def rename(apps, schema_editor):
    _rename_parts(apps, OLD, NEW)
    _rename_documents(apps, OLD, NEW)
    _rename_settings(apps, schema_editor, OLD, NEW)


def rename_back(apps, schema_editor):
    _rename_parts(apps, NEW, OLD)
    _rename_documents(apps, NEW, OLD)
    _rename_settings(apps, schema_editor, NEW, OLD)


class Migration(migrations.Migration):
    """The configurable field ``science_sub_domain`` is ``science_fields`` now:
    rename it wherever it is stored by name."""

    dependencies = [
        ("proposal", "0118_rename_field_science_fields"),
        ("configuration", "0004_drop_removed_reporting_screens"),
    ]

    operations = [
        migrations.RunPython(rename, rename_back),
    ]
