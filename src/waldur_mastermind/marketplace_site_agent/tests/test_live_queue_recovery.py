"""Site agents across the quorum queue upgrade, against a live RabbitMQ.

Skipped unless a broker is configured, so CI (which has none) never runs it::

    docker run -d --name rmq -p 15672:15672 -p 15674:15674 -p 61613:61613 \\
        --entrypoint sh rabbitmq:4.3-management -c \\
        'echo "[rabbitmq_management,rabbitmq_stomp,rabbitmq_web_stomp]." \\
            > /etc/rabbitmq/enabled_plugins && exec docker-entrypoint.sh rabbitmq-server'
    WALDUR_LIVE_RABBITMQ=guest:guest@127.0.0.1:15672,61613,15674 \\
    DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings_local \\
        uv run pytest --no-migrations -p no:logging \\
        src/waldur_mastermind/marketplace_site_agent/tests/test_live_queue_recovery.py

The format is ``user:password@host:management_port,stomp_port,web_stomp_port``.

Everything on the Mastermind side is real: ``register_queue``, the
``migrate_subscription_queues`` command, ``RabbitMQManagementBackend`` and the
STOMP publisher. The agents are emulated with stomp.py over web-STOMP, copying
the recovery logic of the released listeners:

- ``LegacyAgent``: waldur-site-agent up to 1.0.8-rc.6. It subscribes on
  connect, only logs ERROR frames, and reconnects when the connection drops.
  It registers its queue once, at startup.
- ``CurrentAgent``: 1.0.8-rc.7 and later. On ``Server cancelled subscription``
  it subscribes again on the same connection; on ``not_found`` it registers its
  queue again; when the connection drops it reconnects.

A legacy agent whose queue is deleted outright (not replaced) stays deaf even
after the queue is recreated, and if its connection drops while the queue is
missing it reconnects in a tight loop (~300/s) until the queue is back. The
periodic ``restore_event_consumer_queues`` task recovers both; so it does a
legacy agent left deaf by a replacement that came within ~5 s of it
subscribing, which the management API had not reported yet.
"""

import json
import os
import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

import pytest
import requests
import stomp
import stomp.exception
from django.core.management import call_command
from django.test import override_settings
from rest_framework import status, test
from rest_framework.authtoken.models import Token
from rest_framework.reverse import reverse

from waldur_core.logging import backend as logging_backend
from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging import utils as logging_utils
from waldur_mastermind.marketplace import enums
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_site_agent.tests import factories

LIVE = os.environ.get("WALDUR_LIVE_RABBITMQ", "")

pytestmark = pytest.mark.skipif(
    not LIVE, reason="WALDUR_LIVE_RABBITMQ is not set: needs a live RabbitMQ"
)


def _parse_live(value):
    if not value:
        return {}
    credentials, address = value.rsplit("@", 1)
    user, password = credentials.split(":", 1)
    host, ports = address.split(":", 1)
    management, stomp_port, web_stomp = (int(p) for p in ports.split(","))
    return {
        "HOST": host,
        "USER": user,
        "PASSWORD": password,
        "MANAGEMENT_PORT": management,
        "STOMP_PORT": stomp_port,
        "WEB_STOMP_PORT": web_stomp,
    }


BROKER = _parse_live(LIVE)

# What Mastermind declared before the quorum migration.
PRE_UPGRADE_ARGUMENTS = {
    "x-message-ttl": 60 * 60 * 1000,
    "x-max-length": 10000,
    "x-overflow": "reject-publish-dlx",
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": "waldur.dlq.messages",
}

# The management API publishes consumer details on its statistics interval.
STATS_DELAY = 15
DELIVERY_TIMEOUT = 30


class _Agent(stomp.ConnectionListener):
    """Common part of both agents: a web-STOMP consumer on /amq/queue/<queue>."""

    def __init__(self, registration, password):
        self.queue = registration["queue_name"]
        self.vhost = registration["vhost"]
        self.username = registration["rmq_username"]
        self.password = password
        self.received = []
        self.connects = 0
        self.stopped = False
        self.conn = stomp.WSStompConnection(
            [(BROKER["HOST"], BROKER["WEB_STOMP_PORT"])],
            ws_path="/ws",
            vhost=self.vhost,
            reconnect_attempts_max=1,
            heartbeats=(10000, 10000),
        )
        self.conn.set_listener("agent", self)

    def start(self):
        self._connect(retries=5)

    def stop(self):
        self.stopped = True
        try:
            self.conn.disconnect()
        except Exception:  # noqa: BLE001 - teardown only
            pass

    def _connect(self, retries):
        for attempt in range(retries):
            if self.stopped:
                return
            try:
                self.conn.connect(self.username, self.password, wait=True)
                return
            except (stomp.exception.StompException, OSError):
                time.sleep(min(0.5 * 2**attempt, 5))

    def _subscribe(self, ack):
        self.conn.subscribe(
            destination=f"/amq/queue/{self.queue}", id=self.queue, ack=ack
        )

    def on_message(self, frame):
        self.received.append(json.loads(frame.body)["n"])


class LegacyAgent(_Agent):
    """waldur-site-agent up to 1.0.8-rc.6 (listener.WaldurListener)."""

    def on_connected(self, frame):
        self.connects += 1
        self._subscribe(ack="auto")

    def on_error(self, frame):
        pass  # logged only

    def on_disconnected(self):
        if not self.stopped:
            self._connect(retries=10)


class CurrentAgent(_Agent):
    """waldur-site-agent 1.0.8-rc.7 and later.

    Registration goes through the test client, which belongs to the test's
    thread, so the listener only asks for it and ``serve_registrations`` makes
    the call.
    """

    def __init__(self, registration, password):
        super().__init__(registration, password)
        self.registration_wanted = threading.Event()

    def on_connected(self, frame):
        self.connects += 1
        self._subscribe(ack="client-individual")

    def on_message(self, frame):
        super().on_message(frame)
        self.conn.ack(frame.headers["message-id"], frame.headers["subscription"])

    def on_error(self, frame):
        message = f"{frame.headers.get('message', '')} {frame.body}".lower()
        if "server cancelled subscription" in message:
            self._subscribe(ack="client-individual")
        elif "not_found" in message:
            self.registration_wanted.set()

    def on_disconnected(self):
        if not self.stopped:
            threading.Thread(target=self._connect, args=(20,), daemon=True).start()


@override_settings(
    RABBITMQ={
        key: BROKER.get(key)
        for key in ("HOST", "USER", "PASSWORD", "MANAGEMENT_PORT", "STOMP_PORT")
    }
)
class SiteAgentQueueUpgradeLiveTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        offering = self.fixture.offering
        offering.type = enums.SITE_AGENT_OFFERING
        offering.save()
        self.agent_identity = factories.AgentIdentityFactory(
            offering=offering, name=f"live-{uuid.uuid4().hex[:8]}"
        )
        self.user = self.fixture.staff
        self.client.force_login(self.user)
        self.rmq = logging_backend.RabbitMQManagementBackend()
        self.api = f"http://{BROKER['HOST']}:{BROKER['MANAGEMENT_PORT']}/api"
        self.auth = (BROKER["USER"], BROKER["PASSWORD"])
        self.agents = []

    def tearDown(self):
        for agent in self.agents:
            agent.stop()
        requests.delete(
            f"{self.api}/vhosts/{self.user.uuid.hex}", auth=self.auth, timeout=10
        )

    # Helpers

    def register(self, expected=None):
        url = "http://testserver" + reverse(
            "marketplace-site-agent-identity-detail",
            kwargs={"uuid": self.agent_identity.uuid.hex},
        )
        response = self.client.post(url + "register_queue/", {}, format="json")
        if expected is not None:
            self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def start_agent(self, agent_class, registration):
        agent = agent_class(registration, Token.objects.get(user=self.user).key)
        self.agents.append(agent)
        agent.start()
        self.wait_until_visible(registration)
        return agent

    def queue(self, registration):
        response = requests.get(
            f"{self.api}/queues/{registration['vhost']}/{registration['queue_name']}",
            auth=self.auth,
            timeout=10,
        )
        return response.json() if response.status_code == 200 else None

    def make_pre_upgrade_queue(self, registration):
        """Turn the queue back into the classic queue Mastermind used to declare."""
        self.rmq.delete_queue(registration["vhost"], registration["queue_name"])
        self.assertTrue(
            self.rmq.create_queue(
                registration["vhost"],
                registration["queue_name"],
                arguments=PRE_UPGRADE_ARGUMENTS,
            )
        )
        self.assertEqual(self.queue(registration)["type"], "classic")

    def wait_until_visible(self, registration):
        """Wait until the management API lists the agent as the queue's consumer.

        Only then can a replacement find the agent's connection to close.
        """
        deadline = time.time() + STATS_DELAY
        while time.time() < deadline:
            queue = self.queue(registration) or {}
            if any(
                detail.get("channel_details", {}).get("connection_name")
                for detail in queue.get("consumer_details", [])
            ):
                return
            time.sleep(0.5)
        self.fail("The management API never listed the agent as a consumer")

    def assert_delivered(self, agent, registration, tag):
        logging_utils.publish_stomp_messages(
            [
                {
                    "vhost": registration["vhost"],
                    "topic": registration["queue_name"],
                    "payload": json.dumps({"n": tag}),
                }
            ]
        )
        deadline = time.time() + DELIVERY_TIMEOUT
        while time.time() < deadline and tag not in agent.received:
            if isinstance(agent, CurrentAgent) and agent.registration_wanted.is_set():
                agent.registration_wanted.clear()
                self.register(expected=status.HTTP_200_OK)
            time.sleep(0.2)
        self.assertIn(tag, agent.received, f"queue state: {self.queue(registration)}")

    def assert_current_queue(self, registration):
        queue = self.queue(registration)
        self.assertEqual(queue["type"], "quorum")
        self.assertFalse(
            logging_backend.queue_mismatches(
                queue, logging_backend.SUBSCRIPTION_QUEUE_ARGUMENTS
            )
        )

    def migrate(self, registration):
        call_command("migrate_subscription_queues", vhosts=[registration["vhost"]])

    # Legacy agents (up to 1.0.8-rc.6)

    def test_legacy_agent_follows_migration_to_quorum(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        self.make_pre_upgrade_queue(registration)
        agent = self.start_agent(LegacyAgent, registration)
        self.assert_delivered(agent, registration, "before-upgrade")

        self.migrate(registration)

        self.assert_current_queue(registration)
        self.assert_delivered(agent, registration, "after-upgrade")
        self.assertEqual(agent.connects, 2)

    def test_legacy_agent_follows_repeated_replacements(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        self.make_pre_upgrade_queue(registration)
        agent = self.start_agent(LegacyAgent, registration)

        self.migrate(registration)
        self.assert_delivered(agent, registration, "after-first")

        # A later release changes the queue's arguments again.
        self.wait_until_visible(registration)
        changed = dict(
            logging_backend.SUBSCRIPTION_QUEUE_ARGUMENTS, **{"x-max-length": 20000}
        )
        self.assertTrue(
            self.rmq.create_queue(
                registration["vhost"],
                registration["queue_name"],
                arguments=changed,
                replace_mismatched=True,
            )
        )
        self.assert_delivered(agent, registration, "after-second")
        self.assertEqual(agent.connects, 3)

    def test_legacy_agent_restarting_after_upgrade_gets_quorum_queue(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        self.make_pre_upgrade_queue(registration)

        # A legacy agent registers once, at startup, then subscribes.
        registration = self.register(expected=status.HTTP_200_OK)
        self.assert_current_queue(registration)
        agent = self.start_agent(LegacyAgent, registration)
        self.assert_delivered(agent, registration, "after-restart")

    def restore_queues(self):
        # The agents here connected seconds ago; in production the grace keeps
        # the task away from consumers that have only just subscribed.
        with mock.patch.object(
            logging_tasks, "DEAF_CONNECTION_GRACE", timedelta(seconds=1)
        ):
            logging_tasks.restore_event_consumer_queues()

    def test_legacy_agent_recovers_deleted_queue_by_periodic_check(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        agent = self.start_agent(LegacyAgent, registration)
        self.assert_delivered(agent, registration, "before-delete")

        self.rmq.delete_queue(registration["vhost"], registration["queue_name"])
        time.sleep(2)
        self.assertIsNone(self.queue(registration))

        self.restore_queues()

        self.assert_current_queue(registration)
        self.assert_delivered(agent, registration, "after-check")
        self.assertEqual(agent.connects, 2)

    def test_legacy_agent_recovers_recreated_queue_by_periodic_check(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        agent = self.start_agent(LegacyAgent, registration)
        self.assert_delivered(agent, registration, "before-delete")

        # Deleted, then recreated by something that does not know about the agent.
        self.rmq.delete_queue(registration["vhost"], registration["queue_name"])
        self.assertTrue(
            self.rmq.create_queue(
                registration["vhost"],
                registration["queue_name"],
                arguments=logging_backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
            )
        )
        time.sleep(2)
        self.assertEqual(agent.connects, 1)
        self.assertFalse(self.queue(registration).get("consumers"))

        self.restore_queues()

        self.assert_delivered(agent, registration, "after-check")
        self.assertEqual(agent.connects, 2)

    def test_legacy_agent_reconnecting_to_missing_queue_recovers_by_periodic_check(
        self,
    ):
        registration = self.register(expected=status.HTTP_201_CREATED)
        agent = self.start_agent(LegacyAgent, registration)
        self.assert_delivered(agent, registration, "before-delete")

        # The queue is gone and the connection drops: the agent reconnects
        # over and over, every SUBSCRIBE answered with not_found.
        self.rmq.delete_queue(registration["vhost"], registration["queue_name"])
        for connection in self.rmq.list_connections():
            if connection["user"] == registration["rmq_username"]:
                self.rmq.close_connection(connection["name"], reason="network drop")
        time.sleep(2)
        looping_since = agent.connects
        self.assertGreater(looping_since, 2)

        self.restore_queues()

        self.assert_current_queue(registration)
        self.assert_delivered(agent, registration, "after-check")
        settled = agent.connects
        time.sleep(2)
        self.assertEqual(agent.connects, settled, "the agent is still reconnecting")

    # Current agents (1.0.8-rc.7 and later)

    def test_current_agent_follows_migration_to_quorum(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        self.make_pre_upgrade_queue(registration)
        agent = self.start_agent(CurrentAgent, registration)
        self.assert_delivered(agent, registration, "before-upgrade")

        self.migrate(registration)

        self.assert_current_queue(registration)
        self.assert_delivered(agent, registration, "after-upgrade")

    def test_current_agent_recovers_deleted_queue(self):
        registration = self.register(expected=status.HTTP_201_CREATED)
        agent = self.start_agent(CurrentAgent, registration)
        self.assert_delivered(agent, registration, "before-delete")

        self.rmq.delete_queue(registration["vhost"], registration["queue_name"])

        # The agent registers again; the queue must come back, not just a 200.
        deadline = time.time() + DELIVERY_TIMEOUT
        while time.time() < deadline and not self.queue(registration):
            if agent.registration_wanted.wait(timeout=0.5):
                agent.registration_wanted.clear()
                self.register(expected=status.HTTP_200_OK)
        self.assert_current_queue(registration)
        self.assert_delivered(agent, registration, "after-delete")
