"""Who a chat message asked for: the ask log the chat mail is built from.

The bot reads ``m.mentions`` off each message it decrypts and records one row
per member asked. Rows hold ids and timestamps, never the message.

The API and Celery processes load this module too, so it must not import nio.
"""

import dataclasses
import datetime

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from waldur_core.core.models import Notification
from waldur_core.os_notifications.settings_groups import OsNotificationSettings
from waldur_core.structure.models import Project
from waldur_mastermind.matrix_chat import matrix_client, models
from waldur_mastermind.matrix_chat.settings_groups import MatrixSettings

# Long enough for the chat mail to pick an ask up; a bot whose store was reset
# replays older history, which must not be mailed as new.
ASK_RETENTION = datetime.timedelta(days=7)

NOTHING = (frozenset(), False)

# The chat mail's type under Administration → Notifications. Here rather than
# in chat_mail, which imports this module, so recording can check it too.
NOTIFICATION_KEY = "matrix_chat.chat_digest"


def is_active() -> bool:
    """Whether staff have chat notifications on, Matrix included."""
    return matrix_client.is_enabled() and bool(
        MatrixSettings.load().chat_notifications_enabled
    )


def is_chat_mail_enabled() -> bool:
    return Notification.objects.filter(key=NOTIFICATION_KEY, enabled=True).exists()


def is_mail_active() -> bool:
    """Whether chat mail can go out: both staff switches on, Matrix included.

    Asks are recorded only then. Rows kept while mail is off would all go out
    the moment staff switch it on.
    """
    return is_active() and is_chat_mail_enabled()


def marks_new_chats() -> bool:
    """Whether a first join is marked as a new chat.

    The chat mail and the "you were added" OS push both read the mark, so
    either keeps it. While mail is off, its run drops the marks the push has
    had time to read.
    """
    return is_active() and (
        is_chat_mail_enabled() or OsNotificationSettings.load().enabled
    )


@dataclasses.dataclass(frozen=True)
class AskEvent:
    room_id: str
    event_id: str
    sender: str
    origin_ts_ms: int
    user_ids: frozenset[str]
    room_wide: bool


def mentions_in(content, sender, bot_user_id):
    """``(user ids, room-wide)`` a message's ``m.mentions`` asks for."""
    if not isinstance(content, dict):
        return NOTHING
    relates_to = content.get("m.relates_to")
    # Only the original message asks; a mention added by an edit is not mailed.
    if isinstance(relates_to, dict) and relates_to.get("rel_type") == "m.replace":
        return NOTHING
    mentions = content.get("m.mentions")
    if not isinstance(mentions, dict):
        return NOTHING
    user_ids = mentions.get("user_ids", [])
    room_wide = mentions.get("room", False)
    if (
        not isinstance(user_ids, list)
        or not all(isinstance(user_id, str) for user_id in user_ids)
        or not isinstance(room_wide, bool)
    ):
        return NOTHING
    return frozenset(user_ids) - {sender, bot_user_id}, room_wide


def record_events(events, bot_user_id, now=None):
    """Record the asks of ``events``; the number of rows created."""
    now = now or timezone.now()
    fresh = []
    for event in events:
        origin_ts = datetime.datetime.fromtimestamp(
            event.origin_ts_ms / 1000, tz=datetime.UTC
        )
        if origin_ts >= now - ASK_RETENTION:
            fresh.append((event, origin_ts))
    if not fresh or not is_mail_active():
        return 0

    # {matrix room id: (room pk, {matrix user id: user pk})} of the joined
    # members of the active rooms; a room missing here records nothing.
    # Members whose chat mail is off are left out: no mail can carry their
    # asks, as switching it on settles all of them, so the rows would only be
    # metadata of encrypted rooms kept for nothing. The same goes for rooms
    # other than projects', which chat mail is not about.
    joined = models.MatrixRoomMember.objects.filter(
        room__room_id__in={event.room_id for event, _ in fresh},
        room__state=models.RoomStates.ACTIVE,
        room__content_type=ContentType.objects.get_for_model(Project),
        membership_state=models.MembershipStates.JOINED,
        user__matrix_profile__email_level__in=[
            models.EmailLevels.MENTIONS,
            models.EmailLevels.ALL,
        ],
    ).values_list("room_id", "room__room_id", "matrix_user_id", "user_id")
    rooms = {}
    for room_pk, room_id, matrix_user_id, user_pk in joined:
        rooms.setdefault(room_id, (room_pk, {}))[1][matrix_user_id] = user_pk

    rows = {}
    for event, origin_ts in fresh:
        if event.room_id not in rooms:
            continue
        room_pk, members = rooms[event.room_id]
        kinds = {
            members[matrix_user_id]: models.AskKinds.MENTION
            for matrix_user_id in event.user_ids
            if matrix_user_id in members
        }
        if event.room_wide:
            for matrix_user_id, user_pk in members.items():
                if matrix_user_id not in (event.sender, bot_user_id):
                    # Asked directly too: the direct ask is the one to mail.
                    kinds.setdefault(user_pk, models.AskKinds.ROOM_MENTION)
        for user_pk, kind in kinds.items():
            rows.setdefault(
                (event.event_id, user_pk),
                models.MatrixAsk(
                    room_id=room_pk,
                    event_id=event.event_id,
                    sender=event.sender,
                    target_id=user_pk,
                    kind=kind,
                    origin_ts=origin_ts,
                ),
            )
    if not rows:
        return 0

    # bulk_create with ignore_conflicts cannot tell which rows it created, so
    # the replayed ones are left out here; ignore_conflicts still guards a race.
    recorded = set(
        models.MatrixAsk.objects.filter(
            event_id__in={event_id for event_id, _ in rows}
        ).values_list("event_id", "target_id")
    )
    new = [row for key, row in rows.items() if key not in recorded]
    models.MatrixAsk.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


def cleanup(now=None):
    """Delete asks older than the retention; the number deleted.

    A paused member's asks wait for the pause to end: it may last as long as
    the retention and start with asks days old, which it must not drop
    unmailed.
    """
    now = now or timezone.now()
    deleted, _ = (
        models.MatrixAsk.objects.filter(origin_ts__lt=now - ASK_RETENTION)
        .exclude(target__matrix_profile__pause_until__gt=now)
        .delete()
    )
    return deleted
