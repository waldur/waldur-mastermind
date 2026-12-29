import base64
import dataclasses
import logging
from datetime import timedelta
from typing import Any

import httpx
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import File
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django_fsm import TransitionNotAllowed

from waldur_core.core import tasks as core_tasks
from waldur_core.core.models import User
from waldur_core.permissions.models import UserRole
from waldur_core.structure.models import Project
from waldur_mastermind.matrix_chat.settings_groups import (
    MatrixHomeserverSettings,
    MatrixSettings,
)

from . import (
    asks,
    bot_state,
    chat_mail,
    commands,
    formatting,
    history_backfill,
    livekit_client,
    matrix_client,
    models,
    os_push,
    project_facts,
    scopes,
    tickets,
)

logger = logging.getLogger(__name__)

# Power level granted to staff who self-join via the admin panel. 50 renders as
# the "Moderator" badge in Element — the same tier as customer owners.
STAFF_POWER_LEVEL = 50

# How long a task that must not act before the bot has posted (the notice that
# a room is closing, sent before its members are removed) waits for it.
BOT_POST_WAIT_SECONDS = 30

# Sent outbox messages are kept this long, for debugging delivery.
OUTBOX_RETENTION_DAYS = 7


def post_as_bot(room, body, reply_to="", wait=False, extra_content=None):
    """Queue ``body`` for the bot to post, encrypted, in ``room``.

    Rooms are encrypted and only the bot process holds the keys to post into
    them, so nothing else posts as the bot: a message waits in the outbox until
    the bot sends it. ``wait`` holds the caller until it has, or gives up quietly.
    """
    message = bot_state.enqueue(
        room, body, reply_to=reply_to, extra_content=extra_content
    )
    # Only a running bot is worth waiting for; otherwise the worker would sit
    # out the full wait for every room.
    if (
        wait
        and bot_state.is_bot_running(matrix_client.get_bot_user_id())
        and not bot_state.wait_until_sent(message, BOT_POST_WAIT_SECONDS)
    ):
        logger.warning("The bot has not posted %s in time", message.uuid)


# How long closing a room waits for the bot to export its history: past the
# bot's own limit on one export, within Celery's soft time limit.
EXPORT_WAIT_SECONDS = 15 * 60

# Deleting an export runs its post_delete handler, so Django loads every row it
# deletes; chunks keep the first run after an upgrade from loading them all.
EXPORT_CLEANUP_CHUNK_SIZE = 100


def _end_call_presence(room_id, matrix_user_id):
    """Disconnect a user who lost the room from its call, if they are in it.

    Best effort: LiveKit keeps a connected participant until removed, but a
    failure here must not undo or retry the removal from the room.
    """
    if not room_id or not livekit_client.is_configured():
        return
    try:
        removed = livekit_client.remove_from_call(room_id, matrix_user_id)
    except Exception:
        logger.warning(
            "Failed to remove %s from the call of room %s", matrix_user_id, room_id
        )
        return
    if removed:
        logger.info(
            "Removed %s participant(s) of %s from the call of room %s",
            removed,
            matrix_user_id,
            room_id,
        )


def _end_room_call(room_id):
    """Close a disabled room's call, whoever is still in it. Best effort."""
    if not livekit_client.is_configured():
        return
    try:
        livekit_client.end_call(room_id)
    except Exception:
        logger.warning("Failed to end the call of room %s", room_id)


def _record_left(member):
    _end_call_presence(member.room.room_id, member.matrix_user_id)
    member.membership_state = models.MembershipStates.LEFT
    member.manually_joined = False
    # A rejoin is no new chat, so the mark must not come back with it.
    member.new_chat_pending_at = None
    member.save(
        update_fields=["membership_state", "manually_joined", "new_chat_pending_at"]
    )


def _save_member(room, user, matrix_user_id, membership_state, power_level):
    """Set the member's power level in the room and record the membership."""
    defaults = {"matrix_user_id": matrix_user_id, "membership_state": membership_state}
    # Also when it is 0, so a level the user's roles no longer give is taken back.
    try:
        matrix_client.set_power_level(room.room_id, matrix_user_id, power_level)
        defaults["power_level"] = power_level
    except Exception:
        # The user is in the room by now, and revocation finds the rooms to
        # take them out of by this row, so it is written either way.
        logger.warning(
            "Failed to set the power level of %s in %s", matrix_user_id, room.room_id
        )
    _record_membership(room, user, defaults)


def _record_membership(room, user, defaults):
    """Save the membership; a member new to the room gets its earlier history,
    and the chat mail tells them about the room."""
    before = (
        models.MatrixRoomMember.objects.filter(room=room, user=user)
        .values_list("membership_state", flat=True)
        .first()
    )
    # A rejoin is a room they know. Staff joining with the button opened it
    # themselves, and their web session predates the join, so the mail's
    # "seen in Waldur" check couldn't drop it. Chat mail is only about
    # project rooms, so a mark in any other would never be settled. Nor is
    # one kept while nothing reads it.
    if (
        room.content_type_id == ContentType.objects.get_for_model(Project).id
        and defaults.get("membership_state") == models.MembershipStates.JOINED
        and before in (None, models.MembershipStates.INVITED)
        and not defaults.get("manually_joined")
        and asks.marks_new_chats()
    ):
        defaults = {**defaults, "new_chat_pending_at": timezone.now()}
    member, _ = models.MatrixRoomMember.objects.update_or_create(
        room=room, user=user, defaults=defaults
    )
    if before != member.membership_state and (
        member.membership_state == models.MembershipStates.JOINED
        or before is None
        or before in models.GONE_MEMBERSHIP_STATES
    ):
        history_backfill.request_member(member)
    return member


def _power_level_in_room(user, room):
    power_level = matrix_client.get_power_level_for_scope(user, room.scope)
    # Staff and support hold their level by joining with the Join button, not
    # by a role, so a role they also hold must not lower it.
    if models.MatrixRoomMember.objects.filter(
        models.STAFF_JOINED, room=room, user=user
    ).exists():
        return max(power_level, STAFF_POWER_LEVEL)
    return power_level


@shared_task(name="waldur_mastermind.matrix_chat.create_room")
def create_room(room_uuid):
    """Create a Matrix room and sync its members."""
    if not matrix_client.is_enabled():
        logger.info("Matrix integration is disabled, skipping room creation")
        return

    # Only one task creates a room at a time: the row stays locked until its
    # homeserver room is created and the row says so. A second task for the
    # same room -- queued again by ensure_room while this one waited behind a
    # busy queue, say -- finds it locked and leaves it, or finds it no longer
    # CREATING once the first is done. Creating it twice would leave a second
    # homeserver room behind. A worker that dies releases the lock with its
    # connection, so a lost creation can still be queued again.
    with transaction.atomic():
        room = (
            models.MatrixRoom.objects.select_for_update(skip_locked=True)
            .filter(uuid=room_uuid)
            .first()
        )
        if room is None:
            if models.MatrixRoom.objects.filter(uuid=room_uuid).exists():
                logger.info(
                    "Skipped creating Matrix room %s: another task is creating it",
                    room_uuid,
                )
            else:
                logger.error("MatrixRoom %s not found", room_uuid)
            return
        _create_locked_room(room)


def _is_left_behind(room_id):
    """Whether no Waldur room is this homeserver room, so its alias is free to
    move: a parked room gets its scope, and its alias, back on a preset load."""
    return not (
        models.MatrixRoom.objects.filter(room_id=room_id).exists()
        or models.ParkedMatrixRoom.objects.filter(room_id=room_id).exists()
    )


def _create_locked_room(room):
    """create_room's work on a room row its transaction holds locked."""
    # Every dispatch moves the row to CREATING first, so any other state means
    # an earlier task already handled it; creating again would leave a second
    # homeserver room behind and flip the working one to ERROR.
    if room.state != models.RoomStates.CREATING:
        logger.info(
            "Skipped creating Matrix room %s: already %s", room.uuid, room.state
        )
        return

    # A scope removed while this task waited has already passed pre_delete, so
    # a room created now would stay active and never be archived. No homeserver
    # room exists yet, so marking the row erred leaves nothing behind.
    scope = room.scope
    if scope is None or getattr(scope, "is_removed", False):
        room.set_erred()
        room.error_message = (
            f"The {room.content_type.name} was removed before its room was "
            "created, so retrying cannot succeed."
        )
        room.save(update_fields=["state", "error_message"])
        logger.info("Skipped creating Matrix room %s: scope removed", room.uuid)
        return

    try:
        with transaction.atomic():
            alias_localpart = None
            if room.project:
                # The whole UUID: a prefix collides on sequential UUIDs, and the
                # alias must come out the same when a room is reprovisioned.
                alias_localpart = f"{models.ROOM_ALIAS_PREFIX}{room.project.uuid.hex}"

            room_id, alias_was_set = matrix_client.create_room(
                name=room.room_name,
                alias_localpart=alias_localpart,
                can_take_alias=_is_left_behind,
            )

            room.room_id = room_id
            if alias_was_set:
                room.room_alias = f"#{alias_localpart}:{MatrixHomeserverSettings.load().homeserver_domain}"
            room.set_active()
            room.save(update_fields=["room_id", "room_alias", "state"])

            logger.info("Created Matrix room %s for %s", room_id, room.scope)

            # Also what brings a reprovisioned room's members back, whatever its
            # scope: they are read from the scope again, not from member rows.
            room_uuid = str(room.uuid)
            transaction.on_commit(lambda: sync_room_members.delay(room_uuid))

    except Exception as e:
        room.set_erred()
        room.error_message = str(e)
        room.save(update_fields=["state", "error_message"])
        logger.exception("Failed to create Matrix room for %s", room.scope)


WELCOME_CONTENT_KEY = "com.waldur.welcome"


def welcome_text(room):
    if room.project is None and (text := scopes.welcome(room)):
        return text
    creator = room.created_by
    creator_name = (
        formatting.escape_markdown(creator.full_name or creator.username)
        if creator
        else ""
    )
    if room.project is None:
        title = "**Welcome to this chat!**"
        intro = (
            f"{creator_name} started this chat."
            if creator
            else "Here you can talk, share files and start calls."
        )
    else:
        title = "**Welcome to this project's team chat!**"
        intro = (
            f"{creator_name} started this chat for the project team."
            if creator
            else "Here the project team can talk, share files and start calls."
        )
    return f"{title}\n\n{intro} Type @ and a name to notify someone."


def _welcome_members(room):
    """Post the room's welcome, once, when someone is in the room to get it."""
    # A first sync that joined nobody (the homeserver was down) would spend the
    # welcome on an empty room, and members joined later see it as history.
    if not models.MatrixRoomMember.objects.filter(
        room=room, membership_state=models.MembershipStates.JOINED
    ).exists():
        return
    # A conditional update, so two first syncs running at once welcome once,
    # made with the message in one transaction, so a welcome that could not be
    # queued is left for the next sync.
    try:
        with transaction.atomic():
            claimed = models.MatrixRoom.objects.filter(
                pk=room.pk, announced_at__isnull=True
            ).update(announced_at=timezone.now())
            if claimed:
                # An empty mention list keeps the creator the text names from
                # being pinged, while the message still counts as unread. The
                # marker lets homeport toast the welcome, the one bot message
                # that tells a member a new chat exists.
                post_as_bot(
                    room,
                    welcome_text(room),
                    extra_content={"m.mentions": {}, WELCOME_CONTENT_KEY: True},
                )
    except Exception:
        logger.exception("Failed to welcome the members of room %s", room.room_id)


@shared_task(name="waldur_mastermind.matrix_chat.sync_room_members")
def sync_room_members(room_uuid):
    """Bring the room's members in line with who its scope says belongs in it
    (scopes.members): provision, invite and join each active one, and kick
    anyone else. Staff and support who joined with Join stay."""
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        logger.warning("Room %s is not active, skipping sync", room.room_id)
        return

    scope = room.scope
    if scope is None:
        logger.warning("Room %s has no scope, skipping sync", room.room_id)
        return
    # A room of a kind of scope no app registered, such as an organization
    # room from before rooms had registered scopes, has no rule for who
    # belongs in it beyond a role on the object, which would bring in reader
    # and support roles and backfill them the room's history. It is left as
    # it is, as it always was.
    if not scopes.is_registered(scope):
        logger.info(
            "Room %s belongs to an unregistered kind of scope, skipping sync",
            room.room_id,
        )
        return

    # Deactivation leaves a user's roles, or whatever else puts them in the
    # room, in place, so the user's own flag is checked here.
    users = list(scopes.members(scope).filter(is_active=True).order_by("id"))
    # A member a sync adds to a room already welcomed is announced, if the
    # scope names their role: the notice is their "you were added" toast.
    announce = room.announced_at is not None
    joined_before = set(
        models.MatrixRoomMember.objects.filter(
            room=room, membership_state=models.MembershipStates.JOINED
        ).values_list("user_id", flat=True)
    )

    seen_users = set()
    for user in users:
        seen_users.add(user.id)

        try:
            matrix_user_id = matrix_client.ensure_user_exists(user)
            power_level = _power_level_in_room(user, room)

            # Ensure display name is up to date
            display_name = user.full_name or user.username
            try:
                matrix_client.set_display_name(matrix_user_id, display_name)
            except Exception:
                logger.warning("Failed to update display name for %s", matrix_user_id)

            # Rooms are invite-only, so even the appservice needs the bot's
            # invite before it can join the user.
            matrix_client.invite_user(room.room_id, matrix_user_id)
            try:
                matrix_client.join_room_as_user(room.room_id, matrix_user_id)
                membership_state = models.MembershipStates.JOINED
            except Exception:
                logger.warning(
                    "Auto-join failed for %s in %s, left as invited",
                    matrix_user_id,
                    room.room_id,
                )
                membership_state = models.MembershipStates.INVITED

            _save_member(room, user, matrix_user_id, membership_state, power_level)

            if (
                announce
                and membership_state == models.MembershipStates.JOINED
                and user.id not in joined_before
                and (role_label := scopes.role_label(user, scope))
            ):
                _announce_role(room, user, matrix_user_id, role_label, welcome=True)

            logger.info("Synced user %s to room %s", matrix_user_id, room.room_id)
        except Exception:
            logger.exception("Failed to sync user %s to room %s", user, room.room_id)

    # Kick members who no longer belong in the room
    stale_members = (
        models.MatrixRoomMember.objects.filter(room=room)
        .exclude(user_id__in=seen_users)
        .exclude(
            membership_state__in=[
                models.MembershipStates.LEFT,
                models.MembershipStates.BANNED,
            ]
        )
        .select_related("user")
    )
    for member in stale_members:
        # The members were read before the loop; one added since then comes
        # with an invite that may already have joined the user. Staff and
        # support who joined with the Join button hold no role here, and
        # stay while they may still join it.
        if models.keeps_room_access(member.user, room):
            continue
        try:
            matrix_client.kick_user(
                room.room_id, member.matrix_user_id, reason="Role removed in Waldur"
            )
            _record_left(member)
            logger.info(
                "Kicked stale member %s from room %s",
                member.matrix_user_id,
                room.room_id,
            )
        except Exception:
            logger.exception(
                "Failed to kick stale member %s from room %s",
                member.matrix_user_id,
                room.room_id,
            )

    _welcome_members(room)

    room.modified = timezone.now()
    room.save(update_fields=["modified"])


@shared_task(name="waldur_mastermind.matrix_chat.sync_project_members_to_room")
def sync_project_members_to_room(room_uuid):
    """The member sync under its first name, for its callers and for tasks
    queued before the rename; it syncs a room of any scope."""
    sync_room_members(room_uuid)


def resync_scope_rooms(scope):
    """Sync the members of the scope's active room once the current
    transaction commits. Apps call it when who belongs in the rooms of their
    scope changes."""
    content_type = ContentType.objects.get_for_model(scope)
    object_id = scope.pk

    def _dispatch():
        if not matrix_client.is_enabled():
            return
        for room_uuid in models.MatrixRoom.objects.filter(
            content_type=content_type,
            object_id=object_id,
            state=models.RoomStates.ACTIVE,
        ).values_list("uuid", flat=True):
            sync_room_members.delay(str(room_uuid))

    transaction.on_commit(_dispatch)


def _welcome_after_join(room):
    """Welcome a room that a single join found unwelcomed, once its team is in."""
    # The room's first sync may still be joining the team. A sync joins
    # everyone before it welcomes, so nobody joins after the welcome and finds
    # it already read as history.
    if models.MatrixRoom.objects.filter(pk=room.pk, announced_at__isnull=True).exists():
        sync_room_members(str(room.uuid))


@shared_task(name="waldur_mastermind.matrix_chat.sync_rooms_of_role")
def sync_rooms_of_role(role_id):
    """Sync every active project room the role has holders in."""
    if not matrix_client.is_enabled():
        return

    rooms = models.get_project_rooms(
        UserRole.objects.filter(role_id=role_id, is_active=True)
    )
    for room_uuid in rooms.values_list("uuid", flat=True):
        sync_project_members_to_room.delay(str(room_uuid))


@shared_task(name="waldur_mastermind.matrix_chat.invite_user_to_room")
def invite_user_to_room(room_uuid, user_uuid, role_name=None):
    """Invite a single user to a Matrix room, announcing ``role_name`` if given."""
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        logger.warning("Room %s is not active, skipping invite", room.room_id)
        return

    try:
        user = User.objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return

    # A new role for someone already in the chat goes through the same invite,
    # which succeeds for them, but it doesn't add them to the chat.
    was_joined = models.MatrixRoomMember.objects.filter(
        room=room, user=user, membership_state=models.MembershipStates.JOINED
    ).exists()

    try:
        matrix_user_id = matrix_client.ensure_user_exists(user)
        power_level = _power_level_in_room(user, room)

        matrix_client.invite_user(room.room_id, matrix_user_id)
        try:
            matrix_client.join_room_as_user(room.room_id, matrix_user_id)
            membership_state = models.MembershipStates.JOINED
        except Exception:
            logger.warning(
                "Auto-join failed for %s in %s, left as invited",
                matrix_user_id,
                room.room_id,
            )
            membership_state = models.MembershipStates.INVITED

        _save_member(room, user, matrix_user_id, membership_state, power_level)

        # Rooms are encrypted, so a message posted before the user has joined
        # is encrypted without their devices and they could never read it.
        if membership_state == models.MembershipStates.JOINED:
            _welcome_after_join(room)
            if role_name:
                _announce_role(
                    room, user, matrix_user_id, role_name, welcome=not was_joined
                )
                # Only a project role adds one person to a chat that already
                # exists; a customer role fans out over every project room.
                if not was_joined:
                    os_push.queue_added(user.pk, room.pk)

        logger.info("Invited user %s to room %s", matrix_user_id, room.room_id)
    except Exception:
        logger.exception("Failed to invite user %s to room %s", user, room.room_id)


def _announce_role(room, user, matrix_user_id, role_name, welcome):
    full_name = formatting.escape_markdown(user.full_name or user.username)
    # The mention gives the member a badge on the room. For a member this grant
    # just added, the marker makes it their "you were added" toast in homeport.
    extra_content = {"m.mentions": {"user_ids": [matrix_user_id]}}
    if welcome:
        extra_content[WELCOME_CONTENT_KEY] = True
    try:
        post_as_bot(
            room,
            scopes.role_notice(room.scope).format(
                name=full_name, role=formatting.escape_markdown(role_name)
            ),
            extra_content=extra_content,
        )
    except Exception:
        logger.exception(
            "Failed to announce the role of %s in room %s", matrix_user_id, room.room_id
        )


@shared_task(name="waldur_mastermind.matrix_chat.staff_join_room")
def staff_join_room(room_uuid, user_uuid):
    """Add a staff member to a Matrix room with a Moderator badge and announce it."""
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        logger.warning("Room %s is not active, skipping staff join", room.room_id)
        return

    try:
        user = User.objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return

    try:
        matrix_user_id = matrix_client.ensure_user_exists(user)

        display_name = user.full_name or user.username
        try:
            matrix_client.set_display_name(matrix_user_id, display_name)
        except Exception:
            logger.warning("Failed to update display name for %s", matrix_user_id)

        matrix_client.invite_user(room.room_id, matrix_user_id)
        try:
            matrix_client.join_room_as_user(room.room_id, matrix_user_id)
            membership_state = models.MembershipStates.JOINED
        except Exception:
            logger.warning(
                "Auto-join failed for staff %s in %s, left as invited",
                matrix_user_id,
                room.room_id,
            )
            membership_state = models.MembershipStates.INVITED

        matrix_client.set_power_level(room.room_id, matrix_user_id, STAFF_POWER_LEVEL)

        _record_membership(
            room,
            user,
            {
                "matrix_user_id": matrix_user_id,
                "power_level": STAFF_POWER_LEVEL,
                "membership_state": membership_state,
                "manually_joined": True,
            },
        )
        # Opening a project's chat can make a staff member its first member.
        if membership_state == models.MembershipStates.JOINED:
            _welcome_after_join(room)

        full_name = user.full_name or user.username
        try:
            post_as_bot(
                room, f"{formatting.escape_markdown(full_name)} joined the room."
            )
        except Exception:
            logger.warning("Failed to announce staff join in room %s", room.room_id)

        logger.info("Staff %s joined room %s", matrix_user_id, room.room_id)
    except Exception:
        logger.exception("Failed to add staff %s to room %s", user, room.room_id)


@shared_task(name="waldur_mastermind.matrix_chat.prune_web_devices")
def prune_web_devices(matrix_user_id, keep_device_id=None):
    """Sign out a user's web chat devices that are stale or over the limit.

    `keep_device_id` is the session that triggered the prune, which may not
    have been seen by the homeserver yet.
    """
    # Open drawers outlive switching chat off, so this does not need it on.
    if not matrix_client.is_homeserver_configured():
        return

    marked_at = matrix_client.get_web_session_mark(matrix_user_id)
    try:
        web_devices = matrix_client.list_web_devices(matrix_user_id)
    except matrix_client.MatrixUserLocked:
        # A locked account refuses the listing, and its devices just the same.
        # The user stays marked, for the prune after an unlock.
        return

    now_ms = int(timezone.now().timestamp() * 1000)
    stale = matrix_client.stale_web_devices(
        web_devices, now_ms, keep_device_id=keep_device_id
    )
    signed_out = _sign_out_devices(matrix_user_id, stale)

    left = {device["device_id"] for device in web_devices} - signed_out
    # A prune started by a new session always leaves that session's device.
    if not left and not keep_device_id:
        matrix_client.clear_web_session_mark(matrix_user_id, marked_at)


def _sign_out_devices(matrix_user_id, device_ids):
    """Sign out each device and return the IDs that were signed out."""
    signed_out = set()
    for device_id in device_ids:
        try:
            matrix_client.logout_device(matrix_user_id, device_id)
            signed_out.add(device_id)
        except Exception:
            logger.exception(
                "Failed to sign out web device %s of %s", device_id, matrix_user_id
            )
    return signed_out


# Revocations have to outlast a homeserver restart. retry_backoff=True would
# start at one second and spend every retry within seconds. From 30, Celery's
# default jitter waits up to 30, 60, ... 600 s per retry, about 25 minutes at
# most in all, and keeps a bulk deactivation's tasks from retrying in lockstep.
# Only transport and homeserver errors are worth retrying.
REVOCATION_RETRY: dict[str, Any] = dict(
    autoretry_for=(matrix_client.MatrixClientError, httpx.HTTPError),
    retry_backoff=30,
    retry_backoff_max=600,
    max_retries=6,
)


@shared_task(
    name="waldur_mastermind.matrix_chat.scrub_temporary_matrix_password",
    # The password lets anyone who saw it sign in, so keep trying.
    **REVOCATION_RETRY,
)
def scrub_temporary_matrix_password(matrix_user_id, lease="", escrowed=False):
    """Replace the temporary password an encryption reset was given.

    Runs when the new recovery key is escrowed, when the reset's lease is
    released or runs out, and from the periodic sweep. Skipped while a reset of
    the same user is under way and may still need its password: a newer one
    always, and the one that took ``lease`` until its key is escrowed
    (``escrowed``). So a run that comes early, as with an eager Celery that runs
    the lease-time scrub at once, leaves the password to the later ones.
    Decided under the profile's lock, so a late retry can't replace a newer
    reset's password between the check and the write.
    """
    with transaction.atomic():
        profile = (
            models.MatrixUserProfile.objects.select_for_update()
            .filter(matrix_user_id=matrix_user_id)
            .first()
        )
        if (
            profile
            and profile.crypto_lease_kind == models.CryptoLeaseKinds.RESET
            and profile.crypto_lease
            and (profile.crypto_lease != lease or not escrowed)
            and profile.crypto_lease_expires_at
            and profile.crypto_lease_expires_at > timezone.now()
        ):
            return
        matrix_client.set_password(matrix_user_id, matrix_client.new_password())
        if profile:
            profile.crypto_temporary_password_until = None
            profile.save(update_fields=["crypto_temporary_password_until"])


@shared_task(name="waldur_mastermind.matrix_chat.scrub_expired_temporary_passwords")
def scrub_expired_temporary_passwords():
    """Replace any reset password whose scrub task was lost or kept failing."""
    for matrix_user_id in models.MatrixUserProfile.objects.filter(
        crypto_temporary_password_until__lt=timezone.now()
    ).values_list("matrix_user_id", flat=True):
        scrub_temporary_matrix_password.delay(matrix_user_id)


@shared_task(name="waldur_mastermind.matrix_chat.prune_all_web_devices")
def prune_all_web_devices():
    """Prune the idle web devices of every user who may still have one, daily.

    Pruning on session start never reaches users who do not come back, and a
    homeserver without access_token_ttl leaves their tokens valid for a week.
    Users with no web device left are not asked about.
    """
    if not matrix_client.is_homeserver_configured():
        return
    # Each user's task would fail on its own and log the same outage; the next
    # daily run catches up.
    if not matrix_client.is_homeserver_reachable():
        logger.warning("Homeserver does not answer, skipping web device pruning")
        return
    for matrix_user_id in models.MatrixUserProfile.objects.filter(
        provisioned=True, last_web_session_at__isnull=False
    ).values_list("matrix_user_id", flat=True):
        prune_web_devices.delay(matrix_user_id)


@shared_task(
    name="waldur_mastermind.matrix_chat.end_deleted_user_access",
    # A retry lists the devices again, so only the ones still there are retried.
    **REVOCATION_RETRY,
)
def end_deleted_user_access(matrix_user_id, room_ids=()):
    """Remove a deleted user from their rooms, sign out all their devices,
    replace their Matrix password and lock the account for good."""
    # Open drawers outlive switching chat off, so this does not need it on.
    if not matrix_client.is_homeserver_configured():
        return
    # As in kick_user: a stored ID can map onto the bot, and none of this is
    # done to the bot.
    if matrix_user_id == matrix_client.get_bot_user_id():
        logger.warning("Not ending the Matrix access of the bot %s", matrix_user_id)
        return
    reason = "Account deleted in Waldur"
    for room_id in room_ids:
        try:
            matrix_client.kick_user(room_id, matrix_user_id, reason=reason)
        except Exception:
            # The membership rows are gone with the user, so the kick is
            # retried on its own rather than through them.
            logger.warning("Failed to kick %s from room %s", matrix_user_id, room_id)
            kick_from_room.delay(room_id, matrix_user_id, reason)
            continue
        _end_call_presence(room_id, matrix_user_id)
    locked, logout_error = _sign_out_all(matrix_user_id)
    scramble_error = None
    try:
        # The user may have generated the password and still know it, and an
        # account unlocked later, for a new user who gets this Matrix ID,
        # would accept it. The admin API also signs out the devices that the
        # sign-out above could not.
        matrix_client.set_password(
            matrix_user_id, matrix_client.new_password(), logout_devices=True
        )
        logout_error = None
    except matrix_client.MatrixUserNotFound:
        # A profile kept through a move to another homeserver, for one.
        logger.info("Deleted %s has no account on the homeserver", matrix_user_id)
        return
    except matrix_client.MatrixAccountIsHomeserverAdmin as e:
        # The deleted user was linked to it before that was refused. The
        # account is its admin's, who keeps the password and is not locked out.
        logger.warning(
            "Matrix password of deleted %s not replaced and its account not "
            "locked: it is a homeserver admin's",
            matrix_user_id,
        )
        if logout_error:
            raise logout_error from e
        return
    except matrix_client.MatrixAdminRequired as e:
        # The lock goes through the same API, so it is not tried either.
        # Retrying cannot help until an operator makes the API usable.
        logger.warning(
            "Matrix password of deleted %s not replaced, and its account %s: %s",
            matrix_user_id,
            "locked already" if locked else "left unlocked",
            e,
        )
        if logout_error:
            raise logout_error from e
        return
    except (matrix_client.MatrixClientError, httpx.HTTPError) as e:
        # Retried below, once the lock has been tried.
        scramble_error = e
    if not locked:
        _lock_after_sign_out(matrix_user_id, logout_error)
    if scramble_error:
        raise scramble_error
    logger.info("Ended Matrix access of deleted %s", matrix_user_id)


def _sign_out_all(matrix_user_id):
    """Sign out every device of the user.

    Returns whether the account is locked already, and the error if the
    sign-out failed. A locked account refuses the sign-out, which is no
    failure: it refuses its devices just the same, and no retry could sign
    them out.
    """
    try:
        matrix_client.logout_all_devices(matrix_user_id)
    except matrix_client.MatrixUserLocked:
        return True, None
    except (matrix_client.MatrixClientError, httpx.HTTPError) as e:
        return False, e
    logger.info("Signed out every Matrix device of %s", matrix_user_id)
    return False, None


def _lock_after_sign_out(matrix_user_id, logout_error):
    """Lock an account whose devices were just signed out.

    The lock comes last, as a locked account refuses the appservice too, and
    the sign-out acts through it. A sign-out that failed is therefore retried
    only while the account is not locked. Locked, the devices left behind are
    refused like any other, but work again if the account is ever unlocked.
    """
    try:
        locked = matrix_client.set_locked(matrix_user_id, True)
    except matrix_client.MatrixUserNotFound:
        # Nothing to lock, and no device that a retry could sign out.
        logger.info("%s has no account on the homeserver", matrix_user_id)
        return
    except matrix_client.MatrixAdminRequired as e:
        # Retrying cannot help until an operator makes the admin API usable.
        logger.warning("Matrix account left unlocked: %s", e)
        locked = False
    if logout_error:
        if not locked:
            raise logout_error
        logger.warning(
            "Locked %s after its devices could not be signed out: %s",
            matrix_user_id,
            logout_error,
        )


@shared_task(
    name="waldur_mastermind.matrix_chat.end_matrix_access",
    # A retry lists the devices again, so only the ones still there are retried.
    **REVOCATION_RETRY,
)
def end_matrix_access(user_uuid):
    """Sign out all of a deactivated user's Matrix devices, remove them from
    their rooms and lock their Matrix account, so neither the drawer nor an
    external client keeps access or signs in again."""
    # Open drawers outlive switching chat off, so this does not need it on.
    if not matrix_client.is_homeserver_configured():
        return

    # all_objects: the user has just been deactivated.
    try:
        user = User.all_objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return
    # Retries run for minutes; a user reactivated meanwhile keeps access.
    if user.is_active:
        return

    # Rooms are left even if the logout fails: one device the homeserver keeps
    # rejecting must not keep the user in every room through all retries.
    locked, logout_error = False, None
    profile = models.MatrixUserProfile.objects.filter(user=user).first()
    if profile:
        locked, logout_error = _sign_out_all(profile.matrix_user_id)

    memberships = (
        models.MatrixRoomMember.objects.filter(user=user, room__room_id__gt="")
        .exclude(membership_state__in=models.GONE_MEMBERSHIP_STATES)
        .select_related("room")
    )
    for member in memberships:
        _kick_or_retry(member, "Account deactivated in Waldur")

    error = None
    if profile and not locked:
        try:
            _lock_after_sign_out(profile.matrix_user_id, logout_error)
        except (matrix_client.MatrixClientError, httpx.HTTPError) as e:
            error = e

    # A reactivation committed meanwhile may have unlocked the account and
    # synced the rooms before this locked it and kicked, and nothing would
    # undo that. Its task does, and takes over from any retry of this one.
    if User.all_objects.filter(pk=user.pk, is_active=True).exists():
        restore_matrix_access.delay(user_uuid)
        return
    if error:
        raise error


@shared_task(
    name="waldur_mastermind.matrix_chat.restore_matrix_access",
    **REVOCATION_RETRY,
)
def restore_matrix_access(user_uuid):
    """Unlock a reactivated user's Matrix account, then bring them back into
    the rooms deactivation removed them from.

    One task, as the room syncs join rooms as the user, which a locked account
    refuses, and separate tasks run in no fixed order.
    """
    # As in end_matrix_access: deactivation locks while chat is switched off.
    if not matrix_client.is_homeserver_configured():
        return
    try:
        user = User.all_objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return
    # Retries run for minutes; a user deactivated again meanwhile stays locked.
    if not user.is_active:
        return

    profile = models.MatrixUserProfile.objects.filter(user=user).first()
    if profile:
        matrix_user_id = profile.matrix_user_id
        error = None
        try:
            matrix_client.set_locked(matrix_user_id, False)
            logger.info("Unlocked the Matrix account of %s", matrix_user_id)
        except matrix_client.MatrixAdminRequired as e:
            # Deactivation could not lock the account then, unless the admin
            # API stopped being usable since: such an account stays locked
            # until it is unlocked on the homeserver.
            logger.warning("Matrix account may still be locked: %s", e)
        except (matrix_client.MatrixClientError, httpx.HTTPError) as e:
            error = e

        # A deactivation committed meanwhile may have locked the account
        # before this unlocked it, and nothing would lock it again. Its task
        # does, and takes over from any retry of this one.
        if not User.all_objects.filter(pk=user.pk, is_active=True).exists():
            end_matrix_access.delay(user_uuid)
            return
        if error:
            raise error

    if not matrix_client.is_enabled():
        return
    _queue_room_syncs_of(user)


def _queue_room_syncs_of(user):
    """Queue a member sync of every room the user may belong in."""
    for room_uuid in models.get_project_rooms(
        UserRole.objects.filter(user=user, is_active=True)
    ).values_list("uuid", flat=True):
        sync_project_members_to_room.delay(str(room_uuid))
    # Rooms of other registered scopes have no role to find them by.
    # Deactivation left the user's member rows in the rooms they were in, and
    # a scope that can say which of its objects put the user in a room
    # (scope_ids_for_user) also names those whose sync skipped the user while
    # inactive. Each sync asks the scope again.
    project_ct = ContentType.objects.get_for_model(Project)
    other_cts = [ct for ct in scopes.registered_content_types() if ct != project_ct]
    rooms = Q(content_type__in=other_cts, members__user=user)
    if (named := scopes.rooms_of_user(user)) is not None:
        rooms |= named & ~Q(content_type=project_ct)
    for room_uuid in (
        models.MatrixRoom.objects.filter(rooms, state=models.RoomStates.ACTIVE)
        .values_list("uuid", flat=True)
        .distinct()
    ):
        sync_room_members.delay(str(room_uuid))


@shared_task(
    name="waldur_mastermind.matrix_chat.provision_user_and_sync_rooms",
    # Nothing else brings the user into project rooms they were left out of,
    # so this has to outlast a homeserver restart too.
    **REVOCATION_RETRY,
)
def provision_user_and_sync_rooms(user_uuid):
    """Give a user their Matrix account, then bring them into their rooms.

    The account first: room syncs running side by side would each try to
    create it, and the ones that lost would leave the user out.
    """
    if not matrix_client.is_enabled():
        return
    try:
        user = User.objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.info("User %s is gone or deactivated, not provisioning", user_uuid)
        return
    matrix_client.ensure_user_exists(user)
    _queue_room_syncs_of(user)


def _kick_or_retry(member, reason):
    try:
        matrix_client.kick_user(
            member.room.room_id, member.matrix_user_id, reason=reason
        )
    except Exception:
        # Not recorded as left until the homeserver confirms it.
        logger.warning(
            "Failed to kick %s from room %s, retrying",
            member.matrix_user_id,
            member.room.room_id,
        )
        kick_member.delay(member.uuid.hex, reason)
        return
    _record_left(member)


@shared_task(
    name="waldur_mastermind.matrix_chat.kick_member",
    **REVOCATION_RETRY,
)
def kick_member(member_uuid, reason):
    """Remove one membership from its room, whatever the room's state."""
    if not matrix_client.is_homeserver_configured():
        return
    member = (
        models.MatrixRoomMember.objects.filter(uuid=member_uuid)
        .exclude(membership_state__in=models.GONE_MEMBERSHIP_STATES)
        .select_related("room")
        .first()
    )
    if not member or not member.room.room_id:
        return
    # A retry can run long after its cause: a user reactivated, or a room
    # reactivated, meanwhile stays.
    if (
        member.user
        and member.room.state == models.RoomStates.ACTIVE
        and models.keeps_room_access(member.user, member.room)
    ):
        return
    matrix_client.kick_user(member.room.room_id, member.matrix_user_id, reason=reason)
    _record_left(member)


@shared_task(
    name="waldur_mastermind.matrix_chat.kick_from_room",
    **REVOCATION_RETRY,
)
def kick_from_room(room_id, matrix_user_id, reason):
    """Kick a Matrix ID that no membership row tracks any more."""
    if not matrix_client.is_homeserver_configured():
        return
    matrix_client.kick_user(room_id, matrix_user_id, reason=reason)
    _end_call_presence(room_id, matrix_user_id)


@shared_task(name="waldur_mastermind.matrix_chat.staff_leave_room")
def staff_leave_room(room_uuid, user_uuid):
    """Remove a staff member from a Matrix room (voluntary leave) and announce it."""
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        logger.warning("Room %s is not active, skipping staff leave", room.room_id)
        return

    # all_objects covers users deactivated after dispatch — leaving them
    # joined to the room would be a silent revocation gap.
    try:
        user = User.all_objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return

    member = models.MatrixRoomMember.objects.filter(room=room, user=user).first()
    matrix_user_id = _resolve_matrix_user_id(user, member)
    if not matrix_user_id:
        logger.info("Staff %s has no Matrix identity, nothing to leave", user)
        return

    full_name = user.full_name or user.username
    # Announce before leaving so the departure is attributed while the member
    # is still present in the room.
    try:
        post_as_bot(room, f"{formatting.escape_markdown(full_name)} left the room.")
    except Exception:
        logger.warning("Failed to announce staff leave in room %s", room.room_id)

    try:
        matrix_client.leave_room_as_user(room.room_id, matrix_user_id)
    except Exception:
        logger.exception(
            "Failed to leave room %s as staff %s", room.room_id, matrix_user_id
        )

    if member:
        _record_left(member)
    else:
        _end_call_presence(room.room_id, matrix_user_id)
    logger.info("Staff %s left room %s", matrix_user_id, room.room_id)


def _resolve_matrix_user_id(user, member):
    """Find a user's canonical Matrix ID from their room record or profile.

    The MatrixRoomMember row is per-room bookkeeping that can be missing while
    the user is still joined on the homeserver, so the durable MatrixUserProfile
    is the reliable fallback. None means the user was never provisioned to
    Matrix and therefore cannot be in any room.
    """
    if member and member.matrix_user_id:
        return member.matrix_user_id
    profile = models.MatrixUserProfile.objects.filter(user=user).first()
    return profile.matrix_user_id if profile else None


@shared_task(
    name="waldur_mastermind.matrix_chat.kick_user_from_room",
    # User.DoesNotExist is a permanent miss and is not retried.
    **REVOCATION_RETRY,
)
def kick_user_from_room(room_uuid, user_uuid):
    """Remove a user from a Matrix room.

    Kicks the user's canonical Matrix ID rather than gating on a
    MatrixRoomMember row, which can be absent while the user is still joined.
    Failures propagate so Celery retries them: a swallowed error would leave a
    revoked user with chat access indefinitely.
    """
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        return

    # Deactivation IS the revocation trigger here — User.objects (the active
    # manager) silently skips the row, leaving the user joined to the room
    # with a live access token. all_objects is the only correct queryset.
    try:
        user = User.all_objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        logger.error("User %s not found", user_uuid)
        return

    # Retries run for minutes; a role granted again meanwhile keeps the user in.
    if models.keeps_room_access(user, room):
        return

    member = models.MatrixRoomMember.objects.filter(room=room, user=user).first()
    matrix_user_id = _resolve_matrix_user_id(user, member)
    if not matrix_user_id:
        logger.info("User %s has no Matrix identity, nothing to kick", user)
        return

    matrix_client.kick_user(
        room.room_id, matrix_user_id, reason="Role revoked in Waldur"
    )

    if member:
        _record_left(member)
    else:
        _end_call_presence(room.room_id, matrix_user_id)
    logger.info("Kicked user %s from room %s", matrix_user_id, room.room_id)


@shared_task(name="waldur_mastermind.matrix_chat.export_room_history")
def export_room_history(export_uuid):
    """Ask the bot to export a room's history.

    Rooms are encrypted and only the bot process holds their keys, so the bot
    reads, decrypts and writes every export: a pending export is its request,
    and it takes them in turn. Nothing is left to do here but to say when no
    bot is running to take it.
    """
    if not matrix_client.is_enabled():
        return
    export = models.MatrixHistoryExport.objects.filter(uuid=export_uuid).first()
    if export is None:
        logger.error("MatrixHistoryExport %s not found", export_uuid)
        return
    if export.state == models.ExportStates.PENDING and not bot_state.is_bot_running(
        matrix_client.get_bot_user_id()
    ):
        logger.warning(
            "History export %s waits for the Matrix bot, which is not running",
            export_uuid,
        )


def export_file_name(room, kind, extension):
    return (
        f"matrix_{kind}_{room.uuid}_{timezone.now().strftime('%Y%m%d_%H%M%S')}"
        f".{extension}"
    )


def save_history_export(export, prepared_export):
    """Store the files the bot wrote for ``export`` (``bot_export.ExportFiles``):
    the messages as JSON, and the media, if any, as a zip archive, both
    encrypted under the export's own key, which the row keeps.

    Written only while the export is still this claim of it: one failed or
    taken over meanwhile, by another bot process, keeps that outcome.
    """
    room = export.room
    with transaction.atomic():
        current = bot_state.claimed_export(export).select_for_update().first()
        if current is None:
            return False
        if prepared_export.media is not None:
            current.media_file.save(
                export_file_name(room, "media", "zip"),
                File(prepared_export.media),
                save=False,
            )
        current.export_file.save(
            export_file_name(room, "export", "json"),
            File(prepared_export.messages),
            save=False,
        )
        current.data_key = base64.b64encode(prepared_export.data_key).decode()
        current.message_count = prepared_export.message_count
        current.media_count = prepared_export.media_count
        current.state = models.ExportStates.COMPLETED
        current.completed_at = timezone.now()
        current.error_message = ""
        current.save(
            update_fields=[
                "export_file",
                "media_file",
                "data_key",
                "message_count",
                "media_count",
                "state",
                "completed_at",
                "error_message",
            ]
        )
    logger.info(
        "Exported %d messages and %d media files from room %s",
        prepared_export.message_count,
        prepared_export.media_count,
        room.room_id,
    )
    return True


class HistoryNotExported(Exception):
    """A room being closed could not have its history exported first."""


def _export_before_closing(room):
    """Have the bot export ``room`` and wait for it; the export, or raise if it
    is not made.

    A room is archived only once its history is exported, so nothing is lost
    to a bot that is down or an export that failed: the room is left in error
    instead, and disabling it again exports it then. The export of this
    disable, asked for by an earlier attempt, is used again: waited for while
    pending or running, taken as it is once completed, so a room gets one export
    per disable however often it is retried. Only a failed one is asked again.
    """
    export = room.closing_export
    if export is None or export.state == models.ExportStates.FAILED:
        export, _ = bot_state.request_export(room, models.ExportTypes.ON_DELETION)
        # Only onto a room still being disabled: one retried meanwhile has left
        # this disable, and must not carry its export into the next.
        models.MatrixRoom.objects.filter(
            pk=room.pk, state=models.RoomStates.DISABLING
        ).update(closing_export=export, modified=timezone.now())
    if export.state == models.ExportStates.COMPLETED:
        return export
    if not matrix_client.is_enabled():
        # Without Matrix there is no history to read, now or later.
        return export
    if not bot_state.is_bot_running(matrix_client.get_bot_user_id()):
        raise HistoryNotExported(
            "The Matrix bot is not running, so the room's history was not "
            "exported and the room was not archived. Disable it again once the "
            "bot runs."
        )
    state = bot_state.wait_until_exported(export, EXPORT_WAIT_SECONDS)
    if state == models.ExportStates.COMPLETED:
        return export
    if state == models.ExportStates.FAILED:
        raise HistoryNotExported(
            f"Exporting the room's history failed ({export.error_message}), so "
            "the room was not archived. Disable it again to retry."
        )
    raise HistoryNotExported(
        "The Matrix bot did not export the room's history in time, so the room "
        "was not archived. Disable it again once the export has finished."
    )


def close_room_on_commit(room, reason="", export_history=None):
    """Start disabling an active room, and disable it -- kick its members,
    export its history, archive it -- once the transaction commits. False,
    and nothing done, while Matrix chat is disabled or the room is not
    active: one still being created is erred by create_room when its scope
    is gone, and one in error is left to the staff retry."""
    if not matrix_client.is_enabled():
        return False
    with transaction.atomic():
        room = models.MatrixRoom.objects.select_for_update().get(pk=room.pk)
        if room.state != models.RoomStates.ACTIVE:
            return False
        try:
            room.begin_disabling()
        except TransitionNotAllowed:
            return False
        room.save(update_fields=["state", "closing_export"])
        room_uuid = str(room.uuid)
        if export_history is None:
            transaction.on_commit(lambda: disable_room.delay(room_uuid, reason=reason))
        else:
            transaction.on_commit(
                lambda: disable_room.delay(
                    room_uuid, reason=reason, export_history=export_history
                )
            )
    return True


def close_rooms_of_ended_scopes():
    """Archive, their history exported, the active rooms of scopes that ended
    while Matrix chat could not close them -- disabled then, say -- or whose
    closing export failed, which leaves the room active. Until then their
    members keep them: a registered scope that has ended still names who
    took part (scopes.members), so no sync takes them out unexported.

    Also the active rooms of registered objects deleted while chat was off,
    which handlers.close_deleted_scope_room could not close then; an app
    that closes its own (``close_on_delete=False``) is left to it."""
    if not matrix_client.is_enabled():
        return 0
    closed = 0
    for content_type, ended_ids, reason in scopes.ended_scopes():
        rooms = models.MatrixRoom.objects.filter(
            content_type=content_type,
            object_id__in=ended_ids,
            state=models.RoomStates.ACTIVE,
        )
        for room in rooms:
            if close_room_on_commit(room, reason=reason, export_history=True):
                closed += 1
                logger.info(
                    "Closing room %s, whose scope ended while it was open",
                    room.room_id,
                )
    for model, spec in scopes.registrations():
        if not spec.close_on_delete:
            continue
        orphaned = models.MatrixRoom.objects.filter(
            content_type=ContentType.objects.get_for_model(model),
            state=models.RoomStates.ACTIVE,
        ).exclude(object_id__in=model._base_manager.values("pk"))
        for room in orphaned:
            if close_room_on_commit(
                room,
                reason=f"{model._meta.verbose_name} deletion",
                export_history=True if spec.export_on_close else None,
            ):
                closed += 1
                logger.info(
                    "Closing room %s, whose %s was deleted while it was open",
                    room.room_id,
                    model._meta.verbose_name,
                )
    return closed


def resync_scope_rooms_nightly():
    """Sync the active rooms of registered scopes other than projects: who
    belongs in them may have changed while Matrix chat was off, when
    ``resync_scope_rooms`` dispatches nothing. Project rooms are left out:
    they follow the project's roles as they always have."""
    if not matrix_client.is_enabled():
        return 0
    project_ct = ContentType.objects.get_for_model(Project)
    other_cts = [ct for ct in scopes.registered_content_types() if ct != project_ct]
    queued = 0
    for room_uuid in models.MatrixRoom.objects.filter(
        content_type__in=other_cts, state=models.RoomStates.ACTIVE
    ).values_list("uuid", flat=True):
        sync_room_members.delay(str(room_uuid))
        queued += 1
    return queued


@shared_task(name="waldur_mastermind.matrix_chat.disable_room")
def disable_room(room_uuid, delete_history=False, reason="", export_history=None):
    """Disable a Matrix room: kick members, export history, and archive.

    The history is exported when MATRIX_HISTORY_EXPORT_ENABLED says so, or
    always with ``export_history``: a scope whose record keeps its room's
    history, such as a step discussion, asks for it whatever the setting.
    Such a room is exported before anyone is removed, and one whose export
    is not made goes back to active with its members kept, for the nightly
    close_rooms_of_ended_scopes to try again, rather than into error with
    nobody left in it. Other rooms export after their members are removed,
    as they always have.
    """
    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.DISABLING:
        logger.warning("Room %s is not in DISABLING state, skipping", room_uuid)
        return

    export_first = export_history is True and not delete_history
    if export_history is None:
        export_history = MatrixSettings.load().history_export_enabled
    exported = False
    export = None
    if export_first:
        try:
            export = _export_before_closing(room)
        except Exception as e:
            _keep_open_unexported(room, e)
            return
        exported = True

    try:
        # 1. Notify room before kicking members. The reason is shown only when
        # set (e.g. project termination); manual disables stay unattributed.
        if matrix_client.is_enabled() and room.room_id:
            notice = (
                f"Chat room was deactivated due to {reason}"
                if reason
                else "Chat room was deactivated"
            )
            try:
                # Members must read it before they are removed below.
                post_as_bot(room, notice, wait=True)
            except Exception:
                logger.warning(
                    "Failed to send disable notification to room %s", room.room_id
                )

        # 2. Kick all joined/invited members
        if matrix_client.is_enabled() and room.room_id:
            for member in room.members.exclude(
                membership_state__in=[
                    models.MembershipStates.LEFT,
                    models.MembershipStates.BANNED,
                ]
            ):
                _kick_or_retry(member, "Chat room was deactivated")
            _end_room_call(room.room_id)

        # 3. Export history if enabled, unless the caller is discarding it
        # anyway or it was exported first
        if export_history and not delete_history and not exported:
            export = _export_before_closing(room)

        # 4. Optionally delete all history exports, files included
        if delete_history:
            room.exports.all().delete()

        # 5. Transition to archived. The disable's export is used up, and an
        # error left by an earlier attempt no longer holds. A retry may run a
        # second disable alongside this one, so both outcomes are written only
        # in the state they apply to: an archive from disabling, or from the
        # error a failed other attempt left, while the room still holds this
        # disable's export (a retry since has moved on to something else).
        archivable = Q(state=models.RoomStates.DISABLING)
        if export is not None:
            archivable |= Q(state=models.RoomStates.ERROR, closing_export=export)
        archived = models.MatrixRoom.objects.filter(archivable, pk=room.pk).update(
            state=models.RoomStates.ARCHIVED,
            closing_export=None,
            error_message="",
            modified=timezone.now(),
        )
        if archived:
            logger.info("Disabled and archived Matrix room %s", room.room_id)
        else:
            logger.info(
                "Room %s was no longer being disabled; left as it is",
                room.room_id,
            )

    except Exception as e:
        # A room another disable archived meanwhile stays archived.
        erred = models.MatrixRoom.objects.filter(
            pk=room.pk, state=models.RoomStates.DISABLING
        ).update(
            state=models.RoomStates.ERROR,
            error_message=str(e),
            modified=timezone.now(),
        )
        if erred:
            logger.exception("Failed to disable room %s", room.room_id)
        else:
            logger.warning(
                "A disable of room %s failed after the room left the disabling "
                "state; left as it is",
                room.room_id,
                exc_info=True,
            )


def _keep_open_unexported(room, error):
    """Put a room whose closing export was not made back to active, its
    members still in it: nobody was removed yet, and its scope's history
    is not lost to a room in error that no task closes again."""
    reopened = models.MatrixRoom.objects.filter(
        pk=room.pk, state=models.RoomStates.DISABLING
    ).update(
        state=models.RoomStates.ACTIVE,
        error_message=str(error),
        modified=timezone.now(),
    )
    if reopened:
        logger.warning(
            "Room %s was left active: its history was not exported before "
            "closing (%s). The nightly export closes it again.",
            room.room_id,
            error,
        )


@shared_task(name="waldur_mastermind.matrix_chat.periodic_history_export")
def periodic_history_export():
    """Periodically export history for all active rooms; and first, whatever
    the export setting, export and archive the rooms whose scope ended while
    Matrix chat could not close them (close_rooms_of_ended_scopes), and
    sync the members of the other registered scopes' rooms that stay open
    (resync_scope_rooms_nightly)."""
    close_rooms_of_ended_scopes()
    resync_scope_rooms_nightly()
    if not MatrixSettings.load().history_export_enabled:
        return
    # The export task does nothing without Matrix, so every row queued here
    # would stay pending.
    if not matrix_client.is_enabled():
        return

    rooms = models.MatrixRoom.objects.filter(state=models.RoomStates.ACTIVE)
    for room in rooms:
        # A room whose last daily export the bot has not made yet, because it
        # is down or busy, does not get another one queued behind it.
        export, created = bot_state.request_export(room, models.ExportTypes.PERIODIC)
        if not created:
            logger.info(
                "Room %s still has a periodic export waiting; none queued",
                room.room_id,
            )
            continue
        export_room_history.delay(str(export.uuid))
        logger.info("Queued periodic export for room %s", room.room_id)


@shared_task(name="waldur_mastermind.matrix_chat.cleanup_old_history_exports")
def cleanup_old_history_exports():
    """Delete history exports, files included, past the retention period.

    Exports are full copies of the history, made daily, and keep messages
    that were redacted in the room afterwards.
    """
    retention_days = MatrixSettings.load().history_export_retention_days
    if retention_days <= 0:
        return
    cutoff = timezone.now() - timedelta(days=retention_days)
    # An archived room gets one export on deletion and none after it, so each
    # room's newest completed export is kept: it may be the only copy left.
    newer_completed = models.MatrixHistoryExport.objects.filter(
        room=OuterRef("room"),
        state=models.ExportStates.COMPLETED,
        created__gt=OuterRef("created"),
    )
    # Unfinished exports go too: after a whole retention period their task is
    # no longer running, so none is left to save the row back.
    expired = (
        models.MatrixHistoryExport.objects.filter(created__lt=cutoff)
        .filter(~Q(state=models.ExportStates.COMPLETED) | Exists(newer_completed))
        # Every chunk runs this query again; the default ordering would sort
        # all of it each time.
        .order_by()
    )
    deleted = 0
    while pks := list(expired.values_list("pk", flat=True)[:EXPORT_CLEANUP_CHUNK_SIZE]):
        count, _ = models.MatrixHistoryExport.objects.filter(pk__in=pks).delete()
        deleted += count
    if deleted:
        logger.info(
            "Deleted %d Matrix history exports older than %d days",
            deleted,
            retention_days,
        )


@shared_task(name="waldur_mastermind.matrix_chat.send_room_notification")
def send_room_notification(room_uuid, body):
    """Send a notification message to a Matrix room as the bot."""
    if not matrix_client.is_enabled():
        return

    try:
        room = models.MatrixRoom.objects.get(uuid=room_uuid)
    except models.MatrixRoom.DoesNotExist:
        logger.error("MatrixRoom %s not found", room_uuid)
        return

    if room.state != models.RoomStates.ACTIVE:
        logger.warning("Room %s is not active, skipping notification", room.room_id)
        return

    try:
        post_as_bot(room, body)
        logger.info("Posted notification to room %s", room.room_id)
    except Exception:
        logger.exception("Failed to send notification to room %s", room.room_id)


def _get_project_for_room(room_id):
    """Look up the Project linked to a Matrix room by its room_id."""
    try:
        matrix_room = models.MatrixRoom.objects.get(
            room_id=room_id, state=models.RoomStates.ACTIVE
        )
    except models.MatrixRoom.DoesNotExist:
        return None
    return matrix_room.project


ORDER_STATE_LABELS = project_facts.ORDER_STATE_LABELS


def _cmd_help(room_id, sender, event_id):
    """Return help text listing available commands."""
    lines = []
    for command in commands.COMMANDS:
        usage = f"!{command.name} {command.hint}".strip()
        lines.append(f"- `{usage}` — {command.description}")
    return "**Available commands:**\n\n" + "\n".join(lines)


def _cmd_status(room_id, sender, event_id):
    """Surface project health: errored resources, pending approvals, in-flight ops."""
    project = _get_project_for_room(room_id)
    if not project:
        return "This room is not linked to a project."

    facts = project_facts.status(project)

    lines = []
    if facts.errored_total:
        shown = ", ".join(formatting.code_span(name) for name in facts.errored_names)
        if facts.errored_total > len(facts.errored_names):
            shown += f", +{facts.errored_total - len(facts.errored_names)} more"
        noun = "resource" if facts.errored_total == 1 else "resources"
        lines.append(f"- **{facts.errored_total} {noun} errored:** {shown}")
    if facts.pending_approval:
        noun = "order" if facts.pending_approval == 1 else "orders"
        lines.append(f"- **{facts.pending_approval} {noun}** pending approval")
    for label, count in facts.in_flight.items():
        if count:
            lines.append(f"- {count} {label}")

    if not lines:
        return f"**{formatting.escape_markdown(project.name)}** — status: all clear."
    return f"**{formatting.escape_markdown(project.name)}** — status:\n\n" + "\n".join(
        lines
    )


def _cmd_orders(room_id, sender, event_id):
    """Show last 5 orders for the linked project."""
    project = _get_project_for_room(room_id)
    if not project:
        return "This room is not linked to a project."

    orders = project_facts.recent_orders(project)
    if not orders:
        return f"**{formatting.escape_markdown(project.name)}**: no orders."

    lines = [
        f"**{formatting.escape_markdown(project.name)}** — last {len(orders)} orders:\n"
    ]
    for o in orders:
        state_label = project_facts.order_state_label(o)
        resource_name = o.resource.name if o.resource else "N/A"
        lines.append(
            f"- `{state_label}` · {o.type} · {formatting.code_span(resource_name)} · "
            f"{o.created.strftime('%Y-%m-%d')}"
        )
    return "\n".join(lines)


def _cmd_members(room_id, sender, event_id):
    """List room members with their roles."""
    try:
        matrix_room = models.MatrixRoom.objects.get(
            room_id=room_id, state=models.RoomStates.ACTIVE
        )
    except models.MatrixRoom.DoesNotExist:
        return "This room is not linked to a project."

    members = models.MatrixRoomMember.objects.filter(
        room=matrix_room, membership_state=models.MembershipStates.JOINED
    ).select_related("user")

    # The bot is always joined to an active room but isn't tracked as a
    # MatrixRoomMember (it has no Waldur User), so prepend it explicitly.
    lines = [f"- `{matrix_client.get_bot_user_id()}` — bot"]
    for m in members:
        role_label = "**admin**" if m.power_level >= 50 else "member"
        lines.append(f"- `{m.matrix_user_id}` — {role_label}")

    return f"**Room members ({len(lines)}):**\n\n" + "\n".join(lines)


COMMAND_HANDLERS = {
    "help": _cmd_help,
    "status": _cmd_status,
    "orders": _cmd_orders,
    "members": _cmd_members,
}


@dataclasses.dataclass(frozen=True)
class Command:
    """A ``!command`` as a member sent it.

    ``args`` is what follows the command's name. ``thread_root`` is the thread
    it was sent in and ``reply_to`` the event it replies to, if any: a reply
    to a command goes into the same thread.
    """

    name: str
    # Out of its repr: error reports show the repr of frame locals.
    args: str = dataclasses.field(default="", repr=False)
    thread_root: str = ""
    reply_to: str = ""


def parse_command(body, content=None, bot_user_id=None):
    """The command in a message's ``body``; ``content`` is the event's content,
    for the thread or reply it belongs to, and for a structured invocation
    (MSC4391), which wins over the text when it mentions ``bot_user_id``."""
    structured = commands.invocation_text(content, bot_user_id)
    text = (
        structured
        if structured is not None
        else matrix_client.strip_reply_fallback(body, content).strip()[1:]
    )
    parts = text.split(None, 1)
    name = parts[0].lower() if parts else ""
    args = parts[1].strip() if len(parts) > 1 else ""
    thread_root = reply_to = ""
    relates_to = content.get("m.relates_to") if isinstance(content, dict) else None
    if isinstance(relates_to, dict):
        if relates_to.get("rel_type") == "m.thread" and isinstance(
            relates_to.get("event_id"), str
        ):
            thread_root = relates_to["event_id"]
        in_reply_to = relates_to.get("m.in_reply_to")
        # In a thread, a client without threads sees a reply to the latest
        # message: that is no reply the member chose.
        if (
            isinstance(in_reply_to, dict)
            and isinstance(in_reply_to.get("event_id"), str)
            and not (thread_root and relates_to.get("is_falling_back"))
        ):
            reply_to = in_reply_to["event_id"]
    return Command(name, args, thread_root, reply_to)


def _command_reply(room_id, sender, event_id, command):
    handler = COMMAND_HANDLERS.get(command)
    if handler is None:
        return (
            f"**Unknown command:** {formatting.code_span('!' + command)}\n\n"
            + _cmd_help(room_id, sender, event_id)
        )
    try:
        return handler(room_id, sender, event_id)
    except Exception:
        logger.exception("Error handling command !%s in room %s", command, room_id)
        return (
            f"**Error** processing command {formatting.code_span('!' + command)}. "
            "Please try again later."
        )


def answer_command(room_id, sender, event_id, body, content=None):
    """Answer a ``!command`` the bot read in a room, through the outbox.

    Commands return project data, so only a sender with a role on the room's
    project gets an answer; anyone else is told they have no access. A
    command sent in a thread is answered in that thread.
    """
    if not matrix_client.is_enabled():
        return
    room = models.MatrixRoom.objects.filter(
        room_id=room_id, state=models.RoomStates.ACTIVE
    ).first()
    if room is None:
        return
    if not bot_state.claim_reply(room, event_id):
        return
    command = parse_command(body, content, matrix_client.get_bot_user_id())
    if command.name == "ticket":
        # Sending or cancelling a draft; the bot makes drafts itself.
        reply = tickets.answer(room, sender, event_id, command)
        if reply is None:
            return
    elif reason := commands.room_reason(room) or commands.member_reason(
        commands.sender_user(sender), room
    ):
        reply = reason
    else:
        reply = _command_reply(room_id, sender, event_id, command.name)
    bot_state.enqueue(room, reply, reply_to=event_id, thread_root=command.thread_root)


@shared_task(name="waldur_mastermind.matrix_chat.cleanup_expired_ticket_drafts")
def cleanup_expired_ticket_drafts():
    """Close support ticket drafts nobody sent or cancelled in time."""
    return {"status": "success", "closed_count": tickets.cleanup_expired()}


# Retention for the idempotency-key table. Old transactions never need to be
# replayed (the homeserver retries via the same txn_id, which we've already
# acked), so 30 days is conservative breathing room for debugging.
APPSERVICE_TRANSACTION_RETENTION_DAYS = 30


@shared_task(name="waldur_mastermind.matrix_chat.cleanup_old_outbox_messages")
def cleanup_old_outbox_messages():
    """Prune sent and failed outbox messages older than the retention window."""
    cutoff = timezone.now() - timedelta(days=OUTBOX_RETENTION_DAYS)
    deleted, _ = models.MatrixOutboxMessage.objects.filter(
        state__in=[models.OutboxStates.SENT, models.OutboxStates.FAILED],
        modified__lt=cutoff,
    ).delete()
    return {"status": "success", "deleted_count": deleted}


@shared_task(name="waldur_mastermind.matrix_chat.cleanup_old_appservice_transactions")
def cleanup_old_appservice_transactions():
    """Prune MatrixAppserviceTransaction rows older than the retention window."""
    cutoff = timezone.now() - timedelta(days=APPSERVICE_TRANSACTION_RETENTION_DAYS)
    old = models.MatrixAppserviceTransaction.objects.filter(processed_at__lt=cutoff)
    count = old.count()
    if count == 0:
        return {"status": "success", "deleted_count": 0}
    old.delete()
    logger.info("Pruned %d MatrixAppserviceTransaction rows", count)
    return {"status": "success", "deleted_count": count}


# A background task: a run still polling a slow homeserver when the next beat
# fires keeps that one from starting.
@shared_task(
    name="waldur_mastermind.matrix_chat.send_chat_mail",
    base=core_tasks.BackgroundTask,
)
def send_chat_mail():
    """Mail the members whose chat asks are due one digest each."""
    try:
        return {"status": "success", "sent_count": chat_mail.run()}
    except SoftTimeLimitExceeded as e:
        # Not raised on: Celery would hand the traceback to Sentry, and its
        # frames hold notification rows. The next beat picks up the rest.
        logger.warning("Chat mail run stopped early: %s", type(e).__name__)
        return {"status": "stopped"}


@shared_task(name="waldur_mastermind.matrix_chat.push_ask", bind=True, max_retries=1)
def push_ask(self, room_pk, event_id, sender, target_user_pk, kind, origin_ts_ms):
    """Push a held chat ask to the target's browsers if it is still unread.

    Never pushed without the homeserver confirming that: an unreadable recheck
    is tried once more, then the ask is left to the chat mail.
    """
    outcome = os_push.push_ask(
        room_pk, event_id, sender, target_user_pk, kind, origin_ts_ms
    )
    if outcome != os_push.Outcome.UNCONFIRMED:
        return outcome
    # Checked here rather than left to retry(), which would fail the task.
    if self.request.retries < self.max_retries:
        raise self.retry(countdown=os_push.HOLD_SECONDS)
    logger.info("Dropped the push of chat ask %s: its read state is unknown", event_id)
    return outcome


@shared_task(name="waldur_mastermind.matrix_chat.push_added")
def push_added(user_pk):
    """Push the chats a project role added the user to, held for a moment so
    that roles granted together give one push."""
    return os_push.push_added(user_pk)


@shared_task(name="waldur_mastermind.matrix_chat.cleanup_old_chat_asks")
def cleanup_old_chat_asks():
    """Delete chat asks past their retention, mailed or not, and drop new-chat
    marks as old; a paused member's items wait for the pause to end."""
    if not matrix_client.is_enabled():
        return {"status": "skipped", "deleted_count": 0, "cleared_count": 0}
    return {
        "status": "success",
        "deleted_count": asks.cleanup(),
        "cleared_count": chat_mail.cleanup_new_chats(),
    }


def reprovision_rooms():
    """Reset every active room and provisioned profile so the homeserver rebuilds them.

    Shared by the admin endpoint and the reprovision_matrix_rooms command rather
    than written twice: the ordering here is easy to get subtly wrong. Rows are
    locked before the state check so a concurrent disable or retry cannot race
    the write-back, and creation is queued on commit so a worker cannot pick up
    a room whose reset has not landed yet.

    Returns (rooms_reprovisioned, users_reset).
    """
    room_count = 0
    with transaction.atomic():
        locked_rooms = list(
            models.MatrixRoom.objects.select_for_update().filter(
                state=models.RoomStates.ACTIVE
            )
        )
        for room in locked_rooms:
            try:
                room.begin_reprovisioning()
            except TransitionNotAllowed:
                continue
            room.room_id = None
            room.room_alias = ""
            room.save(
                update_fields=[
                    "state",
                    "error_message",
                    "closing_export",
                    "room_id",
                    "room_alias",
                ]
            )
            room_uuid = str(room.uuid)
            transaction.on_commit(lambda uuid=room_uuid: create_room.delay(uuid))
            room_count += 1

        user_count = models.MatrixUserProfile.objects.filter(provisioned=True).update(
            provisioned=False,
            provisioned_at=None,
        )

    return room_count, user_count
