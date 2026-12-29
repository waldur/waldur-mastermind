"""The chat mail: one digest per member of what waited for them in chat.

A beat task picks the members with a pending ask or new chat, reads their
notification rows through the appservice and joins the asks to them by event
id. Whoever has an ask unread, or a room they were added to and haven't opened
Waldur since, for an hour gets one mail listing every such room, at most one
mail every 4 hours. At level All the mail also lists rooms with unread messages
no earlier mail listed, and those alone make a mail due once a day, in the
morning. A member who paused the mail gets none, and nothing of theirs is read
or settled, until the pause ends.

Notification rows carry the events, so nothing here logs a row, an event or an
exception's message: only user ids, counts and exception types.

The API and Celery processes load this module too, so it must not import nio.
"""

import dataclasses
import datetime
import itertools
import logging
import time

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone, translation

from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.structure.models import Project
from waldur_mastermind.matrix_chat import matrix_client, models, unsubscribe
from waldur_mastermind.matrix_chat.asks import ASK_RETENTION, is_mail_active
from waldur_mastermind.matrix_chat.settings_groups import MatrixSettings

logger = logging.getLogger(__name__)

NOTIFICATION_APP = "matrix_chat"
NOTIFICATION_EVENT = "chat_digest"

ASK_DUE_AFTER = datetime.timedelta(hours=1)
MAIL_GAP = datetime.timedelta(hours=4)
PAUSE_MAX = datetime.timedelta(days=7)

# Past its due time and one gap, a held ask only makes every run re-read all pages.
HELD_ASK_MAX_AGE = ASK_DUE_AFTER + MAIL_GAP

# A row's ts may be stamped a little after the event's origin_server_ts;
# reading further back only adds rows the event id join ignores.
NOTIFICATIONS_SLACK = datetime.timedelta(seconds=60)

SENDERS_SHOWN = 3

# Under the 5-minute beat, so a slow homeserver delays mail by a run, not
# until the 20-minute soft limit.
RUN_DEADLINE = datetime.timedelta(minutes=4)
# While mail is off, a new-chat mark is kept this long for the "you were added"
# OS push, which reads it seconds after the join; the next run drops it.
NEW_CHAT_MARK_KEPT = datetime.timedelta(minutes=5)
# A homeserver that times out every member's read costs each one 10 s per
# page; after this many in a row, it is down for all of them.
HOMESERVER_FAILURES_MAX = 5
# Members are read in pk order. A run that stops early leaves where, and the
# next starts behind it, so members late in the order aren't starved by runs
# that always stop before reaching them.
RESUME_KEY = "matrix_chat:chat_mail:resume_after"
RESUME_TTL = 24 * 3600


@dataclasses.dataclass
class RoomItem:
    room: models.MatrixRoom
    asks: list[models.MatrixAsk]
    new_chat: models.MatrixRoomMember | None
    unread_count: int
    sender_ids: list[str]
    # At level All: the oldest unread row no earlier mail listed.
    unlisted_since: datetime.datetime | None = None

    def oldest_at(self) -> datetime.datetime | None:
        times = [ask.origin_ts for ask in self.asks]
        if self.new_chat is not None and self.new_chat.new_chat_pending_at:
            times.append(self.new_chat.new_chat_pending_at)
        return min(times, default=None)


@dataclasses.dataclass
class PendingMail:
    user: User
    profile: models.MatrixUserProfile
    rooms: list[RoomItem]

    def oldest_due_at(self) -> datetime.datetime | None:
        times = [item.oldest_at() for item in self.rooms]
        return min((time for time in times if time is not None), default=None)

    def has_unlisted(self) -> bool:
        return any(item.unlisted_since is not None for item in self.rooms)


@dataclasses.dataclass(frozen=True)
class _Row:
    room_id: str
    event_id: str
    sender: str
    ts: int
    read: bool


def cleanup_new_chats(now: datetime.datetime | None = None) -> int:
    """Drop new-chat marks older than the ask log; the number dropped.

    Only candidates are ever collected, so members at level Off would keep
    theirs forever. A paused member's new-chat marks wait for the pause to
    end, as their asks do.
    """
    now = now or timezone.now()
    return (
        models.MatrixRoomMember.objects.filter(
            new_chat_pending_at__lt=now - ASK_RETENTION
        )
        .exclude(user__matrix_profile__pause_until__gt=now)
        .update(new_chat_pending_at=None)
    )


def drop_pending(now: datetime.datetime) -> None:
    """Drop what is waiting to be mailed, unmailed, and the unread messages
    level All would list.

    Runs while chat mail is off, Matrix off included, so nothing from then is
    mailed days late once it is on again. Rows only: the homeserver is not
    asked. Level All's unread messages live on the homeserver, so their bound
    moves instead; the mail gap then counts from here, as if mailed.
    """
    models.MatrixAsk.objects.filter(settled_at__isnull=True).update(settled_at=now)
    models.MatrixRoomMember.objects.filter(
        new_chat_pending_at__lt=now - NEW_CHAT_MARK_KEPT
    ).update(new_chat_pending_at=None)
    models.MatrixUserProfile.objects.filter(email_level=models.EmailLevels.ALL).update(
        last_chat_mail_at=now
    )


def _morning_hour() -> int:
    hour = MatrixSettings.load().chat_mail_morning_hour
    if 0 <= hour <= 23:
        return hour
    # Stored before the setting had limits: an hour outside the day would fail
    # every run.
    return MatrixSettings().chat_mail_morning_hour


def _morning_at(now: datetime.datetime) -> datetime.datetime:
    """The morning hour of ``now``'s day, in UTC."""
    return now.astimezone(datetime.UTC).replace(
        hour=_morning_hour(), minute=0, second=0, microsecond=0
    )


def morning_due(profile: models.MatrixUserProfile, now: datetime.datetime) -> bool:
    """Whether the member's morning check is still to run today.

    A mail since the morning hour counts as done: it listed what the morning
    mail would.
    """
    morning_at = _morning_at(now)
    return (
        now >= morning_at
        and profile.morning_done_on != morning_at.date()
        and (
            profile.last_chat_mail_at is None or profile.last_chat_mail_at < morning_at
        )
    )


def _morning_check(profile: models.MatrixUserProfile, now: datetime.datetime) -> bool:
    return profile.email_level == models.EmailLevels.ALL and morning_due(profile, now)


def unread_bound(
    profile: models.MatrixUserProfile, now: datetime.datetime
) -> datetime.datetime:
    """Unread rows up to this time count as listed already.

    A member's first mail at level All lists nothing from before they chose
    it, nor anything older than the ask log.
    """
    times = [
        profile.last_chat_mail_at,
        profile.email_level_changed_at,
        now - ASK_RETENTION,
    ]
    return max(time for time in times if time is not None)


def joined_project_members() -> QuerySet[models.MatrixRoomMember]:
    # Only project rooms have a page the mail can link to, and only a member
    # still in the room can open it.
    return models.MatrixRoomMember.objects.filter(
        membership_state=models.MembershipStates.JOINED,
        room__state=models.RoomStates.ACTIVE,
        room__content_type=ContentType.objects.get_for_model(Project),
    )


def _pending_asks() -> QuerySet[models.MatrixAsk]:
    # Only project rooms have a page the mail can link to, and only a member
    # still in the room can open it; a removed member's asks age out unmailed.
    return models.MatrixAsk.objects.filter(
        Exists(
            models.MatrixRoomMember.objects.filter(
                room=OuterRef("room"),
                user=OuterRef("target"),
                membership_state=models.MembershipStates.JOINED,
            )
        ),
        settled_at__isnull=True,
        room__state=models.RoomStates.ACTIVE,
        room__content_type=ContentType.objects.get_for_model(Project),
    )


def _pending_new_chats() -> QuerySet[models.MatrixRoomMember]:
    return joined_project_members().filter(new_chat_pending_at__isnull=False)


def _not_paused(now: datetime.datetime) -> Q:
    return Q(pause_until__isnull=True) | Q(pause_until__lte=now)


def candidate_profiles(now: datetime.datetime) -> QuerySet[models.MatrixUserProfile]:
    """Profiles of the members who opted in, haven't paused the mail, and have
    something that can be due.

    Only an item at least an hour old makes the member a candidate; younger
    ones still go in the mail it starts. After the morning hour, members at
    level All are candidates with nothing pending too, until their morning
    check has run.
    """
    due_since = now - ASK_DUE_AFTER
    can_be_due = Q(
        Exists(
            _pending_asks().filter(target=OuterRef("user"), origin_ts__lte=due_since)
        )
    ) | Q(
        Exists(
            _pending_new_chats().filter(
                user=OuterRef("user"), new_chat_pending_at__lte=due_since
            )
        )
    )
    morning_at = _morning_at(now)
    if now >= morning_at:
        # morning_due, as a query.
        can_be_due |= Q(
            Exists(joined_project_members().filter(user=OuterRef("user"))),
            Q(morning_done_on__isnull=True) | Q(morning_done_on__lt=morning_at.date()),
            Q(last_chat_mail_at__isnull=True) | Q(last_chat_mail_at__lt=morning_at),
            email_level=models.EmailLevels.ALL,
        )
    return (
        models.MatrixUserProfile.objects.exclude(email_level=models.EmailLevels.OFF)
        .filter(_not_paused(now))
        .filter(user__is_active=True, user__notifications_enabled=True)
        .exclude(user__email="")
        # What core_utils.is_robot_user checks, as a query.
        .exclude(user__username__in=core_utils.ROBOT_USERNAMES)
        .filter(can_be_due)
        .select_related("user")
        .order_by("pk")
    )


def _parse_rows(rows, bot_user_id):
    """The rows' ids, newest first, without the bot's and without repeats."""
    parsed = {}
    for row in rows:
        event = row.get("event")
        if not isinstance(event, dict):
            continue
        room_id = row.get("room_id")
        event_id = event.get("event_id")
        sender = event.get("sender")
        if not (
            isinstance(room_id, str)
            and isinstance(event_id, str)
            and isinstance(sender, str)
        ):
            continue
        if sender == bot_user_id or event_id in parsed:
            continue
        parsed[event_id] = _Row(
            room_id=room_id,
            event_id=event_id,
            sender=sender,
            ts=row["ts"],
            read=row.get("read") is True,
        )
    return sorted(parsed.values(), key=lambda row: row.ts, reverse=True)


def collect(profile: models.MatrixUserProfile, now: datetime.datetime) -> PendingMail:
    """What the member's next mail would hold, settling the asks it never will.

    An ask is held for the mail while its row is unread. A read ask is settled
    at once, and so is one without a row, as the room is muted or the event
    gone; unless the read stopped before the ask's time, as its row may be on a
    page that wasn't read. Such an ask, behind the rows the read returned,
    waits until it is ``HELD_ASK_MAX_AGE`` old and is then settled unmailed.

    A new chat has no row to go by: a member added to a room welcomed earlier
    has none in it. So it is dropped once the member starts a web chat session
    after the join, as Waldur showed them the room then; and once its project
    is removed outright, which leaves nothing to name or link to.

    At level All, every room the member is in with unread rows newer than
    ``unread_bound`` goes in too. Nothing settles those: the next mail's bound
    leaves them out.
    """
    user = profile.user
    pending = PendingMail(user=user, profile=profile, rooms=[])
    members = list(
        _pending_new_chats()
        .filter(user=user)
        .select_related("room")
        .prefetch_related("room__scope__customer")
    )
    # The query leaves out members with none, which the type can't tell.
    joined_at = {m.pk: m.new_chat_pending_at or now for m in members}
    seen_at = profile.last_web_session_at
    dropped = {
        m.pk
        for m in members
        if m.room.project is None or (seen_at is not None and seen_at > joined_at[m.pk])
    }
    if dropped:
        # Else they'd keep the member a candidate until the daily cleanup.
        models.MatrixRoomMember.objects.filter(pk__in=dropped).update(
            new_chat_pending_at=None
        )
    new_chats = [m for m in members if m.pk not in dropped]
    asks = list(
        _pending_asks()
        .filter(target=user)
        .select_related("room")
        .prefetch_related("room__scope__customer")
        .order_by("origin_ts", "pk")
    )
    lists_unread = profile.email_level == models.EmailLevels.ALL
    # Unread rows alone make a mail due only at the morning check.
    if not asks and not new_chats and not _morning_check(profile, now):
        return pending

    starts = [ask.origin_ts for ask in asks] + [joined_at[m.pk] for m in new_chats]
    reads_from = [start - NOTIFICATIONS_SLACK for start in starts]
    bound = unread_bound(profile, now)
    if lists_unread:
        # Compared with row times directly, so it needs no slack.
        reads_from.append(bound)
    result = matrix_client.list_notifications(
        profile.matrix_user_id, since=min(reads_from)
    )
    oldest_ts = min((row["ts"] for row in result.rows), default=None)
    rows = _parse_rows(result.rows, matrix_client.get_bot_user_id())
    by_event = {row.event_id: row for row in rows}

    included: dict[int, list[models.MatrixAsk]] = {}
    settled = []
    held = dropped = 0
    for ask in asks:
        # A project removed outright leaves nothing to name or link to.
        if ask.room.project is None:
            continue
        row = by_event.get(ask.event_id)
        if row is not None:
            if row.read:
                settled.append(ask.pk)
            else:
                included.setdefault(ask.room.pk, []).append(ask)
        elif result.complete or (
            oldest_ts is not None and ask.origin_ts.timestamp() * 1000 > oldest_ts
        ):
            settled.append(ask.pk)
        elif oldest_ts is not None and ask.origin_ts < now - HELD_ASK_MAX_AGE:
            settled.append(ask.pk)
            dropped += 1
        else:
            held += 1
    if settled:
        models.MatrixAsk.objects.filter(pk__in=settled).update(settled_at=now)
    if held or dropped:
        logger.warning(
            "The notifications read for user %s stopped short; %s older asks "
            "wait, %s too old to wait are settled unmailed",
            user.pk,
            held,
            dropped,
        )

    unlisted: dict[str | None, datetime.datetime] = {}
    if lists_unread:
        bound_ms = bound.timestamp() * 1000
        # The rows are newest first, so each room keeps its oldest.
        for row in rows:
            if not row.read and row.ts > bound_ms:
                unlisted[row.room_id] = datetime.datetime.fromtimestamp(
                    row.ts / 1000, tz=datetime.UTC
                )

    new_chat_in = {m.room.pk: m for m in new_chats}
    rooms = {room_asks[0].room.pk: room_asks[0].room for room_asks in included.values()}
    rooms.update({room_pk: m.room for room_pk, m in new_chat_in.items()})
    if unlisted:
        for member in (
            joined_project_members()
            .filter(user=user, room__room_id__in=unlisted)
            .select_related("room")
            .prefetch_related("room__scope__customer")
        ):
            # A project removed outright leaves nothing to name or link to.
            if member.room.project is not None:
                rooms.setdefault(member.room.pk, member.room)
    for room_pk, room in rooms.items():
        room_asks = included.get(room_pk, [])
        unread = [row for row in rows if row.room_id == room.room_id and not row.read]
        pending.rooms.append(
            RoomItem(
                room=room,
                asks=room_asks,
                new_chat=new_chat_in.get(room_pk),
                # Each included ask is an unread row itself; the template
                # shows the mention count only beside an unread count.
                unread_count=max(len(unread), len(room_asks)),
                sender_ids=list(dict.fromkeys(row.sender for row in unread)),
                unlisted_since=unlisted.get(room.room_id),
            )
        )
    pending.rooms.sort(key=_room_order)
    return pending


def _room_order(item: RoomItem):
    # The room waiting longest first; rooms with only unread messages last.
    oldest = item.oldest_at()
    return (oldest is None, oldest or item.unlisted_since, item.room.pk)


def is_due(pending: PendingMail, now: datetime.datetime) -> bool:
    oldest = pending.oldest_due_at()
    if oldest is not None and oldest <= now - ASK_DUE_AFTER:
        return True
    return _morning_check(pending.profile, now) and pending.has_unlisted()


def _one_line(text):
    # A line break in a header makes Django refuse to send the mail.
    return " ".join(text.split())


def _sender_names(matrix_user_ids):
    """Waldur names of Matrix users, or the Matrix id where there is none."""
    names = {
        profile.matrix_user_id: profile.user.full_name
        for profile in models.MatrixUserProfile.objects.filter(
            matrix_user_id__in=matrix_user_ids
        ).select_related("user")
    }
    return {
        matrix_user_id: names.get(matrix_user_id) or matrix_user_id
        for matrix_user_id in matrix_user_ids
    }


def _subject(pending, names):
    """``(kind, sender, project)``: the strongest ask of a one-room mail."""
    if len(pending.rooms) != 1:
        return "summary", "", ""
    item = pending.rooms[0]
    project = item.room.project.name
    for kind in (models.AskKinds.MENTION, models.AskKinds.ROOM_MENTION):
        # The asks are oldest first.
        ask = next((ask for ask in item.asks if ask.kind == kind), None)
        if ask is not None:
            return kind, names[ask.sender], project
    if item.new_chat is not None:
        return "new_chat", "", project
    return "unread", "", project


def _room_context(item, names):
    project = item.room.project
    senders = [names[sender] for sender in item.sender_ids]
    return {
        "project_name": project.name,
        "customer_name": project.customer.name,
        "link": core_utils.format_homeport_link(
            "projects/{uuid}/communication/", uuid=project.uuid.hex
        ),
        "unread_count": item.unread_count,
        "senders": senders[:SENDERS_SHOWN],
        "other_senders": max(len(senders) - SENDERS_SHOWN, 0),
        "mention_count": len(item.asks),
        "is_new_chat": item.new_chat is not None,
    }


def _context(pending, unsubscribe_token):
    names = _sender_names(
        {sender for item in pending.rooms for sender in item.sender_ids}
        | {ask.sender for item in pending.rooms for ask in item.asks}
    )
    kind, sender, project = _subject(pending, names)
    return {
        "user": pending.user,
        "site_name": SiteSettings.load().site_name,
        "subject_kind": kind,
        "subject_sender": _one_line(sender),
        "subject_project": _one_line(project),
        "room_count": len(pending.rooms),
        "rooms": [_room_context(item, names) for item in pending.rooms],
        # Opens the chat's notification settings, email among them.
        "settings_link": core_utils.format_homeport_link("chat/notifications/"),
        "unsubscribe_link": core_utils.format_homeport_link(
            "chat-email/unsubscribe/{token}/", token=unsubscribe_token
        ),
    }


def send(pending: PendingMail, now: datetime.datetime) -> bool:
    """Mail ``pending`` unless another run mailed the member since it was read,
    or the member can't be mailed any more: they changed their level
    or paused the mail, or the user was deactivated, opted out or lost their email.

    A claim that fails sends and settles nothing. The claim stays if sending
    fails, whether broadcast_mail raises or hands the mail to no one, so a
    failure waits out the gap like a mail would: one try per gap, until the
    items age out of the ask log. The asks and new chats stay pending for the
    run after it; at level All, unread rows from before the failed mail count
    as listed, as ``unread_bound`` reads the claim.
    """
    profile = pending.profile
    # The profile in hand keeps the value it was read with, so a second run
    # holding the same read finds the row changed. The user is checked with
    # Exists, not a join: Django turns an update with a join into
    # "id IN (SELECT ...)", which Postgres doesn't re-check against a row a
    # concurrent claim has just changed, so both runs would mail.
    claimed = models.MatrixUserProfile.objects.filter(
        _not_paused(now),
        Exists(
            User.all_objects.filter(
                pk=OuterRef("user_id"), is_active=True, notifications_enabled=True
            ).exclude(email="")
        ),
        pk=profile.pk,
        last_chat_mail_at=profile.last_chat_mail_at,
        email_level__in=[models.EmailLevels.MENTIONS, models.EmailLevels.ALL],
        # The mail lists what this level asks for, and its unsubscribe link
        # names this change time: changed since, the link would be dead.
        email_level=profile.email_level,
        email_level_changed_at=profile.email_level_changed_at,
    ).update(last_chat_mail_at=now)
    if not claimed:
        return False

    user = pending.user
    token = unsubscribe.mint(profile)
    with translation.override(user.preferred_language or settings.LANGUAGE_CODE):
        sent_to = core_utils.broadcast_mail(
            NOTIFICATION_APP,
            NOTIFICATION_EVENT,
            _context(pending, token),
            # The account, so that the mail is recorded for it; its
            # unsubscribe link is a secret field and is not kept.
            [user],
            headers=unsubscribe.one_click_headers(token) or None,
        )
    if not sent_to:
        # broadcast_mail has logged why: the server refused the mail, or the
        # mail type was switched off or unregistered since the run began.
        logger.warning(
            "Chat mail of user %s was not sent; its items wait for the next "
            "allowed run",
            user.pk,
        )
        return False
    models.MatrixAsk.objects.filter(
        pk__in=[ask.pk for item in pending.rooms for ask in item.asks]
    ).update(settled_at=now)
    models.MatrixRoomMember.objects.filter(
        pk__in=[item.new_chat.pk for item in pending.rooms if item.new_chat]
    ).update(new_chat_pending_at=None)
    return True


def _monotonic():
    return time.monotonic()


def _in_turn(candidates: QuerySet[models.MatrixUserProfile]):
    """The candidates, starting behind where the last run stopped."""
    resume_after = cache.get(RESUME_KEY)
    if resume_after is None:
        return iter(candidates)
    return itertools.chain(
        candidates.filter(pk__gt=resume_after), candidates.filter(pk__lte=resume_after)
    )


def run(now: datetime.datetime | None = None) -> int:
    """Send the chat mails that are due; how many were sent.

    Without ``now``, each member is handled at the time their turn comes.
    The run stops early at ``RUN_DEADLINE`` or after ``HOMESERVER_FAILURES_MAX``
    homeserver failures in a row, and the next one goes on from there.
    """
    if not is_mail_active():
        drop_pending(now or timezone.now())
        return 0
    started = _monotonic()
    sent = failures = 0
    last_pk = None
    try:
        for profile in _in_turn(candidate_profiles(now or timezone.now())):
            if _monotonic() - started > RUN_DEADLINE.total_seconds():
                logger.warning(
                    "Chat mail run stopped at its deadline after %s mails; the "
                    "next run goes on from there",
                    sent,
                )
                cache.set(RESUME_KEY, last_pk, RESUME_TTL)
                return sent
            last_pk = profile.pk
            mailed, failed = _handle(profile, now)
            sent += mailed
            if failed is not None:
                failures = failures + 1 if failed else 0
            if failures >= HOMESERVER_FAILURES_MAX:
                logger.warning(
                    "Chat mail run stopped after the homeserver failed %s times "
                    "in a row; the next run goes on from there",
                    failures,
                )
                cache.set(RESUME_KEY, last_pk, RESUME_TTL)
                return sent
    except SoftTimeLimitExceeded:
        if last_pk is not None:
            cache.set(RESUME_KEY, last_pk, RESUME_TTL)
        raise
    cache.delete(RESUME_KEY)
    return sent


def _handle(profile, now) -> tuple[bool, bool | None]:
    """``(mailed, homeserver failed)`` for one member; None for a member
    skipped before the homeserver was asked, which says nothing about it."""
    # A run can last minutes; a mail stamped with the run's start would
    # let the member's next one come that much early.
    at = now or timezone.now()
    if profile.last_chat_mail_at and profile.last_chat_mail_at > at - MAIL_GAP:
        return False, None
    morning = _morning_check(profile, at)
    try:
        pending = collect(profile, at)
        mailed = is_due(pending, at) and send(pending, at)
        # Done for today once mailed or nothing new was found. A lost
        # claim leaves it: another run has just mailed the member, or the
        # member can't be mailed now.
        if morning and (mailed or not pending.has_unlisted()):
            models.MatrixUserProfile.objects.filter(pk=profile.pk).update(
                morning_done_on=_morning_at(at).date()
            )
        return mailed, False
    except SoftTimeLimitExceeded:
        # Stop before the hard kill, which could land between a sent mail
        # and the settling of its items, and mail them again.
        raise
    except matrix_client.MatrixClientError as e:
        logger.warning(
            "Chat mail of user %s skipped, the homeserver failed: %s",
            profile.user.pk,
            type(e).__name__,
        )
        # A locked account is the homeserver answering, about that member.
        return False, not isinstance(e, matrix_client.MatrixUserLocked)
    except Exception as e:
        # One member's failure must not cost the others their mail; no
        # traceback, as its frames hold the notification rows.
        logger.error(
            "Chat mail of user %s failed: %s", profile.user.pk, type(e).__name__
        )
        return False, False
