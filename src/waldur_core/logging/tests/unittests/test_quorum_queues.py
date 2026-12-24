import io
from typing import Any
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from waldur_core.logging import backend
from waldur_core.logging.backend import (
    SUBSCRIPTION_QUEUE_ARGUMENTS,
    RabbitMQManagementBackend,
    queue_mismatches,
)
from waldur_core.logging.exceptions import RabbitMQError

RABBITMQ_SETTINGS = {
    "HOST": "localhost",
    "MANAGEMENT_PORT": 15672,
    "USER": "guest",
    "PASSWORD": "guest",
}

CLASSIC_QUEUE: dict[str, Any] = {
    "name": "subscription_a_offering_b_order",
    "type": "classic",
    "messages": 3,
    "arguments": {
        "x-message-ttl": 3600000,
        "x-max-length": 10000,
        "x-overflow": "reject-publish-dlx",
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": "waldur.dlq.messages",
    },
}

QUORUM_QUEUE: dict[str, Any] = {
    "name": "subscription_a_offering_b_order",
    "type": "quorum",
    "messages": 0,
    "arguments": dict(SUBSCRIPTION_QUEUE_ARGUMENTS),
}


def response(status_code, json=None, text=""):
    mock = MagicMock()
    mock.status_code = status_code
    mock.json.return_value = json
    mock.text = text
    return mock


class SubscriptionQueueArgumentsTest(SimpleTestCase):
    def test_queues_are_quorum(self):
        self.assertEqual(SUBSCRIPTION_QUEUE_ARGUMENTS["x-queue-type"], "quorum")

    def test_overflow_is_documented_for_quorum_queues(self):
        self.assertIn(
            SUBSCRIPTION_QUEUE_ARGUMENTS["x-overflow"], ("drop-head", "reject-publish")
        )


class QueueMismatchesTest(SimpleTestCase):
    def test_classic_queue_mismatches_quorum_arguments(self):
        self.assertTrue(queue_mismatches(CLASSIC_QUEUE, SUBSCRIPTION_QUEUE_ARGUMENTS))

    def test_queue_without_type_is_treated_as_classic(self):
        queue = {**QUORUM_QUEUE, "type": None}
        self.assertTrue(queue_mismatches(queue, SUBSCRIPTION_QUEUE_ARGUMENTS))

    def test_matching_quorum_queue(self):
        self.assertFalse(queue_mismatches(QUORUM_QUEUE, SUBSCRIPTION_QUEUE_ARGUMENTS))

    def test_quorum_queue_with_different_argument(self):
        queue = {
            **QUORUM_QUEUE,
            "arguments": {**QUORUM_QUEUE["arguments"], "x-max-length": 5},
        }
        self.assertTrue(queue_mismatches(queue, SUBSCRIPTION_QUEUE_ARGUMENTS))


@patch("waldur_core.logging.backend.settings")
@patch("waldur_core.logging.backend.requests.delete")
@patch("waldur_core.logging.backend.requests.get")
@patch("waldur_core.logging.backend.requests.put")
class CreateQueueReplaceMismatchedTest(SimpleTestCase):
    def test_classic_queue_is_replaced(self, mock_put, mock_get, mock_delete, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.side_effect = [
            response(400, text="inequivalent arg 'x-queue-type'"),
            response(201),
        ]
        mock_get.return_value = response(200, json=CLASSIC_QUEUE)
        mock_delete.return_value = response(204)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertTrue(result)
        mock_delete.assert_called_once()
        self.assertEqual(mock_put.call_count, 2)
        self.assertEqual(
            mock_put.call_args[1]["json"]["arguments"]["x-queue-type"], "quorum"
        )

    def test_not_replaced_by_default(self, mock_put, mock_get, mock_delete, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.return_value = response(400, text="inequivalent arg")

        result = RabbitMQManagementBackend().create_queue(
            "vhost", CLASSIC_QUEUE["name"], arguments=SUBSCRIPTION_QUEUE_ARGUMENTS
        )

        self.assertFalse(result)
        mock_get.assert_not_called()
        mock_delete.assert_not_called()

    def test_matching_queue_is_not_deleted(self, mock_put, mock_get, mock_delete, s):
        # The PUT failed for another reason; the queue already matches.
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.return_value = response(500, text="internal error")
        mock_get.return_value = response(200, json=QUORUM_QUEUE)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            QUORUM_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertFalse(result)
        mock_delete.assert_not_called()

    def test_missing_queue_is_not_deleted(self, mock_put, mock_get, mock_delete, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.return_value = response(500, text="internal error")
        mock_get.return_value = response(404)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            QUORUM_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertFalse(result)
        mock_delete.assert_not_called()

    def test_old_queue_restored_when_new_queue_fails(
        self, mock_put, mock_get, mock_delete, s
    ):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.side_effect = [
            response(400, text="inequivalent arg"),
            response(400, text="rejected"),
            response(201),
        ]
        mock_get.side_effect = [response(200, json=CLASSIC_QUEUE), response(404)]
        mock_delete.return_value = response(204)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertFalse(result)
        self.assertEqual(mock_put.call_count, 3)
        restored = mock_put.call_args[1]["json"]["arguments"]
        self.assertEqual(restored["x-queue-type"], "classic")
        self.assertEqual(restored["x-overflow"], "reject-publish-dlx")

    def test_concurrent_replace_counts_as_success(
        self, mock_put, mock_get, mock_delete, s
    ):
        # Another replacer created the quorum queue between our DELETE and PUT.
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.side_effect = [
            response(400, text="inequivalent arg"),
            response(400, text="inequivalent arg"),
        ]
        mock_get.side_effect = [
            response(200, json=CLASSIC_QUEUE),
            response(200, json=QUORUM_QUEUE),
        ]
        mock_delete.return_value = response(204)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertTrue(result)
        self.assertEqual(mock_put.call_count, 2)

    def test_queue_deleted_by_someone_else_is_created(
        self, mock_put, mock_get, mock_delete, s
    ):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.side_effect = [response(400, text="inequivalent arg"), response(201)]
        mock_get.return_value = response(200, json=CLASSIC_QUEUE)
        mock_delete.return_value = response(404)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertTrue(result)

    def test_declared_again_with_other_arguments_fails_without_restore(
        self, mock_put, mock_get, mock_delete, s
    ):
        # A client re-declared a classic queue between our DELETE and PUT.
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.side_effect = [
            response(400, text="inequivalent arg"),
            response(400, text="inequivalent arg"),
        ]
        mock_get.side_effect = [
            response(200, json=CLASSIC_QUEUE),
            response(200, json=CLASSIC_QUEUE),
        ]
        mock_delete.return_value = response(204)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertFalse(result)
        self.assertEqual(mock_put.call_count, 2)

    def test_existing_quorum_queue_is_kept(self, mock_put, mock_get, mock_delete, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_put.return_value = response(204)

        result = RabbitMQManagementBackend().create_queue(
            "vhost",
            QUORUM_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        self.assertTrue(result)
        mock_get.assert_not_called()
        mock_delete.assert_not_called()


CONSUMED_CLASSIC_QUEUE = {
    **CLASSIC_QUEUE,
    "consumer_details": [
        {"channel_details": {"connection_name": "10.0.0.1:5000 -> 10.0.0.2:15674"}},
        {"channel_details": {"connection_name": "10.0.0.1:5000 -> 10.0.0.2:15674"}},
        {"channel_details": {"connection_name": "10.0.0.3:6000 -> 10.0.0.2:15674"}},
    ],
}


@patch("waldur_core.logging.backend.settings")
@patch("waldur_core.logging.backend.requests.delete")
@patch("waldur_core.logging.backend.requests.get")
@patch("waldur_core.logging.backend.requests.put")
class ReplacedQueueConsumersAreDisconnectedTest(SimpleTestCase):
    """Older site agents only resubscribe when their connection drops."""

    def record(self, events, mock_put, mock_delete, puts, deletes):
        def put(url, **kwargs):
            events.append("put")
            return puts.pop(0)

        def delete(url, **kwargs):
            events.append(("close", url) if "/connections/" in url else "delete")
            return deletes.pop(0) if deletes else response(204)

        mock_put.side_effect = put
        mock_delete.side_effect = delete

    def replace(self):
        return RabbitMQManagementBackend().create_queue(
            "vhost",
            CLASSIC_QUEUE["name"],
            arguments=SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

    def test_connections_closed_after_new_queue_exists(
        self, mock_put, mock_get, mock_delete, s
    ):
        s.RABBITMQ = RABBITMQ_SETTINGS
        events = []
        self.record(
            events,
            mock_put,
            mock_delete,
            [response(400, text="inequivalent arg"), response(201)],
            [],
        )
        mock_get.return_value = response(200, json=CONSUMED_CLASSIC_QUEUE)

        self.assertTrue(self.replace())

        self.assertEqual(events[:3], ["put", "delete", "put"])
        closed = [e[1] for e in events[3:]]
        # One close per connection, even with two consumers on one connection.
        self.assertEqual(len(closed), 2)
        self.assertTrue(all("%20-%3E%20" in url for url in closed))
        reason = mock_delete.call_args.kwargs["headers"]["X-Reason"]
        self.assertIn(CLASSIC_QUEUE["name"], reason)

    def test_connections_closed_after_concurrent_replace(
        self, mock_put, mock_get, mock_delete, s
    ):
        s.RABBITMQ = RABBITMQ_SETTINGS
        events = []
        self.record(
            events,
            mock_put,
            mock_delete,
            [response(400, text="inequivalent arg"), response(400, text="x")],
            [],
        )
        mock_get.side_effect = [
            response(200, json=CONSUMED_CLASSIC_QUEUE),
            response(200, json=QUORUM_QUEUE),
        ]

        self.assertTrue(self.replace())
        self.assertEqual(sum(1 for e in events if isinstance(e, tuple)), 2)

    def test_connections_closed_after_old_queue_restored(
        self, mock_put, mock_get, mock_delete, s
    ):
        # The delete cancelled the subscriptions; they must reattach to the
        # restored queue.
        s.RABBITMQ = RABBITMQ_SETTINGS
        events = []
        self.record(
            events,
            mock_put,
            mock_delete,
            [response(400, text="x"), response(400, text="x"), response(201)],
            [],
        )
        mock_get.side_effect = [
            response(200, json=CONSUMED_CLASSIC_QUEUE),
            response(404),
        ]

        self.assertFalse(self.replace())
        self.assertEqual(events[:4], ["put", "delete", "put", "put"])
        self.assertEqual(sum(1 for e in events if isinstance(e, tuple)), 2)

    def test_connections_kept_when_queue_could_not_be_restored(
        self, mock_put, mock_get, mock_delete, s
    ):
        # Reconnecting to a missing queue would only get not_found.
        s.RABBITMQ = RABBITMQ_SETTINGS
        events = []
        self.record(
            events,
            mock_put,
            mock_delete,
            [response(400, text="x"), response(400, text="x"), response(400)],
            [],
        )
        mock_get.side_effect = [
            response(200, json=CONSUMED_CLASSIC_QUEUE),
            response(404),
        ]

        self.assertFalse(self.replace())
        self.assertFalse(any(isinstance(e, tuple) for e in events))

    def test_failure_to_close_does_not_fail_replacement(
        self, mock_put, mock_get, mock_delete, s
    ):
        s.RABBITMQ = RABBITMQ_SETTINGS
        events = []
        self.record(
            events,
            mock_put,
            mock_delete,
            [response(400, text="inequivalent arg"), response(201)],
            [response(204), response(500, text="boom"), response(404)],
        )
        mock_get.return_value = response(200, json=CONSUMED_CLASSIC_QUEUE)

        self.assertTrue(self.replace())
        self.assertEqual(sum(1 for e in events if isinstance(e, tuple)), 2)

    def test_replace_requires_arguments(self, mock_put, mock_get, mock_delete, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        with self.assertRaises(ValueError):
            RabbitMQManagementBackend().create_queue(
                "vhost", QUORUM_QUEUE["name"], replace_mismatched=True
            )
        mock_put.assert_not_called()


@patch("waldur_core.logging.backend.settings")
@patch("waldur_core.logging.backend.requests.get")
class StrictListingTest(SimpleTestCase):
    def test_unreadable_vhosts_raise_in_strict_mode(self, mock_get, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_get.return_value = response(500, text="error")
        rmq = RabbitMQManagementBackend()
        self.assertEqual(rmq.list_all_subscription_queues(), [])
        with self.assertRaises(RabbitMQError):
            rmq.list_all_subscription_queues(strict=True)

    def test_unreadable_vhost_queues_raise_in_strict_mode(self, mock_get, s):
        s.RABBITMQ = RABBITMQ_SETTINGS
        mock_get.side_effect = lambda url, **kwargs: (
            response(200, json=[{"name": "vhost1"}])
            if url.endswith("/vhosts")
            else response(500, text="error")
        )
        rmq = RabbitMQManagementBackend()
        self.assertEqual(rmq.list_all_subscription_queues(), [])
        with self.assertRaises(RabbitMQError):
            rmq.list_all_subscription_queues(strict=True)


@patch.object(backend, "RabbitMQManagementBackend")
class MigrateSubscriptionQueuesCommandTest(SimpleTestCase):
    def setup_listing(self, mock_backend_class, queues):
        rmq = mock_backend_class.return_value
        rmq.list_all_subscription_queues.return_value = [
            {"vhost": "vhost1", "queues": queues, "total_messages": 0}
        ]
        # The fresh read before replacing returns the listed queue by default.
        by_name = {q["name"]: q for q in queues}
        rmq.get_queue.side_effect = lambda vhost, name: by_name.get(name)
        return rmq

    def run_command(self, *args):
        out = io.StringIO()
        call_command("migrate_subscription_queues", *args, stdout=out, stderr=out)
        return out.getvalue()

    def test_check_only_reports_migration_needed(self, mock_backend_class):
        self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        with self.assertRaises(SystemExit) as cm:
            self.run_command("--check-only")
        self.assertEqual(cm.exception.code, 1)

    def test_check_only_reports_no_migration_needed(self, mock_backend_class):
        self.setup_listing(mock_backend_class, [QUORUM_QUEUE])
        with self.assertRaises(SystemExit) as cm:
            self.run_command("--check-only")
        self.assertEqual(cm.exception.code, 0)

    def test_dry_run_changes_nothing(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        output = self.run_command("--dry-run")
        rmq.create_queue.assert_not_called()
        self.assertIn("Would replace vhost1/", output)

    def test_replaces_only_classic_queues(self, mock_backend_class):
        consumer_queue = {**CLASSIC_QUEUE, "name": "consumer_" + "a" * 32}
        rmq = self.setup_listing(
            mock_backend_class,
            [CLASSIC_QUEUE, {**QUORUM_QUEUE, "name": "subscription_x"}, consumer_queue],
        )
        rmq.create_queue.return_value = True

        self.run_command()

        replaced = [c.args[1] for c in rmq.create_queue.call_args_list]
        self.assertEqual(replaced, [CLASSIC_QUEUE["name"], consumer_queue["name"]])
        for call in rmq.create_queue.call_args_list:
            self.assertTrue(call.kwargs["replace_mismatched"])
            self.assertEqual(call.kwargs["arguments"], SUBSCRIPTION_QUEUE_ARGUMENTS)

    def test_vhost_filter(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        self.run_command("--vhost", "other")
        rmq.create_queue.assert_not_called()

    def test_failure_raises(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        rmq.create_queue.return_value = False
        with self.assertRaises(CommandError):
            self.run_command()

    def test_listing_uses_strict_mode(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [QUORUM_QUEUE])
        self.run_command()
        rmq.list_all_subscription_queues.assert_called_once_with(strict=True)

    def test_check_only_unreadable_broker_is_unknown(self, mock_backend_class):
        rmq = mock_backend_class.return_value
        rmq.list_all_subscription_queues.side_effect = RabbitMQError("down")
        with self.assertRaises(SystemExit) as cm:
            self.run_command("--check-only")
        self.assertEqual(cm.exception.code, 2)

    def test_unreadable_broker_fails_migration(self, mock_backend_class):
        rmq = mock_backend_class.return_value
        rmq.list_all_subscription_queues.side_effect = RabbitMQError("down")
        with self.assertRaises(CommandError):
            self.run_command()

    def test_quorum_queue_with_outdated_arguments_needs_migration(
        self, mock_backend_class
    ):
        queue = {
            **QUORUM_QUEUE,
            "arguments": {**QUORUM_QUEUE["arguments"], "x-overflow": "drop-head"},
        }
        self.setup_listing(mock_backend_class, [queue])
        with self.assertRaises(SystemExit) as cm:
            self.run_command("--check-only")
        self.assertEqual(cm.exception.code, 1)

    def test_deleted_queue_is_not_recreated(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        rmq.get_queue.side_effect = None
        rmq.get_queue.return_value = None
        output = self.run_command()
        rmq.create_queue.assert_not_called()
        self.assertIn("no longer exists", output)

    def test_queue_replaced_meanwhile_is_skipped(self, mock_backend_class):
        rmq = self.setup_listing(mock_backend_class, [CLASSIC_QUEUE])
        rmq.get_queue.side_effect = None
        rmq.get_queue.return_value = QUORUM_QUEUE
        output = self.run_command()
        rmq.create_queue.assert_not_called()
        self.assertIn("already up to date", output)
