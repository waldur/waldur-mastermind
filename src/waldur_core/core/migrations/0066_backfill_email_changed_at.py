"""Date when each user took their current email, from the recorded history of
users (django-reversion), for matching notifications by address
(waldur/waldur-mastermind#1646). Where the history cannot vouch for a date,
the user is dated now, the time of the migration, so that no mail sent
before is matched to them. Of the two rules below, the later date wins.

The user's own history. ``email_changed_at`` becomes the date of the first
version of the last run of versions carrying the current address (A-Z case
ignored), and stays empty only when that run starts with the snapshot taken
as the account was created (``Initial version``): the account has had the
address since it joined. Otherwise the history does not reach back to when
the address was taken -- the ``Initial version (backfill)`` baseline of core
0041 was taken in 2026 of accounts that may have changed their address
before, unrecorded -- and that version's date is the earliest that can be
vouched for. A user without any readable version, or whose address differs
from the last recorded version, changed it unrecorded and is dated now.

Central recording started with that baseline. Snapshots are older -- the
``Initial version`` of an account created since February 2026, and some
changes -- but a change of the email was not recorded on every path before
the baseline, so another account could have had the address then and left
no version showing it. No date before the earliest baseline of a user is
trusted: an earlier one, an ``Initial version`` included, becomes the
baseline's date. Without any baseline in the database, every date is kept.

Other accounts' history. A user whose current address another account has
now, or had in any recorded version -- a deleted account's included, whose
versions outlive it -- is dated now: the mail that account was sent there
must never be matched to this one. From here on core.handlers dates every
other holder whenever an account takes, leaves or is deleted with an
address, so matching reads no history per request.

The users are read in batches with their versions, then the versions of
deleted accounts, then the users again to date those whose address another
account had. Between the passes only one string per address is kept: the
account that had it, or SHARED once a second one did; no snapshot is.

Each user also gets ``email_changed_for``, the address their date is for.
"""

import json

from django.db import migrations
from django.db.models import Min
from django.utils import timezone

BATCH_SIZE = 500
# Versions are scanned for deleted accounts by id first, which is cheap.
VERSION_BATCH_SIZE = 5000

# The comment create_initial_revision gives the snapshot of a new account.
CREATION_COMMENT = "Initial version"
# The comment of the baseline core 0041 took of every account.
BASELINE_COMMENT = "Initial version (backfill)"

# Stands for an address that more than one account had.
SHARED = object()

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(email):
    return (email or "").translate(_ASCII_LOWER)


def _email(serialized_data):
    """The folded address of a version; None when it cannot be read."""
    try:
        email = json.loads(serialized_data)[0]["fields"]["email"]
    except (ValueError, LookupError, TypeError):
        return None
    if email is None:
        return ""
    return _fold(email) if isinstance(email, str) else None


def took_address_at(current_email, versions, now, recorded_since=None):
    """When the user took ``current_email``, from ``versions`` --
    ``(serialized_data, date_created, comment)`` oldest first; None when the
    account had it from its creation. No date is earlier than
    ``recorded_since``, the start of central recording, when given."""
    current = _fold(current_email)
    emails = [_email(data) for data, _, _ in versions]
    if not emails or emails[-1] != current:
        return now
    start = len(emails) - 1
    while start > 0 and emails[start - 1] == current:
        start -= 1
    _, date_created, comment = versions[start]
    if recorded_since is not None and date_created < recorded_since:
        return recorded_since
    if start == 0 and comment == CREATION_COMMENT:
        return None
    return date_created


def note_holder(holders, folded_email, object_id):
    """Record in ``holders`` that the account ``object_id`` had the address;
    an address is keyed as matching compares it, folded and stripped."""
    address = (folded_email or "").strip()
    if not address:
        return
    seen = holders.get(address)
    if seen is None:
        holders[address] = object_id
    elif seen != object_id:
        holders[address] = SHARED


def held_by_another(holders, email, object_id):
    """Whether an account other than ``object_id`` had ``email``."""
    seen = holders.get(_fold(email).strip())
    return seen is not None and seen != object_id


def _user_batches(User):
    last_pk = 0
    while True:
        users = list(
            User._base_manager.filter(pk__gt=last_pk)
            .order_by("pk")
            .values_list("pk", "email")[:BATCH_SIZE]
        )
        if not users:
            return
        last_pk = users[-1][0]
        yield users


def backfill_email_changed_at(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Version = apps.get_model("reversion", "Version")
    User = apps.get_model("core", "User")

    db_alias = schema_editor.connection.alias
    content_type = ContentType.objects.get_for_model(User)
    versions = Version.objects.filter(db=db_alias, content_type=content_type)
    now = timezone.now()
    recorded_since = versions.filter(revision__comment=BASELINE_COMMENT).aggregate(
        start=Min("revision__date_created")
    )["start"]
    holders = {}
    existing = set()

    # A batch of users, then that batch's versions: neither the user table
    # nor its history is held in memory or behind a server-side cursor.
    for users in _user_batches(User):
        history = {}
        for object_id, data, date_created, comment in (
            versions.filter(object_id__in=[str(pk) for pk, _ in users])
            .order_by("object_id", "revision__date_created", "pk")
            .values_list(
                "object_id",
                "serialized_data",
                "revision__date_created",
                "revision__comment",
            )
        ):
            history.setdefault(object_id, []).append((data, date_created, comment))
            note_holder(holders, _email(data), object_id)
        dated = []
        for pk, email in users:
            existing.add(str(pk))
            note_holder(holders, _fold(email), str(pk))
            took_at = took_address_at(
                email, history.get(str(pk), []), now, recorded_since
            )
            dated.append(
                User(pk=pk, email_changed_at=took_at, email_changed_for=_fold(email))
            )
        User._base_manager.bulk_update(dated, ["email_changed_at", "email_changed_for"])

    # The versions of deleted accounts.
    last_pk = 0
    while True:
        ids = list(
            versions.filter(pk__gt=last_pk)
            .order_by("pk")
            .values_list("pk", "object_id")[:VERSION_BATCH_SIZE]
        )
        if not ids:
            break
        last_pk = ids[-1][0]
        orphans = [pk for pk, object_id in ids if object_id not in existing]
        if orphans:
            for object_id, data in Version.objects.filter(pk__in=orphans).values_list(
                "object_id", "serialized_data"
            ):
                note_holder(holders, _email(data), object_id)

    for users in _user_batches(User):
        shared = [pk for pk, email in users if held_by_another(holders, email, str(pk))]
        if shared:
            User._base_manager.filter(pk__in=shared).update(email_changed_at=now)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0065_user_email_changed_at"),
        ("reversion", "0001_squashed_0004_auto_20160611_1202"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        migrations.RunPython(
            backfill_email_changed_at, reverse_code=migrations.RunPython.noop
        ),
    ]
