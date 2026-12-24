from unittest import mock

from rest_framework import test

from waldur_core.core.tests.helpers import present
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes, ResourceStates
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import fixtures


class OrderProcessedTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ScriptFixture()

    @mock.patch("waldur_mastermind.marketplace_script.utils.docker")
    @mock.patch("waldur_mastermind.marketplace_script.utils.check_docker_socket_access")
    def test_process_order(self, mock_check_access, mock_docker):
        fixtures.mock_docker_run(mock_docker, b"OK")
        self.fixture.offering.secret_options = {
            "language": "python",
            "create": 'print("test creation")',
        }
        self.fixture.offering.save()
        order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            created_by=self.fixture.owner,
            offering=self.fixture.offering,
            attributes={
                "name": "name",
            },
            limits={"cpu": 10},
            state=OrderStates.EXECUTING,
        )
        orders_utils.process_order(order, self.fixture.staff)
        mock_docker.DockerClient().containers.create.assert_called_once()
        self.assertEqual(
            mock_docker.DockerClient().containers.create.call_args.kwargs[
                "environment"
            ]["ATTRIBUTES"],
            '{"name": "name"}',
        )
        self.assertEqual(
            mock_docker.DockerClient().containers.create.call_args.kwargs[
                "environment"
            ]["LIMITS"],
            '{"cpu": 10}',
        )

    @mock.patch("waldur_mastermind.marketplace_script.utils.docker")
    @mock.patch("waldur_mastermind.marketplace_script.utils.check_docker_socket_access")
    def test_resource_switches_back_to_ok_after_plan_switch(
        self, mock_check_access, mock_docker
    ):
        """Regression test for https://github.com/waldur/waldur-mastermind/issues/72

        After a successful switch_plan order, the resource must transition
        from Updating back to OK.
        """
        fixtures.mock_docker_run(mock_docker, b"OK")

        # Arrange: resource in OK state with plan1
        plan1 = marketplace_factories.PlanFactory(offering=self.fixture.offering)
        plan2 = marketplace_factories.PlanFactory(offering=self.fixture.offering)
        resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
            plan=plan1,
            state=ResourceStates.OK,
        )

        # Create an UPDATE order for plan switch (no old_limits = plan switch, not limit update)
        order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            created_by=self.fixture.owner,
            offering=self.fixture.offering,
            resource=resource,
            plan=plan2,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
        )

        # Act
        orders_utils.process_order(order, self.fixture.staff)

        # Assert
        resource.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(resource.state, ResourceStates.OK)
        self.assertEqual(resource.plan, plan2)
        self.assertEqual(order.state, OrderStates.DONE)


@mock.patch("waldur_mastermind.marketplace.orders.processors.validate_limits")
class UpdateOrderValidationTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ScriptFixture()
        self.offering = self.fixture.offering
        self.offering.secret_options = {"language": "python", "update": "print(1)"}
        self.offering.save()

    def make_order(self, attributes):
        return marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            resource=self.fixture.resource,
            type=OrderTypes.UPDATE,
            attributes=attributes,
            limits={"cpu": 4},
            state=OrderStates.PENDING_CONSUMER,
        )

    def validate(self, order):
        processor = plugins.manager.get_processor(
            self.offering.type, "update_resource_processor"
        )
        present(processor)(order).validate_order(mock.Mock())

    def test_limit_update_stores_the_validated_limits(self, validate_limits):
        validate_limits.return_value = {"cpu": 4, "derived": 8}
        order = self.make_order({"old_limits": {"cpu": 2}})
        self.validate(order)
        validate_limits.assert_called_once()
        self.assertEqual(order.limits, {"cpu": 4, "derived": 8})

    def test_renewal_stores_the_validated_limits(self, validate_limits):
        validate_limits.return_value = {"cpu": 4, "derived": 8}
        order = self.make_order({"action": "renew"})
        self.validate(order)
        self.assertEqual(order.limits, {"cpu": 4, "derived": 8})

    def test_plan_switch_does_not_validate_limits(self, validate_limits):
        self.validate(self.make_order({}))
        validate_limits.assert_not_called()

    def test_script_checks_still_apply(self, validate_limits):
        self.offering.secret_options = {"language": "python"}
        self.offering.save()
        with self.assertRaisesMessage(Exception, "Script is not defined."):
            self.validate(self.make_order({"old_limits": {"cpu": 2}}))
