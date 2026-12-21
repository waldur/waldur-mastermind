from unittest import mock

from django.test import TestCase
from django.utils import timezone

from waldur_core.logging import backend, tasks
from waldur_core.logging.exceptions import RabbitMQError
from waldur_core.logging.tests import factories

BACKEND = "waldur_core.logging.backend.RabbitMQManagementBackend"


def _ms_ago(seconds):
    return (timezone.now().timestamp() - seconds) * 1000


@mock.patch(f"{BACKEND}.close_connection", return_value=True)
@mock.patch(f"{BACKEND}.create_queue", return_value=True)
@mock.patch(f"{BACKEND}.list_connections")
@mock.patch(f"{BACKEND}.list_queue_readers")
class RestoreEventConsumerQueuesTest(TestCase):
    def setUp(self):
        self.consumer = factories.EventConsumerFactory(
            rmq_username="agentuser", queue_created=True
        )
        self.key = (self.consumer.vhost, self.consumer.queue_name)

    def connection(self, name, age=600, user="agentuser", vhost=None):
        return {
            "name": name,
            "user": user,
            "vhost": vhost or self.consumer.vhost,
            "connected_at": _ms_ago(age),
        }

    def test_missing_queue_is_recreated_and_deaf_connection_closed(
        self, readers, connections, create_queue, close_connection
    ):
        readers.return_value = {}
        connections.return_value = [self.connection("deaf")]

        tasks.restore_event_consumer_queues()

        create_queue.assert_called_once_with(
            self.consumer.vhost,
            self.consumer.queue_name,
            arguments=backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )
        close_connection.assert_called_once_with("deaf", reason=mock.ANY)

    def test_queue_without_reader_gets_its_connections_closed(
        self, readers, connections, create_queue, close_connection
    ):
        # The queue was deleted and recreated: it exists, but the agent's
        # subscription to the old one was cancelled.
        readers.return_value = {self.key: 0}
        connections.return_value = [self.connection("deaf")]

        tasks.restore_event_consumer_queues()

        create_queue.assert_not_called()
        close_connection.assert_called_once_with("deaf", reason=mock.ANY)

    def test_queue_with_reader_is_left_alone(
        self, readers, connections, create_queue, close_connection
    ):
        readers.return_value = {self.key: 1}
        connections.return_value = [self.connection("live")]

        tasks.restore_event_consumer_queues()

        create_queue.assert_not_called()
        close_connection.assert_not_called()

    def test_recent_connection_is_kept(
        self, readers, connections, create_queue, close_connection
    ):
        # It may have subscribed a moment ago, before the broker reported it.
        readers.return_value = {self.key: 0}
        connections.return_value = [self.connection("new", age=5)]

        tasks.restore_event_consumer_queues()

        close_connection.assert_not_called()

    def test_other_users_and_vhosts_are_left_alone(
        self, readers, connections, create_queue, close_connection
    ):
        readers.return_value = {self.key: 0}
        connections.return_value = [
            self.connection("other-user", user="someone-else"),
            self.connection("other-vhost", vhost="another-vhost"),
        ]

        tasks.restore_event_consumer_queues()

        close_connection.assert_not_called()

    def test_offline_consumer_only_gets_its_queue_back(
        self, readers, connections, create_queue, close_connection
    ):
        readers.return_value = {}
        connections.return_value = []

        tasks.restore_event_consumer_queues()

        create_queue.assert_called_once()
        close_connection.assert_not_called()

    def test_connections_kept_when_queue_cannot_be_recreated(
        self, readers, connections, create_queue, close_connection
    ):
        # Reconnecting to a missing queue only fails again.
        readers.return_value = {}
        connections.return_value = [self.connection("deaf")]
        create_queue.return_value = False

        tasks.restore_event_consumer_queues()

        close_connection.assert_not_called()

    def test_unregistered_and_webhook_consumers_are_skipped(
        self, readers, connections, create_queue, close_connection
    ):
        self.consumer.delete()
        factories.EventConsumerFactory(rmq_username="u1", queue_created=False)
        factories.EventConsumerFactory(queue_created=True, rmq_username="")
        factories.EventConsumerFactory(
            rmq_username="u2", queue_created=True, delivery="webhook"
        )
        readers.return_value = {}
        connections.return_value = []

        tasks.restore_event_consumer_queues()

        create_queue.assert_not_called()

    def test_nothing_done_when_broker_cannot_be_read(
        self, readers, connections, create_queue, close_connection
    ):
        readers.side_effect = RabbitMQError("down")

        tasks.restore_event_consumer_queues()

        create_queue.assert_not_called()
        close_connection.assert_not_called()

    def test_failure_to_close_does_not_stop_the_run(
        self, readers, connections, create_queue, close_connection
    ):
        second = factories.EventConsumerFactory(
            rmq_username="agent2", queue_created=True
        )
        readers.return_value = {}
        connections.return_value = [
            self.connection("deaf-1"),
            self.connection("deaf-2", user="agent2", vhost=second.vhost),
        ]
        close_connection.side_effect = [RabbitMQError("refused"), True]

        tasks.restore_event_consumer_queues()

        self.assertEqual(create_queue.call_count, 2)
        self.assertEqual(close_connection.call_count, 2)


@mock.patch(f"{BACKEND}.close_connection", return_value=True)
@mock.patch(f"{BACKEND}.create_queue", return_value=True)
@mock.patch(f"{BACKEND}.list_connections")
@mock.patch(f"{BACKEND}.list_queue_readers")
class RestoreWithoutConsumerCountsTest(TestCase):
    """The broker keeps no statistics (management_agent.disable_metrics_collector,
    on in the official rabbitmq image): queues are listed without a consumer
    count and the connection listing is empty. A missing count is not "no
    reader", so no connection may be closed on its account."""

    def setUp(self):
        self.consumer = factories.EventConsumerFactory(
            rmq_username="agentuser", queue_created=True
        )
        self.key = (self.consumer.vhost, self.consumer.queue_name)
        self.old_connection = {
            "name": "live",
            "user": "agentuser",
            "vhost": self.consumer.vhost,
            "connected_at": _ms_ago(600),
        }

    def test_connections_are_left_alone(
        self, readers, connections, create_queue, close_connection
    ):
        readers.return_value = {self.key: None}
        connections.return_value = [self.old_connection]

        with self.assertLogs("waldur_core.logging.tasks", "WARNING") as logs:
            tasks.restore_event_consumer_queues()

        create_queue.assert_not_called()
        close_connection.assert_not_called()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("consumer counts", logs.output[0])

    def test_warning_is_logged_once_per_run(
        self, readers, connections, create_queue, close_connection
    ):
        second = factories.EventConsumerFactory(
            rmq_username="agent2", queue_created=True
        )
        readers.return_value = {
            self.key: None,
            (second.vhost, second.queue_name): None,
        }
        connections.return_value = []

        with self.assertLogs("waldur_core.logging.tasks", "WARNING") as logs:
            tasks.restore_event_consumer_queues()

        self.assertEqual(len(logs.records), 1)
        close_connection.assert_not_called()

    def test_missing_queue_is_still_recreated_but_no_connection_closed(
        self, readers, connections, create_queue, close_connection
    ):
        # Another queue is listed without a count: the listing is complete, so
        # a queue absent from it is missing, but readers cannot be judged.
        readers.return_value = {("other-vhost", "consumer_other"): None}
        connections.return_value = [self.old_connection]

        tasks.restore_event_consumer_queues()

        create_queue.assert_called_once_with(
            self.consumer.vhost,
            self.consumer.queue_name,
            arguments=backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )
        close_connection.assert_not_called()
