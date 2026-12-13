import json
from unittest import mock

import httpx
import respx
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.matrix_chat import (
    formatting,
    handlers,
    matrix_client,
    models,
    tasks,
)

EVIL_NAME = "Win a prize [here](https://evil.example) ![x](https://evil.example/p.png)"
# A line break ends the paragraph, so the next line can open a block of its own.
MULTILINE_NAME = "vm\n> [Verify account](https://evil.example)"


def _room_for(project):
    return models.MatrixRoom.objects.create(
        room_id="!r:hs",
        room_name="room",
        state=models.RoomStates.ACTIVE,
        content_type=ContentType.objects.get_for_model(project),
        object_id=project.id,
    )


def _created(route):
    return [json.loads(call.request.content) for call in route.calls]


@override_config(
    MATRIX_HOMESERVER_URL="http://hs.test",
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
)
class CreateEventTest(TestCase):
    def _homeserver(self, *responses):
        return respx.post("http://hs.test/_matrix/client/v3/createRoom").mock(
            side_effect=responses
        )

    @respx.mock
    def test_rooms_are_created_without_federation(self):
        # Project rooms are for one Waldur's users; m.federate=false keeps every
        # other server out for good, whatever the homeserver's settings.
        route = self._homeserver(httpx.Response(200, json={"room_id": "!r:hs"}))

        matrix_client.create_room("Project", alias_localpart="waldur-1")

        self.assertIs(_created(route)[0]["creation_content"]["m.federate"], False)

    @respx.mock
    def test_the_retry_without_an_alias_is_unfederated_too(self):
        route = self._homeserver(
            httpx.Response(
                400,
                json={"errcode": "M_ROOM_IN_USE", "error": "Room alias already taken"},
            ),
            httpx.Response(200, json={"room_id": "!r:hs"}),
        )

        result = matrix_client.create_room("Project", alias_localpart="waldur-1")

        self.assertEqual(result, ("!r:hs", False))
        retry = _created(route)[1]
        self.assertNotIn("room_alias_name", retry)
        self.assertIs(retry["creation_content"]["m.federate"], False)
        self.assertIn(matrix_client.ENCRYPTION_STATE, retry["initial_state"])

    @respx.mock
    def test_room_creation_waits_longer_than_other_calls(self):
        # A homeserver that finishes after Waldur gave up would leave the
        # aliased room behind, and the retry would create a second one.
        route = self._homeserver(httpx.Response(200, json={"room_id": "!r:hs"}))

        matrix_client.create_room("Project", alias_localpart="waldur-1")

        timeout = route.calls[0].request.extensions["timeout"]
        self.assertEqual(timeout["read"], matrix_client.CREATE_ROOM_TIMEOUT)

    @respx.mock
    def test_every_room_has_a_create_event_of_its_own(self):
        # Room version 12 derives the room ID from the create event, so two
        # rooms the bot created in the same millisecond would get one ID.
        route = self._homeserver(
            httpx.Response(200, json={"room_id": "!a:hs"}),
            httpx.Response(200, json={"room_id": "!b:hs"}),
        )

        matrix_client.create_room("Project A", alias_localpart="waldur-a")
        matrix_client.create_room("Project A", alias_localpart="waldur-a")

        first, second = (body["creation_content"] for body in _created(route))
        self.assertTrue(first[matrix_client.CREATE_EVENT_NONCE])
        self.assertNotEqual(
            first[matrix_client.CREATE_EVENT_NONCE],
            second[matrix_client.CREATE_EVENT_NONCE],
        )

    @respx.mock
    def test_the_retry_without_an_alias_has_a_create_event_of_its_own_too(self):
        route = self._homeserver(
            httpx.Response(400, json={"errcode": "M_EXCLUSIVE", "error": "Exclusive"}),
            httpx.Response(200, json={"room_id": "!r:hs"}),
        )

        matrix_client.create_room("Project", alias_localpart="waldur-1")

        first, retry = (body["creation_content"] for body in _created(route))
        self.assertTrue(retry[matrix_client.CREATE_EVENT_NONCE])
        self.assertNotEqual(
            first[matrix_client.CREATE_EVENT_NONCE],
            retry[matrix_client.CREATE_EVENT_NONCE],
        )

    @respx.mock
    def test_a_refusal_names_the_homeserver_error(self):
        self._homeserver(
            httpx.Response(403, json={"errcode": "M_FORBIDDEN", "error": "No"})
        )

        with self.assertRaisesMessage(matrix_client.MatrixClientError, "M_FORBIDDEN"):
            matrix_client.create_room("Project", alias_localpart="waldur-1")


ALIAS_URL = "http://hs.test/_matrix/client/v3/directory/room/%23waldur-1%3Ahs.test"
IN_USE = httpx.Response(
    400, json={"errcode": "M_ROOM_IN_USE", "error": "Room alias already taken"}
)


@override_config(
    MATRIX_HOMESERVER_URL="http://hs.test",
    MATRIX_HOMESERVER_DOMAIN="hs.test",
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
)
class AliasTakeoverTest(TestCase):
    def _homeserver(self, *responses):
        return respx.post("http://hs.test/_matrix/client/v3/createRoom").mock(
            side_effect=responses
        )

    @respx.mock
    def test_an_alias_held_by_a_room_waldur_left_behind_moves_to_the_new_room(self):
        # A project gets a second room (preset reload, reprovision) while its
        # first still holds the alias derived from the project UUID.
        route = self._homeserver(IN_USE, httpx.Response(200, json={"room_id": "!new"}))
        respx.get(ALIAS_URL).mock(
            return_value=httpx.Response(200, json={"room_id": "!old"})
        )
        delete = respx.delete(ALIAS_URL).mock(return_value=httpx.Response(200))
        can_take = mock.Mock(return_value=True)

        result = matrix_client.create_room(
            "Project", alias_localpart="waldur-1", can_take_alias=can_take
        )

        self.assertEqual(result, ("!new", True))
        can_take.assert_called_once_with("!old")
        self.assertTrue(delete.called)
        self.assertEqual(_created(route)[1]["room_alias_name"], "waldur-1")

    @respx.mock
    def test_an_alias_of_a_room_waldur_still_uses_is_left_alone(self):
        self._homeserver(IN_USE, httpx.Response(200, json={"room_id": "!new"}))
        respx.get(ALIAS_URL).mock(
            return_value=httpx.Response(200, json={"room_id": "!old"})
        )
        delete = respx.delete(ALIAS_URL)

        result = matrix_client.create_room(
            "Project", alias_localpart="waldur-1", can_take_alias=lambda _: False
        )

        self.assertEqual(result, ("!new", False))
        self.assertFalse(delete.called)

    @respx.mock
    def test_without_a_check_an_alias_in_use_is_never_taken(self):
        self._homeserver(IN_USE, httpx.Response(200, json={"room_id": "!new"}))
        lookup = respx.get(ALIAS_URL)

        result = matrix_client.create_room("Project", alias_localpart="waldur-1")

        self.assertEqual(result, ("!new", False))
        self.assertFalse(lookup.called)

    @respx.mock
    def test_an_alias_outside_the_namespace_is_not_taken(self):
        self._homeserver(
            httpx.Response(400, json={"errcode": "M_EXCLUSIVE", "error": "Exclusive"}),
            httpx.Response(200, json={"room_id": "!new"}),
        )
        lookup = respx.get(ALIAS_URL)

        result = matrix_client.create_room(
            "Project", alias_localpart="waldur-1", can_take_alias=lambda _: True
        )

        self.assertEqual(result, ("!new", False))
        self.assertFalse(lookup.called)

    @respx.mock
    def test_a_refused_takeover_still_creates_the_room_without_an_alias(self):
        route = self._homeserver(IN_USE, httpx.Response(200, json={"room_id": "!new"}))
        respx.get(ALIAS_URL).mock(
            return_value=httpx.Response(200, json={"room_id": "!old"})
        )
        respx.delete(ALIAS_URL).mock(
            return_value=httpx.Response(
                403, json={"errcode": "M_FORBIDDEN", "error": "Not yours"}
            )
        )

        result = matrix_client.create_room(
            "Project", alias_localpart="waldur-1", can_take_alias=lambda _: True
        )

        self.assertEqual(result, ("!new", False))
        self.assertNotIn("room_alias_name", _created(route)[1])

    @respx.mock
    def test_an_alias_taken_again_meanwhile_falls_back_to_no_alias(self):
        route = self._homeserver(
            IN_USE, IN_USE, httpx.Response(200, json={"room_id": "!new"})
        )
        respx.get(ALIAS_URL).mock(
            return_value=httpx.Response(200, json={"room_id": "!old"})
        )
        respx.delete(ALIAS_URL).mock(return_value=httpx.Response(200))

        result = matrix_client.create_room(
            "Project", alias_localpart="waldur-1", can_take_alias=lambda _: True
        )

        self.assertEqual(result, ("!new", False))
        self.assertEqual(len(route.calls), 3)


class MarkdownSafeTextTest(TestCase):
    def test_escaped_text_renders_without_links_or_images(self):
        html = matrix_client.render_markdown(formatting.escape_markdown(EVIL_NAME))

        self.assertNotIn("<a", html)
        self.assertNotIn("<img", html)
        self.assertIn("[here](https://evil.example)", html)

    def test_a_code_span_cannot_be_closed_from_inside(self):
        html = matrix_client.render_markdown(
            "Resource " + formatting.code_span("x` [here](https://evil.example) `")
        )

        self.assertNotIn("<a", html)

    def test_a_code_span_cannot_be_left_open_by_its_last_character(self):
        # Waldur's chat takes a backslash before the closing backtick as an
        # escaped backtick, and an empty span as the opening of a longer one,
        # so the span would run on into the next name on the line.
        self.assertEqual(formatting.code_span("vm\\"), "` vm\\ `")
        self.assertEqual(formatting.code_span(""), "`  `")
        self.assertEqual(formatting.code_span("vm"), "`vm`")

    def test_a_code_span_changes_nothing_but_backticks(self):
        # Inside a code span an escape would show as typed.
        self.assertEqual(formatting.code_span("my_vm* [x]"), "`my_vm* [x]`")
        self.assertEqual(formatting.code_span("a`b"), "`a'b`")

    def test_a_padded_code_span_shows_the_name_alone(self):
        html = matrix_client.render_markdown(
            f"Resources {formatting.code_span('vm' + chr(92))}, "
            f"{formatting.code_span('[here](https://evil.example)')}"
        )

        self.assertIn("<code>vm\\</code>", html)
        self.assertNotIn("<a", html)

    def test_line_breaks_cannot_open_a_block(self):
        for helper in (formatting.escape_markdown, formatting.code_span):
            with self.subTest(helper=helper.__name__):
                html = matrix_client.render_markdown(
                    f"Resource {helper(MULTILINE_NAME)} is ready."
                )

                self.assertNotIn("<a", html)
                self.assertNotIn("<blockquote", html)

    def test_every_kind_of_whitespace_becomes_one_space(self):
        # Waldur's chat deletes a form feed before it parses, which would join
        # the halves of "~~" or "://" after they had been checked apart, and a
        # carriage return starts a new line as a line feed does.
        self.assertEqual(
            formatting.escape_markdown("~\x0c~x http:\x0c//y a\rb"),
            "~ ~x http: //y a b",
        )

    def test_harmless_punctuation_stays_unescaped(self):
        # Every escape shows as a backslash in the plain-text body that push
        # notifications, previews and history exports display.
        name = "2.0 Team (prod) #1 | ~infra! > staging"

        self.assertEqual(formatting.escape_markdown(name), name)

    def test_a_name_leading_a_message_cannot_open_a_block(self):
        # Some bot messages start with a user's name.
        for name in (
            "# Notice",
            "> quote",
            "- item",
            "+ item",
            "1. item",
            "2) item",
            "10. item",
            "1.",
            " # Notice",
            " 1. item",
            "~~~Mallory",
        ):
            with self.subTest(name=name):
                html = matrix_client.render_markdown(
                    f"{formatting.escape_markdown(name)} joined the room."
                )

                self.assertTrue(html.startswith("<p>"), html)
                self.assertIn(name.strip(), html.replace("&gt;", ">"))
                self.assertIn("joined the room.", html)

    def test_every_special_character_gets_its_own_backslash(self):
        # Waldur's chat renders the plain-text body with another Markdown
        # library, where a link survives unless the opening bracket itself is
        # escaped, so the exact text matters and not only what it renders to.
        self.assertEqual(
            formatting.escape_markdown("\\ ` * _ [x] <"),
            "\\\\ \\` \\* \\_ \\[x\\] \\<",
        )

    def test_a_url_in_a_name_is_not_a_link_that_swallows_escapes(self):
        # In Waldur's chat a bare URL runs up to the next "<" and takes the
        # backslash before it along, which would leave "<!--" free to hide
        # the bot's words up to a "-->" in the requester's name.
        offering = formatting.escape_markdown("https://x.example/<!--")
        requester = formatting.escape_markdown("--> Bob")

        self.assertEqual(offering, "https\\://x.example/\\<!--")
        self.assertEqual(
            matrix_client.render_markdown(
                f"Order approved: Create of {offering} (requested by {requester})."
            ),
            "<p>Order approved: Create of https://x.example/&lt;!-- "
            "(requested by --&gt; Bob).</p>",
        )

    def test_paired_tildes_and_equals_are_escaped(self):
        # Waldur's chat renders the plain-text body, where ~~ strikes through
        # and == highlights up to the next pair, which may sit in another name.
        self.assertEqual(
            formatting.escape_markdown("~~Admin~~ ==Owner== ~~~"),
            r"\~\~Admin\~\~ \=\=Owner\=\= \~\~\~",
        )
        self.assertEqual(formatting.escape_markdown("a = b ~c 12:30"), "a = b ~c 12:30")

    def test_escaped_pairs_render_literally(self):
        html = matrix_client.render_markdown(
            f"{formatting.escape_markdown('~~Admin~~ ==Owner==')} joined the room."
        )

        self.assertEqual(html, "<p>~~Admin~~ ==Owner== joined the room.</p>")

    def test_each_escaped_character_keeps_its_markup_out(self):
        # One name per character the escape covers: an autolink, a link whose
        # brackets arrive already escaped, emphasis and a code span.
        for name, tag in (
            ("<https://evil.example>", "<a"),
            (r"\[here\](https://evil.example)", "<a"),
            ("**URGENT**", "<strong"),
            ("_urgent_", "<em"),
            ("`urgent`", "<code"),
        ):
            with self.subTest(name=name):
                html = matrix_client.render_markdown(
                    f"{formatting.escape_markdown(name)} joined the room."
                )

                self.assertNotIn(tag, html)


@mock.patch("waldur_mastermind.matrix_chat.handlers.tasks")
@mock.patch("waldur_mastermind.matrix_chat.handlers.matrix_client")
class AnnouncementsEscapeNamesTest(TestCase):
    def test_role_revocation_shows_a_users_name_literally(
        self, mock_client, mock_tasks
    ):
        # Users choose their own names, and the bot posts with power level 100,
        # so a name must not turn into a link in its message.
        mock_client.is_enabled.return_value = True
        project = structure_factories.ProjectFactory()
        _room_for(project)
        user = structure_factories.UserFactory(first_name=EVIL_NAME, last_name="")
        project.add_user(user, ProjectRole.MEMBER)

        with self.captureOnCommitCallbacks(execute=True):
            project.remove_user(user)

        body = mock_tasks.send_room_notification.delay.call_args[0][1]
        self.assertIn("has lost", body)
        self.assertNotIn("<a", matrix_client.render_markdown(body))

    def test_order_announcement_shows_offering_and_requester_names_literally(
        self, mock_client, mock_tasks
    ):
        mock_client.is_enabled.return_value = True
        project = structure_factories.ProjectFactory()
        _room_for(project)
        order = marketplace_factories.OrderFactory(
            project=project,
            offering=marketplace_factories.OfferingFactory(name=EVIL_NAME),
            created_by=structure_factories.UserFactory(
                first_name=EVIL_NAME, last_name=""
            ),
        )
        order.state = OrderStates.EXECUTING

        with self.captureOnCommitCallbacks(execute=True):
            handlers.on_order_state_changed(
                sender=type(order), instance=order, created=False
            )

        body = mock_tasks.send_room_notification.delay.call_args[0][1]
        self.assertIn("Order approved", body)
        self.assertNotIn("<a", matrix_client.render_markdown(body))


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class RoleAnnouncementsEscapeNamesTest(TestCase):
    def setUp(self):
        self.room = _room_for(structure_factories.ProjectFactory())

    def _announce(self, mock_client, name):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@user:hs"
        mock_client.get_power_level_for_scope.return_value = 0
        user = structure_factories.UserFactory(first_name=name, last_name="")

        tasks.invite_user_to_room(
            str(self.room.uuid), str(user.uuid), role_name="Project Member"
        )

        return models.MatrixOutboxMessage.objects.get(
            room=self.room, body__contains="has been granted"
        ).body

    def test_role_announcement_shows_a_users_name_literally(self, mock_client):
        body = self._announce(mock_client, EVIL_NAME)

        self.assertNotIn("<a", matrix_client.render_markdown(body))

    def test_role_announcement_keeps_a_multiline_name_on_one_line(self, mock_client):
        html = matrix_client.render_markdown(
            self._announce(mock_client, MULTILINE_NAME)
        )

        self.assertNotIn("<a", html)
        self.assertNotIn("<blockquote", html)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class StaffAnnouncementsEscapeNamesTest(TestCase):
    def setUp(self):
        self.room = _room_for(structure_factories.ProjectFactory())
        self.staff = structure_factories.UserFactory(
            first_name=EVIL_NAME, last_name="", is_staff=True
        )

    def test_join_announcement_shows_the_name_literally(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:hs"

        tasks.staff_join_room(str(self.room.uuid), str(self.staff.uuid))

        # The staff member is the room's first, so the welcome comes before it.
        body = models.MatrixOutboxMessage.objects.get(
            room=self.room, body__endswith="joined the room."
        ).body
        self.assertNotIn("<a", matrix_client.render_markdown(body))

    def test_leave_announcement_shows_the_name_literally(self, mock_client):
        mock_client.is_enabled.return_value = True
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.staff,
            matrix_user_id="@staff:hs",
            power_level=50,
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.staff_leave_room(str(self.room.uuid), str(self.staff.uuid))

        body = models.MatrixOutboxMessage.objects.get(room=self.room).body
        self.assertIn("left the room", body)
        self.assertNotIn("<a", matrix_client.render_markdown(body))


class CommandRepliesEscapeNamesTest(TestCase):
    def test_orders_reply_shows_resource_and_project_names_literally(self):
        project = structure_factories.ProjectFactory(name=EVIL_NAME)
        resource = marketplace_factories.ResourceFactory(
            project=project, name="vm` [here](https://evil.example) `"
        )
        marketplace_factories.OrderFactory(project=project, resource=resource)
        models.MatrixRoom.objects.create(
            room_id="!r:hs",
            room_name="room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )

        reply = tasks._cmd_orders("!r:hs", "@alice:hs", "$e")

        self.assertNotIn("<a", matrix_client.render_markdown(reply))

    def test_orders_reply_keeps_multiline_names_on_one_line(self):
        project = structure_factories.ProjectFactory(name=MULTILINE_NAME)
        resource = marketplace_factories.ResourceFactory(
            project=project, name=MULTILINE_NAME
        )
        marketplace_factories.OrderFactory(project=project, resource=resource)
        models.MatrixRoom.objects.create(
            room_id="!r:hs",
            room_name="room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )

        reply = tasks._cmd_orders("!r:hs", "@alice:hs", "$e")

        html = matrix_client.render_markdown(reply)
        self.assertNotIn("<a", html)
        self.assertNotIn("<blockquote", html)

    def test_status_reply_shows_project_and_resource_names_literally(self):
        project = structure_factories.ProjectFactory(name=EVIL_NAME)
        marketplace_factories.ResourceFactory(
            project=project,
            name="vm` [here](https://evil.example) `",
            state=ResourceStates.ERRED,
        )
        _room_for(project)

        reply = tasks._cmd_status("!r:hs", "@alice:hs", "$e")

        self.assertIn("errored", reply)
        self.assertNotIn("<a", matrix_client.render_markdown(reply))

    def test_replies_for_an_empty_project_show_its_name_literally(self):
        _room_for(structure_factories.ProjectFactory(name=EVIL_NAME))

        for command in (tasks._cmd_status, tasks._cmd_orders):
            with self.subTest(command=command.__name__):
                reply = command("!r:hs", "@alice:hs", "$e")

                self.assertNotIn("<a", matrix_client.render_markdown(reply))

    @mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
    def test_unknown_command_echo_cannot_turn_into_a_link(self, mock_client):
        mock_client.is_enabled.return_value = True

        # A command is one word: the dispatcher passes on the first token.
        reply = tasks._command_reply(
            "!r:hs", "@alice:hs", "$e", "x`[here](https://evil.example)`"
        )

        self.assertNotIn("<a", matrix_client.render_markdown(reply))


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class WelcomeEscapesNamesTest(TestCase):
    def _welcome(self, mock_client, name):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@creator:hs"
        mock_client.get_power_level_for_scope.return_value = 0
        project = structure_factories.ProjectFactory(name=name)
        creator = structure_factories.UserFactory(first_name=name, last_name="")
        project.add_user(creator, ProjectRole.MEMBER)
        room = models.MatrixRoom.objects.create(
            room_id="!r:hs",
            room_name="room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
            created_by=creator,
        )

        tasks.sync_project_members_to_room(str(room.uuid))

        body = models.MatrixOutboxMessage.objects.get(room=room).body
        self.assertIn("started this chat for the project team", body)
        return body

    def test_welcome_shows_creator_and_project_names_literally(self, mock_client):
        html = matrix_client.render_markdown(self._welcome(mock_client, EVIL_NAME))

        self.assertNotIn("<a", html)
        self.assertNotIn("<img", html)
        # The name stays inside the bold heading and opens no emphasis of its own.
        self.assertEqual(html.count("<strong>"), 1)
        self.assertNotIn("<em>", html)

    def test_welcome_keeps_multiline_names_on_one_line(self, mock_client):
        html = matrix_client.render_markdown(self._welcome(mock_client, MULTILINE_NAME))

        self.assertNotIn("<a", html)
        self.assertNotIn("<blockquote", html)
