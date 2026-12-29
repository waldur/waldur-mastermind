"""OS notifications for chat asks: who a mention is pushed to, and what it says.

The bot queues one held push per member asked; after the hold the push goes
out only if the member's notification row for the event is still unread, so a
member reading the room live gets none. A push carries the sender's name and
the site name, never the message, the room or the project.

A project role that adds someone to a team chat is pushed too, held per user so
that roles granted together give one push.

The API and Celery processes load this module too, so it must not import nio.
"""

import contextlib
import datetime
import logging
import traceback
import unicodedata
import zlib

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone, translation
from django.utils.text import Truncator
from django.utils.translation import gettext, ngettext

from waldur_core.core import utils as core_utils
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.os_notifications import sender as push_sender
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.settings_groups import OsNotificationSettings
from waldur_mastermind.matrix_chat import (
    asks,
    chat_mail,
    matrix_client,
    models,
    tasks,
)

logger = logging.getLogger(__name__)

# Long enough for an open, visible room to send its read receipt.
HOLD_SECONDS = 10
# Also skips the history the first sync after a fresh crypto store replays.
STALE_AFTER = datetime.timedelta(minutes=5)
RATE_WINDOW = 60
# Outlasts the last moment a replayed ask can still be pushed: queued just
# before it is stale, then held and retried once.
PUSHED_ASK_TIMEOUT = int(STALE_AFTER.total_seconds()) + 2 * HOLD_SECONDS
# After an hour the chat mail covers the ask.
ASK_TTL = 3600
MAX_LOGGED_IDS = 5
# One immediate reconnect, no more. The bot's pooled broker connection idles
# between asks with nothing answering its heartbeats, so the broker has often
# closed it by the next publish, which only a reconnect gets through. More
# retries would only hold the publish longer while the broker is down, and the
# bot pushes nothing else meanwhile; the mail still carries the asks.
# retry=False would not bound it: kombu then retries the connection with its
# default sleeps.
PUBLISH_RETRY = {
    "max_retries": 1,
    "interval_start": 0,
    "interval_step": 0,
    "interval_max": 0,
}
# A row is stamped at or just after the event's origin time.
RECHECK_SLACK = datetime.timedelta(seconds=1)
ADDED_TTL = 86400
# Outlives the hold, so the held push still finds the list.
ADDED_LIST_TIMEOUT = HOLD_SECONDS + 60
ADDED = "added"
# Leaves the rest of the title room on a lock screen.
MAX_NAME_LENGTH = 64
# Namespace of the transaction-level advisory lock on a user's held list.
_ADDED_LOCK_NAMESPACE = zlib.crc32(b"matrix_chat.os_push.added") & 0x7FFFFFFF


class Outcome:
    SENT = "sent"
    SKIPPED = "skipped"
    # The homeserver could not be read, or not all of it: the ask may be read.
    UNCONFIRMED = "unconfirmed"


def _switched_on():
    # The staff switch for chat notifications turns this channel off too.
    return OsNotificationSettings.load().enabled and asks.is_active()


def ask_title(kind, sender_name):
    if kind == models.AskKinds.ROOM_MENTION:
        return gettext("{name} notified everyone").format(name=sender_name)
    return gettext("{name} mentioned you").format(name=sender_name)


def added_title(count):
    return ngettext(
        "You were added to a team chat", "You were added to {count} team chats", count
    ).format(count=count)


def _targets(now) -> QuerySet[models.MatrixRoomMember]:
    """Members an ask in their room can be pushed to now."""
    # The chat mail's rooms: only project rooms have a page the push can open.
    return (
        chat_mail.joined_project_members()
        .filter(
            Exists(WebPushSubscription.objects.filter(user=OuterRef("user"))),
            user__is_active=True,
        )
        # The chat mail's pause holds the pushes too.
        .exclude(user__matrix_profile__pause_until__gt=now)
    )


def queue_asks(events, bot_user_id, now=None):
    """Queue a held push for each member ``events`` ask; how many were queued.

    Never raises: like the ask log, a failure is logged by type and where it
    was raised, and the asks still reach the chat mail.
    """
    try:
        if not _switched_on():
            return 0
        return _queue(events, bot_user_id, now or timezone.now())
    except Exception as error:  # noqa: BLE001 - pushes are lost, the mail is not
        raised_at = traceback.extract_tb(error.__traceback__)[-1]
        logger.error(
            "Could not queue pushes of chat asks (%s at %s:%s); %s messages, first: %s",
            type(error).__name__,
            raised_at.filename,
            raised_at.lineno,
            len(events),
            ", ".join(event.event_id for event in events[:MAX_LOGGED_IDS]),
        )
        return 0


def _queue(events, bot_user_id, now):
    fresh = [
        event
        for event in events
        if datetime.datetime.fromtimestamp(event.origin_ts_ms / 1000, tz=datetime.UTC)
        >= now - STALE_AFTER
    ]
    if not fresh:
        return 0

    # {matrix room id: (room pk, {matrix user id: user pk})}
    rooms = {}
    for room_pk, room_id, matrix_user_id, user_pk in (
        _targets(now)
        .filter(room__room_id__in={event.room_id for event in fresh})
        .values_list("room_id", "room__room_id", "matrix_user_id", "user_id")
    ):
        rooms.setdefault(room_id, (room_pk, {}))[1][matrix_user_id] = user_pk

    queued = 0
    for event in fresh:
        if event.room_id not in rooms:
            continue
        room_pk, members = rooms[event.room_id]
        others = {
            matrix_user_id: user_pk
            for matrix_user_id, user_pk in members.items()
            if matrix_user_id not in (event.sender, bot_user_id)
        }
        kinds = {
            others[matrix_user_id]: models.AskKinds.MENTION
            for matrix_user_id in event.user_ids
            if matrix_user_id in others
        }
        if event.room_wide:
            for user_pk in others.values():
                # Asked directly too: one push, as the direct ask.
                kinds.setdefault(user_pk, models.AskKinds.ROOM_MENTION)
        for user_pk, kind in kinds.items():
            tasks.push_ask.apply_async(
                args=(
                    room_pk,
                    event.event_id,
                    event.sender,
                    user_pk,
                    kind,
                    event.origin_ts_ms,
                ),
                countdown=HOLD_SECONDS,
                retry_policy=PUBLISH_RETRY,
            )
            queued += 1
    return queued


def _read_state(matrix_user_id, event_id, origin_ts_ms):
    """``True`` if the member's row for the event is unread, ``False`` if it
    is read or missing (a muted room or a gone event), ``None`` if the
    homeserver could not tell.

    The rows stay in this frame, so a later failure's traceback can't carry them.
    """
    origin_ts = datetime.datetime.fromtimestamp(origin_ts_ms / 1000, tz=datetime.UTC)
    try:
        result = matrix_client.list_notifications(
            matrix_user_id, since=origin_ts - RECHECK_SLACK
        )
    except Exception as error:  # noqa: BLE001 - retried, then dropped
        logger.warning(
            "Could not read notifications of %s for ask %s (%s)",
            matrix_user_id,
            event_id,
            type(error).__name__,
        )
        return None
    # A partial read confirms nothing, even a row found unread on it.
    if not result.complete:
        return None
    for row in result.rows:
        event = row.get("event")
        if isinstance(event, dict) and event.get("event_id") == event_id:
            return row.get("read") is not True
    return False


def display_name(matrix_user_id):
    """The Waldur name of a Matrix user, else the localpart of the Matrix id."""
    profile = (
        models.MatrixUserProfile.objects.filter(matrix_user_id=matrix_user_id)
        .select_related("user")
        .first()
    )
    name = _displayable(profile.user.full_name) if profile is not None else ""
    if not name:
        name = _displayable(matrix_user_id.removeprefix("@").split(":", 1)[0])
    return Truncator(name).chars(MAX_NAME_LENGTH)


def _displayable(text):
    """``text`` on one line, without control and format characters.

    A full name is the user's own text, shown on a colleague's lock screen
    under the deployment's origin, so it must not pass for other lines or
    reorder the title with a right-to-left override.
    """
    kept = "".join(
        char
        for char in text
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    return " ".join(kept.split())


def _target(room_pk, target_user_pk, now):
    """The target's membership, if the ask can still be pushed to them."""
    member = (
        _targets(now)
        .filter(room_id=room_pk, user_id=target_user_pk)
        .select_related("room", "user")
        .first()
    )
    # A project removed outright leaves nothing to link to.
    if member is None or member.room.project is None:
        return None
    return member


def push_ask(room_pk, event_id, sender, target_user_pk, kind, origin_ts_ms):
    """Push the held ask if it is still unread; an ``Outcome``.

    Notification rows carry the events, so nothing here logs a row or an
    exception's message.
    """
    if not _switched_on():
        return Outcome.SKIPPED
    member = _target(room_pk, target_user_pk, timezone.now())
    if member is None:
        return Outcome.SKIPPED
    ask_key = f"os-push-ev:{target_user_pk}:{event_id}"
    key = f"os-push:{target_user_pk}:{room_pk}"
    # Looked at before the homeserver read, so a message mentioning a whole
    # room costs no read per member the limit holds back; the claim is still
    # made at send, so an ask read during its hold doesn't hold back the next.
    if cache.get(key) is not None:
        # Kept like a held-back ask's at send, so a replay can't alert later.
        cache.add(ask_key, 1, PUSHED_ASK_TIMEOUT)
        return Outcome.SKIPPED
    unread = _read_state(member.matrix_user_id, event_id, origin_ts_ms)
    if unread is None:
        return Outcome.UNCONFIRMED
    if not unread:
        return Outcome.SKIPPED

    user = member.user
    with translation.override(user.preferred_language or settings.LANGUAGE_CODE):
        title = ask_title(kind, display_name(sender))
    notification = push_sender.Notification(
        title=title,
        body=SiteSettings.load().site_name,
        url=core_utils.format_homeport_link(
            "projects/{uuid}/communication/", uuid=member.room.project.uuid.hex
        ),
        tag=f"room:{member.room.room_id}",
        kind=kind,
        ttl=ASK_TTL,
        urgency="normal",
        silent=kind == models.AskKinds.ROOM_MENTION,
        data={"room_uuid": member.room.uuid.hex, "event_id": event_id},
    )

    # Once per ask: a fresh crypto store replays history it has pushed already.
    # Kept when the rate limit holds the ask back, so a replay can't alert later.
    if not cache.add(ask_key, 1, PUSHED_ASK_TIMEOUT):
        return Outcome.SKIPPED
    # Counted at send, so an ask read during its hold doesn't hold back the
    # next; add() lets only one of two concurrent pushes through.
    if not cache.add(key, 1, RATE_WINDOW):
        return Outcome.SKIPPED
    try:
        queued = push_sender.send(user, notification)
    except Exception:
        cache.delete_many([key, ask_key])
        raise
    if not queued:
        cache.delete_many([key, ask_key])
        return Outcome.SKIPPED
    return Outcome.SENT


def _added_key(user_pk):
    return f"os-push-added:{user_pk}"


def queue_added(user_pk, room_pk):
    """Hold a "you were added" push for the user, with any held already.

    Never raises: the invite it follows has gone through either way.
    """
    try:
        if not _switched_on():
            return
        if not WebPushSubscription.objects.filter(user_id=user_pk).exists():
            return
        _hold_added(user_pk, room_pk)
    except Exception as error:  # noqa: BLE001 - the push is lost, the invite is not
        raised_at = traceback.extract_tb(error.__traceback__)[-1]
        logger.error(
            "Could not queue the push of user %s added to room %s (%s at %s:%s)",
            user_pk,
            room_pk,
            type(error).__name__,
            raised_at.filename,
            raised_at.lineno,
        )


@contextlib.contextmanager
def _added_list_locked(user_pk):
    """The cache has no atomic append or pop, so a grant adding to the list
    and the push taking it would each lose what the other wrote meanwhile."""
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s, %s)",
                    [_ADDED_LOCK_NAMESPACE, user_pk],
                )
        yield


def _hold_added(user_pk, room_pk):
    key = _added_key(user_pk)
    with _added_list_locked(user_pk):
        if not cache.add(key, [room_pk], ADDED_LIST_TIMEOUT):
            room_pks = cache.get(key) or []
            if room_pk not in room_pks:
                cache.set(key, [*room_pks, room_pk], ADDED_LIST_TIMEOUT)
    # Every grant holds a push of its own, so a list written just after a held
    # push took the previous one is still pushed; the spare ones find no list.
    tasks.push_added.apply_async(
        (user_pk,), countdown=HOLD_SECONDS, retry_policy=PUBLISH_RETRY
    )


def _added_rooms(user_pk, room_pks, now):
    """The held rooms still worth a push, in the order they were added."""
    members = {
        member.room_id: member
        for member in _targets(now)
        .filter(user_id=user_pk, room_id__in=room_pks)
        .select_related("room", "user")
    }
    seen_at = (
        models.MatrixUserProfile.objects.filter(user_id=user_pk)
        .values_list("last_web_session_at", flat=True)
        .first()
    )
    rooms = []
    for room_pk in dict.fromkeys(room_pks):
        member = members.get(room_pk)
        # No mark: a rejoin, or the chat mail found the chat seen already.
        if member is None or member.new_chat_pending_at is None:
            continue
        # A project removed outright leaves nothing to link to.
        if member.room.project is None:
            continue
        # Phase 2's "seen in Waldur": a web chat session since the join.
        if seen_at is not None and seen_at > member.new_chat_pending_at:
            continue
        rooms.append(member)
    return rooms


def push_added(user_pk):
    """Push the user's held "you were added" chats as one; an ``Outcome``."""
    key = _added_key(user_pk)
    with _added_list_locked(user_pk):
        room_pks = cache.get(key)
        cache.delete(key)
    if not room_pks or not _switched_on():
        return Outcome.SKIPPED
    members = _added_rooms(user_pk, room_pks, timezone.now())
    if not members:
        return Outcome.SKIPPED

    first = members[0]
    user = first.user
    with translation.override(user.preferred_language or settings.LANGUAGE_CODE):
        title = added_title(len(members))
    notification = push_sender.Notification(
        title=title,
        body=SiteSettings.load().site_name,
        url=core_utils.format_homeport_link(
            "projects/{uuid}/communication/", uuid=first.room.project.uuid.hex
        ),
        tag=ADDED,
        kind=ADDED,
        ttl=ADDED_TTL,
        urgency="normal",
        silent=False,
        data={"room_uuid": first.room.uuid.hex},
    )
    if not push_sender.send(user, notification):
        return Outcome.SKIPPED
    return Outcome.SENT
