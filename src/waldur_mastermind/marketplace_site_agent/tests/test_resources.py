from unittest import mock

from django.db import transaction
from django.test import TestCase, override_settings
from rest_framework import status, test

from waldur_core.core import events as domain_events
from waldur_core.logging.enums import EventType
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_site_agent import utils
from waldur_mastermind.marketplace_site_agent.tests import (
    factories as site_agent_factories,
)
from waldur_mastermind.marketplace_site_agent.tests import (
    fixtures as site_agent_fixtures,
)


class UnlinkTest(test.APITestCase):
    def setUp(self):
        self.fixture = site_agent_fixtures.MarketplaceSiteAgentFixture()
        self.url = factories.ResourceFactory.get_url(
            self.fixture.resource, action="unlink"
        )

    def test_unlink(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_202_ACCEPTED, response.status_code)

    def test_unlink_erred_resource(self):
        self.client.force_authenticate(self.fixture.staff)
        self.fixture.resource.state = ResourceStates.ERRED
        self.fixture.resource.save()
        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_202_ACCEPTED, response.status_code)

    def test_unlink_deletes_resource_and_scope_in_task(self):
        resource = self.fixture.resource
        resource.scope = structure_factories.TestNewInstanceFactory()
        resource.save()
        scope = resource.scope
        self.client.force_authenticate(self.fixture.staff)
        with mock.patch.object(
            resources_tasks.unlink_resource,
            "delay",
            side_effect=resources_tasks.unlink_resource,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(self.url)
        self.assertFalse(models.Resource.objects.filter(id=resource.id).exists())
        self.assertFalse(type(scope).objects.filter(id=scope.id).exists())


class ResourcePullTest(test.APITestCase):
    def setUp(self):
        self.fixture = site_agent_fixtures.MarketplaceSiteAgentFixture()
        resource = self.fixture.resource
        resource.state = ResourceStates.OK
        resource.backend_id = "test-backend-id"
        resource.scope = None
        resource.save()
        self.url = factories.ResourceFactory.get_url(
            self.fixture.resource, action="pull"
        )
        # An agent of the offering on its own queue, which every type reaches.
        site_agent_factories.make_agent_with_consumer(
            offering=resource.offering,
            user=self.fixture.staff,
            rmq_username="agent",
            queue_created=True,
        )

    @override_settings(task_always_eager=True)
    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_resource_pull(self, mock_push_resource_update_message):
        mock_push_resource_update_message.return_value = None
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_202_ACCEPTED, response.status_code, response.data)
        mock_push_resource_update_message.assert_called_once()

    @override_settings(task_always_eager=True)
    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_resource_pull_passes_force_true(self, mock_push_resource_update_message):
        """User-triggered pull must pass force=True to bypass deduplication."""
        mock_push_resource_update_message.return_value = None
        self.client.force_authenticate(self.fixture.staff)
        self.client.post(self.url)
        mock_push_resource_update_message.assert_called_once_with(mock.ANY, force=True)

    @override_settings(task_always_eager=True)
    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_support_may_pull(self, mock_push_resource_update_message):
        self.client.force_authenticate(structure_factories.UserFactory(is_support=True))
        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_202_ACCEPTED, response.status_code, response.data)
        mock_push_resource_update_message.assert_called_once_with(mock.ANY, force=True)

    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_pull_leaves_the_resource_state_alone(self, mock_push):
        # The agent reads the resource back and acts only on an OK or erred
        # one, and it reports nothing back, so neither state may change.
        self.client.force_authenticate(self.fixture.staff)
        for state in (ResourceStates.OK, ResourceStates.ERRED):
            models.Resource.objects.filter(pk=self.fixture.resource.pk).update(
                state=state
            )
            response = self.client.post(self.url)
            self.assertEqual(status.HTTP_202_ACCEPTED, response.status_code)
            self.fixture.resource.refresh_from_db()
            self.assertEqual(self.fixture.resource.state, state)
        self.assertEqual(mock_push.call_count, 2)

    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_pull_with_no_agent_on_a_queue_is_refused(self, mock_push):
        models.Resource.objects.filter(pk=self.fixture.resource.pk).update(
            offering=factories.OfferingFactory(type=self.fixture.offering.type)
        )
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_409_CONFLICT, response.status_code)
        self.assertIn("next scheduled run", response.data["detail"])
        mock_push.assert_not_called()
        self.fixture.resource.refresh_from_db()
        self.assertEqual(self.fixture.resource.state, ResourceStates.OK)

    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_project_member_without_the_permission_may_not_pull(
        self, mock_push_resource_update_message
    ):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(self.url)
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)
        mock_push_resource_update_message.assert_not_called()


def _django_on_commit(func, using=None, robust=False):
    transaction.get_connection(using).on_commit(func, robust)


class PushResourceUpdateMessageTest(TestCase):
    def setUp(self):
        # conftest runs on_commit callbacks the moment they are registered;
        # these tests need Django's own, which captureOnCommitCallbacks runs
        # when its block ends, as a commit would.
        self.enterContext(
            mock.patch.object(transaction, "on_commit", _django_on_commit)
        )
        self.fixture = site_agent_fixtures.MarketplaceSiteAgentFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.backend_id = "test-backend-id"
        self.resource.save()

    def _push(self, force):
        with self.captureOnCommitCallbacks(execute=True):
            utils.push_resource_update_message(self.resource, force=force)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_force_sends_even_when_content_unchanged(self, mock_prepare, mock_publish):
        """With force=True, message is sent even if payload hash hasn't changed."""
        self._push(force=True)
        self.assertEqual(mock_publish.call_count, 1)

        # Second call with identical content — still sent because force=True
        self._push(force=True)
        self.assertEqual(mock_publish.call_count, 2)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_periodic_skips_when_content_unchanged(self, mock_prepare, mock_publish):
        """Without force, second call with same content is skipped (periodic dedup)."""
        self._push(force=False)
        self.assertEqual(mock_publish.call_count, 1)

        # Second call with identical content — skipped
        self._push(force=False)
        self.assertEqual(mock_publish.call_count, 1)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_force_updates_cache_for_periodic(self, mock_prepare, mock_publish):
        """force=True updates the cache, so a subsequent periodic call is skipped."""
        self._push(force=True)
        self.assertEqual(mock_publish.call_count, 1)

        # Periodic call sees same content in cache — skipped
        self._push(force=False)
        self.assertEqual(mock_publish.call_count, 1)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_payload_carries_the_grace_period(self, mock_prepare, mock_publish):
        self._push(force=True)
        payload = mock_prepare.call_args.args[1]
        self.assertIs(payload["is_in_grace_period"], False)
        self.assertIsNone(payload["grace_period_end_date"])

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_a_flag_saved_in_a_transaction_is_sent_after_the_commit(
        self, mock_prepare, mock_publish
    ):
        # The agent reads the resource back when the message arrives: sent
        # before the commit, it would read the flag unset and never apply it.
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                resource = models.Resource.objects.select_for_update().get(
                    pk=self.resource.pk
                )
                resource.paused = True
                resource.save()
                mock_publish.assert_not_called()
            mock_publish.assert_not_called()
        mock_publish.assert_called_once()
        self.assertIs(mock_prepare.call_args.args[1]["paused"], True)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_the_message_carries_the_committed_flags(self, mock_prepare, mock_publish):
        with self.captureOnCommitCallbacks(execute=True):
            utils.push_resource_update_message(self.resource, force=True)
            models.Resource.objects.filter(pk=self.resource.pk).update(paused=True)
        self.assertIs(mock_prepare.call_args.args[1]["paused"], True)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_nothing_is_sent_for_a_resource_deleted_before_the_commit(
        self, mock_publish
    ):
        with self.captureOnCommitCallbacks(execute=True):
            utils.push_resource_update_message(self.resource, force=True)
            models.Resource.objects.filter(pk=self.resource.pk).delete()
        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_a_failed_send_neither_fails_the_commit_nor_stops_the_next(
        self, mock_prepare, mock_publish
    ):
        # In production a send that fails after the commit is logged: the
        # change is already saved, and the resend repairs a lost message.
        self.enterContext(mock.patch.object(domain_events, "robust_on_commit", True))
        other = factories.ResourceFactory(
            offering=self.resource.offering,
            project=self.resource.project,
            state=ResourceStates.OK,
            backend_id="other-backend-id",
        )
        mock_prepare.reset_mock()
        mock_publish.reset_mock()
        mock_publish.side_effect = [ConnectionError("broker down"), None]
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                utils.push_resource_update_message(self.resource, force=True)
                utils.push_resource_update_message(other, force=True)
        self.assertEqual(mock_publish.call_count, 2)
        sent = [call.args[1]["resource_uuid"] for call in mock_prepare.call_args_list]
        self.assertEqual(sent, [self.resource.uuid.hex, other.uuid.hex])


class GracePeriodChangedTest(TestCase):
    def setUp(self):
        self.fixture = site_agent_fixtures.MarketplaceSiteAgentFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.backend_id = "test-backend-id"
        self.resource.save()
        self.event = resource_events.ResourceGracePeriodChanged(
            resource=self.resource,
            event_type=EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED,
        )

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
        return_value=[{"vhost": "v", "topic": "t", "payload": "p"}],
    )
    def test_the_agent_is_told_once_however_often_it_is_delivered(
        self, mock_prepare, mock_publish
    ):
        with self.captureOnCommitCallbacks(execute=True):
            domain_events.publish(self.event)
        self.assertEqual(mock_publish.call_count, 1)

        # A second delivery carries the same content, which is not sent again.
        with self.captureOnCommitCallbacks(execute=True):
            domain_events.publish(self.event)
        self.assertEqual(mock_publish.call_count, 1)

    def test_opening_the_window_publishes_the_event(self):
        with (
            mock.patch.object(
                type(self.resource), "is_in_grace_period_on", return_value=True
            ),
            domain_events.captured() as seen,
        ):
            self.assertTrue(resources_utils.sync_grace_period_signal(self.resource))
        self.assertIn(self.event, seen)


class ProjectMoveResourceMessageTest(test.APITestCase):
    def setUp(self):
        self.fixture = site_agent_fixtures.MarketplaceSiteAgentFixture()
        resource = self.fixture.resource
        resource.state = ResourceStates.OK
        resource.save()
        self.new_customer = structure_factories.CustomerFactory()

    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_resource_message_sent_on_project_move(self, mock_push):
        structure_utils.move_project(
            self.fixture.project, self.new_customer, preserve_permissions=True
        )
        mock_push.assert_called_once_with(self.fixture.resource, force=True)

    @mock.patch(
        "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"
    )
    def test_non_ok_resource_not_notified_on_project_move(self, mock_push):
        self.fixture.resource.state = ResourceStates.ERRED
        self.fixture.resource.save()
        structure_utils.move_project(
            self.fixture.project, self.new_customer, preserve_permissions=True
        )
        mock_push.assert_not_called()
