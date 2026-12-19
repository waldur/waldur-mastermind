from unittest import mock

from rest_framework import status, test

from waldur_core.logging.enums import ObservableObjectType
from waldur_core.logging.tests import factories as logging_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING, OfferingStates
from waldur_mastermind.marketplace.site_agent import queries
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_site_agent.tests import factories

RESOURCE = ObservableObjectType.RESOURCE
SYNC = ObservableObjectType.OFFERING_RESOURCES_SYNC


class AgentReachTest(test.APITestCase):
    """Which offerings have a site agent that a message of a type reaches."""

    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory(
            type=SITE_AGENT_OFFERING, state=OfferingStates.ACTIVE
        )
        self.staff = structure_factories.UserFactory(is_staff=True)

    def legacy_queue(self, object_type, user=None):
        subscription = logging_factories.EventSubscriptionFactory(
            user=user or self.staff,
            observable_objects=[{"object_type": object_type.value}],
        )
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=subscription,
            offering_uuid=self.offering.uuid,
            object_type=object_type.value,
        )

    def test_an_agent_on_its_own_queue_gets_every_type(self):
        factories.make_agent_with_consumer(
            offering=self.offering,
            user=self.staff,
            rmq_username="agent",
            queue_created=True,
        )
        self.assertTrue(queries.reaches_agent(self.offering, RESOURCE))
        self.assertTrue(queries.reaches_agent(self.offering, SYNC))

    def test_an_agent_whose_queue_was_never_created_gets_nothing(self):
        factories.make_agent_with_consumer(offering=self.offering, user=self.staff)
        self.assertFalse(queries.reaches_agent(self.offering, RESOURCE))

    def test_a_legacy_queue_gets_only_its_own_type(self):
        self.legacy_queue(RESOURCE)
        self.assertTrue(queries.reaches_agent(self.offering, RESOURCE))
        self.assertFalse(queries.reaches_agent(self.offering, SYNC))

    def test_a_legacy_queue_of_a_deactivated_user_gets_nothing(self):
        self.legacy_queue(
            RESOURCE, user=structure_factories.UserFactory(is_active=False)
        )
        self.assertFalse(queries.reaches_agent(self.offering, RESOURCE))

    def test_a_global_consumer_is_not_an_agent(self):
        # A staff user's bindingless consumer gets every marketplace message,
        # but acts on none of them.
        logging_factories.EventConsumerFactory(
            user=self.staff, rmq_username="idm", queue_created=True
        )
        self.assertFalse(queries.reaches_agent(self.offering, RESOURCE))
        self.assertFalse(queries.reaches_agent(self.offering, SYNC))

    def test_an_agent_of_another_offering_does_not_count(self):
        factories.make_agent_with_consumer(
            user=self.staff, rmq_username="agent", queue_created=True
        )
        self.assertFalse(queries.reaches_agent(self.offering, RESOURCE))

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_offering_sync_with_only_a_global_consumer_is_refused(
        self, mocked_publish_messages
    ):
        logging_factories.EventConsumerFactory(
            user=self.staff, rmq_username="idm", queue_created=True
        )
        self.client.force_authenticate(self.staff)

        response = self.client.post(
            marketplace_factories.OfferingFactory.get_url(
                self.offering, "sync_resources"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        mocked_publish_messages.assert_not_called()
