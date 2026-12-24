"""
Integration tests for the Matrix chat module.

These tests hit a real Tuwunel homeserver with NO mocking of matrix_client: the
one at MATRIX_TEST_HOMESERVER_URL, by default docker/matrix-dev/'s at
localhost:6167.

All tests are skipped unless the run selects them with -m matrix_integration, as
the "Run Matrix integration tests" CI job does.

To run:
    (cd docker/matrix-dev && docker compose up -d tuwunel)
    MATRIX_TEST_REGISTER_APPSERVICE=1 \
    DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings_local \
      uv run pytest --no-migrations -m matrix_integration \
      src/waldur_mastermind/matrix_chat/tests/test_integration.py

MATRIX_TEST_REGISTER_APPSERVICE registers the appservice with the tokens below,
which a new homeserver needs once. It replaces a registration the homeserver
already has, so register a dev stack that uses the same homeserver again after.
"""

import asyncio
import logging
import os
import time
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import (
    appservice_registration,
    bot,
    bot_state,
    matrix_client,
    models,
    tasks,
)
from waldur_mastermind.matrix_chat.crypto import store as crypto_store
from waldur_mastermind.matrix_chat.tests.test_crypto_store import (
    nio_models_unqualified,
)

logger = logging.getLogger(__name__)

# Module-level marker — applied to every test in this file. The marker is
# auto-skipped unless the run explicitly opts in with `-m matrix_integration`
# (see matrix_chat/tests/conftest.py). This replaces an earlier
# @skipUnless(HOMESERVER_AVAILABLE) pattern that probed the homeserver via
# httpx at import time. CI runners that drop (rather than refuse) packets to
# the unbound port wedge the import indefinitely, hanging the whole test
# shard. Marker-based skipping avoids any network I/O during collection.
pytestmark = pytest.mark.matrix_integration

HOMESERVER_URL = os.environ.get("MATRIX_TEST_HOMESERVER_URL", "http://localhost:6167")
AS_TOKEN = "dev-as-token-0000000000000000"
HS_TOKEN = "dev-hs-token-0000000000000000"
REGISTRATION_SECRET = "devregistrationsecret"

# How long the bot gets to start, sync and post. Below CONFIG_CHECK_SECONDS, when
# it would notice that the settings name another bot than the one it runs as.
BOT_TIMEOUT_SECONDS = 25

# ---------------------------------------------------------------------------
# Shared config — mirrors docker/matrix-dev/tuwunel.toml
# ---------------------------------------------------------------------------

MATRIX_CONFIG = dict(
    MATRIX_ENABLED=True,
    MATRIX_HOMESERVER_URL=HOMESERVER_URL,
    MATRIX_HOMESERVER_DOMAIN="localhost",
    MATRIX_APPSERVICE_AS_TOKEN=AS_TOKEN,
    MATRIX_APPSERVICE_HS_TOKEN=HS_TOKEN,
    MATRIX_APPSERVICE_SENDER_LOCALPART="waldur-bot",
    MATRIX_EXTERNAL_LOGIN_METHOD="none",
    MATRIX_USER_REGISTRATION_SECRET=REGISTRATION_SECRET,
    MATRIX_USER_ID_FORMAT="username",
    MATRIX_HISTORY_EXPORT_ENABLED=False,
    MATRIX_EXPORT_MEDIA=False,
)


def setUpModule():
    if not os.environ.get("MATRIX_TEST_REGISTER_APPSERVICE"):
        return
    appservice_registration.register_appservice_on_homeserver(
        homeserver_url=HOMESERVER_URL,
        homeserver_domain="localhost",
        registration=appservice_registration.build_registration(
            # No API listens for the tests; the homeserver's events go nowhere.
            url="http://localhost:1",
            as_token=AS_TOKEN,
            hs_token=HS_TOKEN,
            sender_localpart="waldur-bot",
            homeserver_domain="localhost",
        ),
        registration_token=REGISTRATION_SECRET,
        bootstrap_password="matrix-integration-tests",
    )


# Track whether the bot has been registered (idempotent, but save HTTP calls)
_bot_registered = False


def _ensure_bot():
    global _bot_registered
    if not _bot_registered:
        matrix_client.ensure_bot_user_exists()
        _bot_registered = True


def _unique_name(prefix="inttest"):
    """Return a unique name suitable for Matrix aliases and usernames."""
    return f"{prefix}_{uuid4().hex[:12]}"


def _make_room_for_project(project, room_id="", state=models.RoomStates.CREATING):
    """Create a MatrixRoom DB record linked to a project."""
    ct = ContentType.objects.get_for_model(project)
    return models.MatrixRoom.objects.create(
        room_id=room_id or f"placeholder:{uuid4().hex[:8]}",
        room_name=f"Project: {project.name}",
        content_type=ct,
        object_id=project.id,
        created_by=None,
        state=state,
    )


# ===========================================================================
# Test classes
# ===========================================================================


@override_config(**MATRIX_CONFIG)
class MatrixClientBotTest(TestCase):
    """Test bot user registration against the real homeserver."""

    def test_ensure_bot_user_exists(self):
        """Bot registration should succeed (or be idempotent if already exists)."""
        result = matrix_client.ensure_bot_user_exists()
        # First call returns the registration response dict, subsequent calls return None
        self.assertTrue(result is None or isinstance(result, dict))

    def test_ensure_bot_user_exists_idempotent(self):
        """Calling ensure_bot_user_exists twice should not raise."""
        matrix_client.ensure_bot_user_exists()
        result = matrix_client.ensure_bot_user_exists()
        self.assertIsNone(result)  # M_USER_IN_USE → returns None


@override_config(**MATRIX_CONFIG)
class MatrixClientRoomLifecycleTest(TestCase):
    """Test room creation against the real homeserver."""

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def test_create_room(self):
        name = _unique_name("room")
        room_id, alias_was_set = matrix_client.create_room(name)
        self.assertTrue(room_id.startswith("!"))
        self.assertFalse(alias_was_set)  # no alias_localpart provided

    def test_create_room_with_alias(self):
        alias = f"waldur-{_unique_name('alias')}"
        room_id, alias_was_set = matrix_client.create_room(
            f"Room {alias}", alias_localpart=alias
        )
        self.assertTrue(room_id.startswith("!"))
        self.assertTrue(alias_was_set)

    def test_create_room_duplicate_alias_falls_back(self):
        alias = f"waldur-{_unique_name('dupalias')}"
        matrix_client.create_room("First", alias_localpart=alias)
        # Second room with same alias should fall back to no-alias
        room_id, alias_was_set = matrix_client.create_room(
            "Second", alias_localpart=alias
        )
        self.assertTrue(room_id.startswith("!"))
        self.assertFalse(alias_was_set)

    def test_create_room_takes_over_an_alias_left_behind(self):
        alias = f"waldur-{_unique_name('takeover')}"
        first, _ = matrix_client.create_room("First", alias_localpart=alias)

        second, alias_was_set = matrix_client.create_room(
            "Second", alias_localpart=alias, can_take_alias=lambda room: True
        )

        self.assertTrue(alias_was_set)
        self.assertNotEqual(first, second)
        response = matrix_client._homeserver_call(
            "GET", matrix_client._alias_path(alias), AS_TOKEN
        )
        self.assertEqual(response.json()["room_id"], second)


@override_config(**MATRIX_CONFIG)
class MatrixBotPostingIntegrationTest(TestCase):
    """What Waldur posts goes out through the bot process, encrypted."""

    def setUp(self):
        super().setUp()
        _ensure_bot()
        # The bot's crypto store has a database connection of its own, so the
        # test's transaction does not undo what it writes.
        self.enterContext(nio_models_unqualified())
        self.addCleanup(self._drop_crypto_store)
        room_id, _ = matrix_client.create_room(_unique_name("botroom"))
        self.room = _make_room_for_project(
            structure_factories.ProjectFactory(),
            room_id=room_id,
            state=models.RoomStates.ACTIVE,
        )
        # A bot of the test's own. The homeserver keeps a bot's cross-signing
        # keys, and a bot refuses to start without the seeds they came from,
        # which go away with the test: waldur-bot could run once only, and a
        # dev stack on the same homeserver could not run it any more.
        with override_config(
            MATRIX_APPSERVICE_SENDER_LOCALPART=_unique_name("testbot")
        ):
            matrix_client.ensure_bot_user_exists()
            self.bot_settings = bot.BotSettings.from_config()
        self.bot_user_id = self.bot_settings.user_id
        matrix_client.invite_user(room_id, self.bot_user_id)
        matrix_client.join_room_as_user(room_id, self.bot_user_id)

    def _drop_crypto_store(self):
        with connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{crypto_store.SCHEMA}" CASCADE')

    def _run_bot_until_sent(self, *messages):
        """Run the bot as the matrix_bot command does, until it has posted
        ``messages``."""
        holder = uuid4().hex
        bot_state.acquire_lease(self.bot_user_id, holder)
        pending = models.MatrixOutboxMessage.objects.filter(
            pk__in=[message.pk for message in messages]
        ).exclude(state=models.OutboxStates.SENT)

        async def run():
            stop = asyncio.Event()
            running = asyncio.create_task(
                bot.MatrixBot(holder, self.bot_settings).run(stop)
            )
            try:
                async with asyncio.timeout(BOT_TIMEOUT_SECONDS):
                    while not running.done() and await pending.aexists():
                        await asyncio.sleep(0.2)
            finally:
                stop.set()
                await running

        try:
            async_to_sync(run)()
        finally:
            bot_state.release_lease(self.bot_user_id, holder)
        for message in messages:
            message.refresh_from_db()

    def _event(self, event_id):
        response = matrix_client._homeserver_call(
            "GET",
            f"/_matrix/client/v3/rooms/{self.room.room_id}/event/{event_id}",
            AS_TOKEN,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_message_and_reply_reach_the_room_encrypted(self):
        tasks.post_as_bot(self.room, "Hello from integration test")
        message = self.room.outbox_messages.get()
        self._run_bot_until_sent(message)

        tasks.post_as_bot(self.room, "reply text", reply_to=message.event_id)
        reply = self.room.outbox_messages.exclude(pk=message.pk).get()
        self._run_bot_until_sent(reply)

        for sent in (message, reply):
            event = self._event(sent.event_id)
            self.assertEqual(event["type"], "m.room.encrypted")
            self.assertEqual(event["sender"], self.bot_user_id)
            self.assertNotIn(sent.body, str(event))
        self.assertEqual(
            self._event(reply.event_id)["content"]["m.relates_to"],
            {"m.in_reply_to": {"event_id": message.event_id}},
        )


@override_config(**MATRIX_CONFIG)
class MatrixClientUserProvisioningTest(TestCase):
    """Test user provisioning, invite, join, kick, power levels."""

    def setUp(self):
        super().setUp()
        _ensure_bot()
        # Create a shared room for tests that need one
        self._room_id, _ = matrix_client.create_room(_unique_name("userprov"))

    def _make_waldur_user(self):
        return structure_factories.UserFactory(
            username=_unique_name("user"),
            email=f"{_unique_name('mail')}@test.local",
        )

    def test_ensure_user_exists(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        self.assertTrue(matrix_user_id.startswith("@"))
        self.assertIn(":localhost", matrix_user_id)

        # Profile should be created and marked provisioned
        profile = models.MatrixUserProfile.objects.get(user=user)
        self.assertTrue(profile.provisioned)

    def test_ensure_user_exists_idempotent(self):
        user = self._make_waldur_user()
        mid1 = matrix_client.ensure_user_exists(user)
        mid2 = matrix_client.ensure_user_exists(user)
        self.assertEqual(mid1, mid2)

    def test_set_display_name(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        # Should not raise
        matrix_client.set_display_name(matrix_user_id, "Integration Tester")

    def test_invite_user(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        result = matrix_client.invite_user(self._room_id, matrix_user_id)
        self.assertTrue(result)

    def test_join_room_as_user(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        matrix_client.invite_user(self._room_id, matrix_user_id)
        result = matrix_client.join_room_as_user(self._room_id, matrix_user_id)
        self.assertTrue(result)

    def test_kick_user(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        matrix_client.invite_user(self._room_id, matrix_user_id)
        matrix_client.join_room_as_user(self._room_id, matrix_user_id)
        result = matrix_client.kick_user(
            self._room_id, matrix_user_id, reason="test kick"
        )
        self.assertTrue(result)

    def test_set_power_level(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        matrix_client.invite_user(self._room_id, matrix_user_id)
        matrix_client.join_room_as_user(self._room_id, matrix_user_id)
        result = matrix_client.set_power_level(self._room_id, matrix_user_id, 50)
        self.assertTrue(result)

    def _device_ids(self, matrix_user_id):
        response = httpx.get(
            f"{HOMESERVER_URL}/_matrix/client/v3/devices",
            params={"user_id": matrix_user_id},
            headers={"Authorization": f"Bearer {AS_TOKEN}"},
            timeout=5,
        )
        return {d["device_id"] for d in response.json()["devices"]}

    def test_join_and_leave_create_no_device(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        before = self._device_ids(matrix_user_id)

        matrix_client.invite_user(self._room_id, matrix_user_id)
        matrix_client.join_room_as_user(self._room_id, matrix_user_id)
        matrix_client.leave_room_as_user(self._room_id, matrix_user_id)

        self.assertEqual(self._device_ids(matrix_user_id), before)

    def test_leave_is_idempotent_and_rejoining_needs_an_invite(self):
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        matrix_client.invite_user(self._room_id, matrix_user_id)
        matrix_client.join_room_as_user(self._room_id, matrix_user_id)

        self.assertTrue(matrix_client.leave_room_as_user(self._room_id, matrix_user_id))
        self.assertTrue(matrix_client.leave_room_as_user(self._room_id, matrix_user_id))
        with self.assertRaises(matrix_client.MatrixClientError):
            matrix_client.join_room_as_user(self._room_id, matrix_user_id)

    def test_join_without_invite_raises(self):
        """Joining a room without an invite should fail (room is invite-only)."""
        user = self._make_waldur_user()
        matrix_user_id = matrix_client.ensure_user_exists(user)
        # Create a fresh room to ensure user was never invited
        fresh_room_id, _ = matrix_client.create_room(_unique_name("noinvite"))
        with self.assertRaises(matrix_client.MatrixClientError):
            matrix_client.join_room_as_user(fresh_room_id, matrix_user_id)


@override_config(**MATRIX_CONFIG)
class MatrixRoomOpenIntegrationTest(test.APITestCase):
    """A member who opens a room can act in it with a web session token."""

    def setUp(self):
        super().setUp()
        _ensure_bot()
        self.project = structure_factories.ProjectFactory()
        self.user = structure_factories.UserFactory(username=_unique_name("openuser"))
        from waldur_core.permissions.fixtures import ProjectRole

        self.project.add_user(self.user, ProjectRole.ADMIN)
        room_id, _ = matrix_client.create_room(_unique_name("openroom"))
        ct = ContentType.objects.get_for_model(self.project)
        self.room = models.MatrixRoom.objects.create(
            room_id=room_id,
            room_name="open room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=self.project.id,
        )
        self.matrix_user_id = matrix_client.ensure_user_exists(self.user)
        matrix_client.invite_user(room_id, self.matrix_user_id)
        self.member = models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=self.matrix_user_id,
            membership_state=models.MembershipStates.INVITED,
        )
        self.client.force_authenticate(self.user)

    def test_open_accepts_invite_and_session_token_can_type(self):
        opened = self.client.post(f"/api/matrix/rooms/{self.room.uuid.hex}/open/")
        session = self.client.post("/api/matrix/session/")

        self.assertEqual(opened.status_code, status.HTTP_200_OK)
        self.assertEqual(opened.data["room_id"], self.room.room_id)
        self.member.refresh_from_db()
        self.assertEqual(self.member.membership_state, models.MembershipStates.JOINED)
        typing_resp = httpx.put(
            f"{HOMESERVER_URL}/_matrix/client/v3/rooms/{self.room.room_id}"
            f"/typing/{self.matrix_user_id}",
            json={"typing": True, "timeout": 5000},
            headers={"Authorization": f"Bearer {session.data['access_token']}"},
            timeout=5,
        )
        self.assertEqual(typing_resp.status_code, 200, typing_resp.text)

    def test_credentials_hand_out_no_token(self):
        response = self.client.get(
            "/api/matrix/credentials/", {"room_uuid": self.room.uuid.hex}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("access_token", response.data)
        self.assertNotIn("room_id", response.data)


@override_config(**MATRIX_CONFIG)
class MatrixCreateRoomTaskIntegrationTest(TestCase):
    """Test the create_room Celery task against the real homeserver."""

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def test_create_room_task_provisions_real_room(self):
        """tasks.create_room() should create a real Matrix room and transition CREATING→ACTIVE."""
        project = structure_factories.ProjectFactory(name=_unique_name("taskproj"))
        room = _make_room_for_project(project)
        self.assertEqual(room.state, models.RoomStates.CREATING)

        # Call the task synchronously
        tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ACTIVE)
        self.assertTrue(room.room_id.startswith("!"))


@override_config(**MATRIX_CONFIG)
class MatrixSyncMembersTaskIntegrationTest(test.APITestCase):
    """Test sync_project_members_to_room task against the real homeserver."""

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def test_sync_provisions_users_and_creates_members(self):
        project = structure_factories.ProjectFactory(name=_unique_name("syncproj"))
        user = structure_factories.UserFactory(username=_unique_name("syncuser"))
        from waldur_core.permissions.fixtures import ProjectRole

        project.add_user(user, ProjectRole.ADMIN)

        # Create a real room
        room_id, _ = matrix_client.create_room(_unique_name("syncroom"))
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id=room_id,
            room_name=f"Project: {project.name}",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        tasks.sync_project_members_to_room(str(room.uuid))

        # User should now have a MatrixUserProfile
        self.assertTrue(
            models.MatrixUserProfile.objects.filter(
                user=user, provisioned=True
            ).exists()
        )
        # Member record should exist, joined through the appservice
        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)
        self.assertGreater(member.power_level, 0)  # Admin gets power level 50


@override_config(**MATRIX_CONFIG)
class MatrixDisableRoomIntegrationTest(test.APITestCase):
    """
    Integration test for the DISABLING state flow.

    Tests the full disable lifecycle:
    POST .../disable/ → DISABLING → tasks.disable_room() → ARCHIVED
    Also verifies that disable_room() skips rooms not in DISABLING state.
    """

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def _create_active_room_with_member(self):
        """Create a real active room with one member."""
        project = structure_factories.ProjectFactory(name=_unique_name("disproj"))
        user = structure_factories.UserFactory(username=_unique_name("disuser"))
        project.customer.add_user(user, CustomerRole.OWNER)

        room_id, _ = matrix_client.create_room(_unique_name("disroom"))
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id=room_id,
            room_name=f"Project: {project.name}",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
            created_by=user,
        )

        # Provision and invite member
        matrix_user_id = matrix_client.ensure_user_exists(user)
        matrix_client.invite_user(room_id, matrix_user_id)
        matrix_client.join_room_as_user(room_id, matrix_user_id)
        models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id=matrix_user_id,
            power_level=50,
            membership_state=models.MembershipStates.JOINED,
        )
        return room, user, project

    def test_disable_room_full_lifecycle(self):
        """POST disable → DISABLING, then task → ARCHIVED."""
        room, owner, project = self._create_active_room_with_member()

        # Transition to DISABLING via FSM
        room.begin_disabling()
        room.save(update_fields=["state"])

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.DISABLING)

        # Run the disable task synchronously
        tasks.disable_room(str(room.uuid), delete_history=False, reason="test")

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ARCHIVED)

        # All members should be LEFT
        for member in room.members.all():
            self.assertEqual(member.membership_state, models.MembershipStates.LEFT)

    def test_disable_room_skips_non_disabling_state(self):
        """disable_room() should skip if room is not in DISABLING state."""
        room, _, _ = self._create_active_room_with_member()
        self.assertEqual(room.state, models.RoomStates.ACTIVE)

        # Call disable_room without transitioning to DISABLING first
        tasks.disable_room(str(room.uuid))

        room.refresh_from_db()
        # Should still be ACTIVE — task should have skipped
        self.assertEqual(room.state, models.RoomStates.ACTIVE)

    def test_disable_via_api_endpoint(self):
        """POST /api/matrix/rooms/<uuid>/disable/ should trigger the full flow."""
        room, _, _ = self._create_active_room_with_member()

        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        url = f"/api/matrix/rooms/{room.uuid.hex}/disable/"
        response = self.client.post(url, {"delete_history": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.DISABLING)

        # Now run the task synchronously (normally dispatched by Celery)
        tasks.disable_room(str(room.uuid), delete_history=False, reason="test")

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ARCHIVED)


@override_config(**MATRIX_CONFIG)
class MatrixRoomAPIIntegrationTest(test.APITestCase):
    """Test the room API flow: create via POST → task → retrieve."""

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def test_full_api_room_create_flow(self):
        """POST /api/matrix/rooms/ → create_room task → room becomes ACTIVE."""
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(
            customer=customer, name=_unique_name("apiproj")
        )
        owner = structure_factories.UserFactory(username=_unique_name("apiowner"))
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_MATRIX_ROOM)
        customer.add_user(owner, CustomerRole.OWNER)

        self.client.force_authenticate(owner)

        # Create room via API
        response = self.client.post(
            "/api/matrix/rooms/",
            {"project": project.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        room_uuid = response.data["uuid"]

        # Run the task synchronously (normally dispatched by Celery)
        tasks.create_room(room_uuid)

        room = models.MatrixRoom.objects.get(uuid=room_uuid)
        self.assertEqual(room.state, models.RoomStates.ACTIVE)
        self.assertTrue(present(room.room_id).startswith("!"))

    def test_room_visibility_staff_vs_unrelated_user(self):
        """Staff can see all rooms; unrelated users see none."""
        project = structure_factories.ProjectFactory(name=_unique_name("visproj"))
        room_id, _ = matrix_client.create_room(_unique_name("visroom"))
        ct = ContentType.objects.get_for_model(project)
        models.MatrixRoom.objects.create(
            room_id=room_id,
            room_name="Visibility Test",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        # Staff can see it
        staff_user = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(staff_user)
        resp = self.client.get("/api/matrix/rooms/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        room_ids = [r["room_id"] for r in resp.data]
        self.assertIn(room_id, room_ids)

        # Unrelated user cannot
        stranger = structure_factories.UserFactory(username=_unique_name("stranger"))
        self.client.force_authenticate(stranger)
        resp = self.client.get("/api/matrix/rooms/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        room_ids = [r["room_id"] for r in resp.data]
        self.assertNotIn(room_id, room_ids)


@override_config(**MATRIX_CONFIG)
class MatrixMembershipFlowIntegrationTest(TestCase):
    """
    Complete membership lifecycle: create room → provision user → invite →
    join → set power level → kick.
    """

    def setUp(self):
        super().setUp()
        _ensure_bot()

    def test_complete_membership_lifecycle(self):
        # 1. Create room
        room_id, _ = matrix_client.create_room(_unique_name("lifecycle"))

        # 2. Provision user
        user = structure_factories.UserFactory(username=_unique_name("lcuser"))
        matrix_user_id = matrix_client.ensure_user_exists(user)

        # 3. Invite
        matrix_client.invite_user(room_id, matrix_user_id)

        # 4. Join
        matrix_client.join_room_as_user(room_id, matrix_user_id)

        # 5. Set power level
        matrix_client.set_power_level(room_id, matrix_user_id, 50)

        # 6. Kick user
        result = matrix_client.kick_user(room_id, matrix_user_id, reason="test done")
        self.assertTrue(result)

    def test_user_can_send_typing_after_join(self):
        """After invite+join, user's own token can send typing indicators."""
        room_id, _ = matrix_client.create_room(_unique_name("typingflow"))
        user = structure_factories.UserFactory(username=_unique_name("typuser"))
        matrix_user_id = matrix_client.ensure_user_exists(user)

        matrix_client.invite_user(room_id, matrix_user_id)
        matrix_client.join_room_as_user(room_id, matrix_user_id)
        token = matrix_client.create_web_session(matrix_user_id)["access_token"]

        typing_resp = httpx.put(
            f"{HOMESERVER_URL}/_matrix/client/v3/rooms/{room_id}/typing/{matrix_user_id}",
            json={"typing": True, "timeout": 5000},
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
        self.assertEqual(
            typing_resp.status_code,
            200,
            f"Typing indicator failed: {typing_resp.text}",
        )


@override_config(**MATRIX_CONFIG)
class MatrixWebSessionIntegrationTest(TestCase):
    """Web chat sessions and their devices against the real homeserver."""

    def setUp(self):
        super().setUp()
        _ensure_bot()
        self.user = structure_factories.UserFactory(username=_unique_name("webuser"))
        self.matrix_user_id = matrix_client.ensure_user_exists(self.user)

    def _device_ids(self):
        return {d["device_id"] for d in matrix_client.list_devices(self.matrix_user_id)}

    def test_registration_creates_no_device(self):
        self.assertEqual(matrix_client.list_devices(self.matrix_user_id), [])

    def test_each_session_has_its_own_refreshable_device(self):
        first = matrix_client.create_web_session(self.matrix_user_id)
        second = matrix_client.create_web_session(self.matrix_user_id)

        self.assertNotEqual(first["device_id"], second["device_id"])
        self.assertTrue(first["refresh_token"])
        self.assertTrue(first["expires_in_ms"])
        self.assertLessEqual(
            {first["device_id"], second["device_id"]}, self._device_ids()
        )

    def test_logout_device_removes_it_and_its_tokens(self):
        session = matrix_client.create_web_session(self.matrix_user_id)

        matrix_client.logout_device(self.matrix_user_id, session["device_id"])

        self.assertNotIn(session["device_id"], self._device_ids())
        whoami = httpx.get(
            f"{HOMESERVER_URL}/_matrix/client/v3/account/whoami",
            headers={"Authorization": f"Bearer {session['access_token']}"},
            timeout=5,
        )
        self.assertEqual(whoami.status_code, 401)

    def test_using_a_session_marks_its_device_seen(self):
        # The prune rules rely on last_seen_ts moving with use.
        session = matrix_client.create_web_session(self.matrix_user_id)

        def last_seen():
            devices = matrix_client.list_devices(self.matrix_user_id)
            return next(
                d["last_seen_ts"]
                for d in devices
                if d["device_id"] == session["device_id"]
            )

        before = last_seen()
        time.sleep(1.1)
        httpx.get(
            f"{HOMESERVER_URL}/_matrix/client/v3/sync",
            params={"timeout": 0},
            headers={"Authorization": f"Bearer {session['access_token']}"},
            timeout=5,
        )

        self.assertGreater(last_seen(), before)

    def test_prune_spares_devices_in_use(self):
        # Every device here was seen seconds ago, so even above the cap none
        # is signed out: live tabs must not evict each other.
        sessions = [
            matrix_client.create_web_session(self.matrix_user_id)
            for _ in range(matrix_client.MAX_WEB_DEVICES + 1)
        ]

        tasks.prune_web_devices(self.matrix_user_id, sessions[-1]["device_id"])

        web = {
            d
            for d in self._device_ids()
            if d.startswith(matrix_client.WEB_DEVICE_PREFIX)
        }
        self.assertEqual(web, {s["device_id"] for s in sessions})

    def test_deactivation_ends_every_session(self):
        # Deactivation dispatches this task; it is called directly here because
        # on_commit callbacks never run inside a TestCase.
        sessions = [
            matrix_client.create_web_session(self.matrix_user_id) for _ in range(2)
        ]
        external = httpx.post(
            f"{HOMESERVER_URL}/_matrix/client/v3/login",
            json={
                "type": "m.login.application_service",
                "identifier": {"type": "m.id.user", "user": self.matrix_user_id},
                "device_id": "EXTERNAL_CLIENT",
            },
            headers={"Authorization": f"Bearer {AS_TOKEN}"},
            timeout=5,
        )
        self.assertEqual(external.status_code, 200, external.text)
        # The task leaves a user who is active again alone.
        self.user.is_active = False
        self.user.save()

        tasks.end_matrix_access(self.user.uuid.hex)

        # A bot that is a homeserver admin has also locked the account, which
        # then refuses the listing itself. Unlocked, so that what follows shows
        # the devices are gone, not just refused.
        listing = httpx.get(
            f"{HOMESERVER_URL}/_matrix/client/v3/devices",
            params={"user_id": self.matrix_user_id},
            headers={"Authorization": f"Bearer {AS_TOKEN}"},
            timeout=5,
        )
        if listing.status_code != 200:
            self.assertEqual(listing.json()["errcode"], "M_USER_LOCKED")
            matrix_client.set_locked(self.matrix_user_id, False)

        # External clients too: a deactivated user keeps no session at all.
        self.assertEqual(self._device_ids(), set())
        for session in sessions:
            whoami = httpx.get(
                f"{HOMESERVER_URL}/_matrix/client/v3/account/whoami",
                headers={"Authorization": f"Bearer {session['access_token']}"},
                timeout=5,
            )
            self.assertEqual(whoami.status_code, 401)
            refresh = httpx.post(
                f"{HOMESERVER_URL}/_matrix/client/v3/refresh",
                json={"refresh_token": session["refresh_token"]},
                timeout=5,
            )
            self.assertNotEqual(refresh.status_code, 200)
