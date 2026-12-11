"""Backfill: encrypt the ``environ`` list of existing Offering.secret_options rows.

``SecretOptionsField`` now encrypts a Script offering's ``environ`` as one token
over its JSON form; this encrypts the lists stored before. Idempotent: a value that
is already a token is skipped, so rows written by live saves between deploy and
this migration are left alone.

The key name and the token-shape check are frozen copies of the live ones
(``marketplace.secret_options._JSON_ENCODED_KEYS``,
``core.encryption.is_encrypted``), for the reason given in
``0269_encrypt_existing_secret_options``. Only ``encrypt_value`` and
``decrypt_value`` are imported live: they read the deployment's key configuration,
which is not history.
"""

import json

from django.db import migrations

from waldur_core.core.encryption import decrypt_value, encrypt_value

_KEY = "environ"

# Frozen copy of core.encryption._FERNET_TOKEN_PREFIX.
_TOKEN_PREFIX = "gAAAA"

BATCH_SIZE = 500


def _iter_rows(connection, table):
    """Stream (id, secret_options) of rows holding an environ, in id-ordered batches."""
    last_id = 0
    while True:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT id, secret_options FROM {table} "  # noqa: S608 (name from _meta)
                "WHERE secret_options ? %s AND id > %s ORDER BY id LIMIT %s",
                [_KEY, last_id, BATCH_SIZE],
            )
            batch = cursor.fetchall()
        if not batch:
            return
        yield from batch
        last_id = batch[-1][0]


def encrypt_script_environ(apps, schema_editor):
    Offering = apps.get_model("marketplace", "Offering")
    table = Offering._meta.db_table

    # Read raw through a cursor, bypassing the field's decrypting from_db_value, so
    # an already-encrypted value is seen as the token it is.
    for pk, raw in _iter_rows(schema_editor.connection, table):
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            continue
        value = data.get(_KEY)
        if not value or (isinstance(value, str) and value.startswith(_TOKEN_PREFIX)):
            continue
        data[_KEY] = encrypt_value(json.dumps(value))
        # .update() bypasses the field's pre_save, so the dict is stored verbatim.
        Offering.objects.filter(pk=pk).update(secret_options=data)


def decrypt_script_environ(apps, schema_editor):
    """Store the lists in clear again, as the code before this migration reads them.

    A value no configured key can decrypt is left as it is.
    """
    Offering = apps.get_model("marketplace", "Offering")
    table = Offering._meta.db_table

    for pk, raw in _iter_rows(schema_editor.connection, table):
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            continue
        value = data.get(_KEY)
        if not (isinstance(value, str) and value.startswith(_TOKEN_PREFIX)):
            continue
        try:
            data[_KEY] = json.loads(decrypt_value(value))
        except Exception:  # noqa: BLE001 - an undecryptable value stays a token
            continue
        Offering.objects.filter(pk=pk).update(secret_options=data)


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0346_offering_releases"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_script_environ,
            decrypt_script_environ,
            elidable=True,
        ),
    ]
