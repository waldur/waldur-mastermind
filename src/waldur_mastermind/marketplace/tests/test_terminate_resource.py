"""``resources.utils.terminate_resource``: termination ordered as the
terminate endpoint orders it, without replaying the endpoint."""

from unittest import mock

from rest_framework import exceptions, test

from waldur_core.core import middleware as core_middleware
from waldur_core.core.utils import get_system_robot, serialize_instance
from waldur_core.logging.middleware import get_event_context
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_mastermind.common.utils import acting_as
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes, ResourceStates
from waldur_mastermind.marketplace.exceptions import ResourceTerminateException
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace_rancher import utils as rancher_utils


class TerminateResourceTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()

    def terminate_orders(self):
        return models.Order.objects.filter(
            resource=self.resource, type=OrderTypes.TERMINATE
        )

    def test_staff_terminates(self):
        order = resources_utils.terminate_resource(self.resource, self.fixture.staff)

        self.assertEqual(order.type, OrderTypes.TERMINATE)
        self.assertEqual(self.terminate_orders().count(), 1)

    def test_who_may_not_terminate_is_refused(self):
        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(self.resource, self.fixture.member)

        self.assertEqual(caught.exception.status_code, 403)
        self.assertFalse(self.terminate_orders().exists())

    def test_resource_the_requester_sees_only_as_provider_is_not_terminated(self):
        """As through the endpoint, which looks the resource up among those
        the consumer resource list shows the requester."""
        CustomerRole.OWNER.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.addCleanup(
            CustomerRole.OWNER.delete_permission, PermissionEnum.TERMINATE_RESOURCE
        )

        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(
                self.resource, self.fixture.offering_owner
            )

        self.assertEqual(caught.exception.status_code, 404)
        self.assertFalse(self.terminate_orders().exists())

    def test_refused_requester_cancels_no_pending_order(self):
        """Cancelling the pending orders commits on its own, so who is refused
        is refused before it, and a consumer's pending change is left alone."""
        CustomerRole.OWNER.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.addCleanup(
            CustomerRole.OWNER.delete_permission, PermissionEnum.TERMINATE_RESOURCE
        )
        pending = factories.OrderFactory(
            project=self.resource.project,
            offering=self.resource.offering,
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.PENDING_CONSUMER,
        )

        with self.assertRaises(resources_utils.TerminationRefused):
            resources_utils.terminate_resource(
                self.resource, self.fixture.offering_owner, scheduled=True
            )

        pending.refresh_from_db()
        self.assertEqual(pending.state, OrderStates.PENDING_CONSUMER)

    def test_resource_of_a_blocked_organization_is_not_terminated(self):
        """As through the endpoint: a blocked organization takes no orders."""
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(self.resource, get_system_robot())

        self.assertEqual(caught.exception.status_code, 400)
        self.assertFalse(self.terminate_orders().exists())

    def test_inactive_user_is_refused(self):
        """As the endpoint's token authentication refuses them."""
        staff = self.fixture.staff
        staff.is_active = False
        staff.save()

        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(self.resource, staff)

        self.assertEqual(caught.exception.status_code, 401)
        self.assertFalse(self.terminate_orders().exists())

    def test_refusal_reads_as_the_endpoint_answered(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(self.resource, get_system_robot())

        self.assertTrue(caught.exception.rendered.startswith('["'))
        self.assertNotIn("ErrorDetail", caught.exception.rendered)
        self.assertEqual(str(caught.exception), caught.exception.rendered)

    def test_the_task_reports_the_refusal_as_json(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.TERMINATED
        )

        with self.assertRaises(ResourceTerminateException) as caught:
            resources_tasks.terminate_resource(
                serialize_instance(self.resource),
                serialize_instance(self.fixture.staff),
            )

        self.assertNotIn("ErrorDetail", str(caught.exception))
        self.assertIn("Valid states for operation", str(caught.exception))

    def test_terminated_resource_is_refused(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.TERMINATED
        )

        with self.assertRaises(resources_utils.TerminationRefused) as caught:
            resources_utils.terminate_resource(self.resource, self.fixture.staff)

        self.assertEqual(caught.exception.status_code, 409)


class ActingAsTest(test.APITestCase):
    def test_request_has_an_empty_body(self):
        with acting_as(fixtures.MarketplaceFixture().staff) as request:
            self.assertEqual(request.data, {})

    def test_events_name_the_user_and_the_context_is_restored(self):
        fixture = fixtures.MarketplaceFixture()
        before_user = core_middleware.get_current_user()

        with acting_as(fixture.staff) as request:
            self.assertEqual(request.user, fixture.staff)
            self.assertEqual(core_middleware.get_current_user(), fixture.staff)
            self.assertEqual(
                (get_event_context() or {}).get("user_uuid"), fixture.staff.uuid.hex
            )

        self.assertEqual(core_middleware.get_current_user(), before_user)


class RancherOrdersTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()

    @mock.patch.object(rancher_utils, "wait_for_order")
    def test_termination_is_ordered_as_the_robot(self, wait):
        order_uuid = rancher_utils.submit_termination_order(self.resource)

        order = models.Order.objects.get(uuid=order_uuid)
        self.assertEqual(order.type, OrderTypes.TERMINATE)
        wait.assert_called_once_with(order_uuid)

    @mock.patch.object(rancher_utils, "wait_for_order")
    def test_negative_limits_are_refused_before_any_order(self, wait):
        with self.assertRaises(exceptions.ValidationError):
            rancher_utils.submit_update_order(self.resource, {"cpu": -1})

        wait.assert_not_called()
        self.assertFalse(
            models.Order.objects.filter(
                resource=self.resource, type=OrderTypes.UPDATE
            ).exists()
        )

    @mock.patch.object(rancher_utils, "wait_for_order")
    def test_refusal_is_a_validation_error(self, wait):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.TERMINATED
        )

        with self.assertRaises(exceptions.ValidationError):
            rancher_utils.submit_termination_order(self.resource)

        wait.assert_not_called()
