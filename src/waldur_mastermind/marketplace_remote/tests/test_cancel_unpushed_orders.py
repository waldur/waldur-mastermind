import datetime
import uuid
from unittest import mock

import respx
from django.test import testcases
from django.utils import timezone

from waldur_core.core.tests.helpers import present
from waldur_mastermind.marketplace.enums import (
    REMOTE_OFFERING,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace_remote import tasks


class CancelUnpushedRemoteOrdersTest(testcases.TestCase):
    def setUp(self):
        respx.start()
        self.api_url = "https://example.com"
        self.fixture = fixtures.MarketplaceFixture()
        self.project = self.fixture.project
        self.offering = self.fixture.offering
        self.offering.type = REMOTE_OFFERING
        self.offering.secret_options = {
            "api_url": self.api_url,
            "token": "token",
            "customer_uuid": uuid.uuid4().hex,
        }
        self.offering.save()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.CREATING
        self.resource.backend_id = ""
        self.resource.save()
        self.order = factories.OrderFactory(
            project=self.project,
            offering=self.offering,
            plan=self.fixture.plan,
            resource=self.resource,
            type=OrderTypes.CREATE,
            state=OrderStates.EXECUTING,
            backend_id="",
        )
        self.project.end_date = timezone.localdate() - datetime.timedelta(days=2)
        self.project.save()

    def tearDown(self):
        respx.stop()
        super().tearDown()

    def mock_remote_projects(self, projects, status_code=200):
        return respx.get(f"{self.api_url}/api/projects/").respond(
            status_code, json=projects
        )

    def test_cancels_an_unpushed_create_when_the_remote_project_is_missing(self):
        self.mock_remote_projects([])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.CANCELED)
        self.assertIn("never submitted", present(self.order.termination_comment))
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)

    def test_leaves_the_order_when_the_remote_project_exists(self):
        self.mock_remote_projects([{"uuid": uuid.uuid4().hex}])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_an_unexpected_remote_error_does_not_stop_later_orders(self):
        other = fixtures.MarketplaceFixture()
        other.offering.type = REMOTE_OFFERING
        other.offering.secret_options = self.offering.secret_options
        other.offering.save()
        other.resource.state = ResourceStates.CREATING
        other.resource.backend_id = ""
        other.resource.save()
        other_order = factories.OrderFactory(
            project=other.project,
            offering=other.offering,
            plan=other.plan,
            resource=other.resource,
            type=OrderTypes.CREATE,
            state=OrderStates.EXECUTING,
            backend_id="",
        )
        other.project.end_date = self.project.end_date
        other.project.save()

        def lookup(offering, project, client=None):
            if project.pk == self.project.pk:
                raise ValueError("could not parse the remote response")
            return None

        with mock.patch(
            "waldur_mastermind.marketplace_remote.tasks.utils.get_remote_project",
            side_effect=lookup,
        ):
            tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        other_order.refresh_from_db()
        other.resource.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)
        self.assertEqual(other_order.state, OrderStates.CANCELED)
        self.assertEqual(other.resource.state, ResourceStates.TERMINATED)

    def test_leaves_the_order_when_the_remote_cannot_be_reached(self):
        self.mock_remote_projects([], status_code=500)

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_leaves_the_order_on_the_day_after_the_end_date(self):
        self.project.end_date = timezone.localdate() - datetime.timedelta(days=1)
        self.project.save()
        self.mock_remote_projects([])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_leaves_the_order_while_grace_keeps_the_effective_end_open(self):
        self.offering.plugin_options = {"grace_period_days": 30}
        self.offering.save()
        self.mock_remote_projects([])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_leaves_the_order_when_the_project_can_still_be_created(self):
        self.project.end_date = timezone.localdate() + datetime.timedelta(days=10)
        self.project.save()
        self.resource.end_date = timezone.localdate() - datetime.timedelta(days=10)
        self.resource.save()
        self.mock_remote_projects([])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_cancels_when_the_resource_has_ended_and_the_project_is_in_grace(self):
        # Offering grace stays unset, so the resource end date is a hard stop
        # and the project grace is the project's own. The project clock is
        # still open. The project end date is already before yesterday, so the
        # remote project cannot be created.
        self.project.grace_period_days = 10
        self.project.end_date = timezone.localdate() - datetime.timedelta(days=5)
        self.project.save()
        self.resource.end_date = timezone.localdate() - datetime.timedelta(days=1)
        self.resource.save()
        self.mock_remote_projects([])

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.CANCELED)
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)

    def test_leaves_an_order_that_already_has_a_backend_id(self):
        self.order.backend_id = uuid.uuid4().hex
        self.order.save()

        tasks.cancel_unpushed_orders_past_end_date()

        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.EXECUTING)

    def test_processor_fails_locally_when_the_project_end_date_is_past(self):
        self.project.end_date = timezone.localdate() - datetime.timedelta(days=1)
        self.project.save()
        self.mock_remote_projects([])
        project_creation = respx.post(f"{self.api_url}/api/projects/").respond(
            201, json={"uuid": uuid.uuid4().hex}
        )

        orders_utils.process_order(self.order, self.fixture.owner)

        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertFalse(project_creation.called)
        self.assertEqual(self.order.state, OrderStates.ERRED)
        self.assertIn("already past", self.order.error_message)
        self.assertEqual(self.resource.state, ResourceStates.ERRED)
