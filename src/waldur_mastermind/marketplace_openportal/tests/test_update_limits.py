"""An order changes the limit of an OpenPortal allocation."""

from types import SimpleNamespace
from unittest import mock

from django.test import override_settings
from rest_framework import test

from waldur_core.core.enums import CoreStates
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.enums import BillingTypes, OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openportal import PLUGIN_NAME
from waldur_openportal import models as openportal_models
from waldur_openportal.backend import OpenPortalBackend


def hours(value):
    return SimpleNamespace(seconds=value * 3600)


@override_settings(task_always_eager=True)
class UpdateLimitsTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(is_staff=True)
        self.project = structure_factories.ProjectFactory()
        settings = structure_factories.ServiceSettingsFactory(type="OpenPortal")
        self.allocation = openportal_models.Allocation.objects.create(
            name="allocation",
            project=self.project,
            service_settings=settings,
            state=CoreStates.OK,
            backend_id="project.portal",
            is_added=True,
            node_limit=100,
        )
        offering = marketplace_factories.OfferingFactory(
            type=PLUGIN_NAME, scope=settings
        )
        marketplace_factories.OfferingComponentFactory(
            offering=offering, type="node", billing_type=BillingTypes.LIMIT
        )
        self.resource = marketplace_factories.ResourceFactory(
            offering=offering,
            project=self.project,
            scope=self.allocation,
            limits={"node": 100},
        )

        # The openportal library talks to a running agent, so its calls are
        # replaced; the backend and the tasks around it are the real ones.
        self.client_mock = mock.Mock()
        self.client_mock.set_resource_limits.side_effect = lambda project, limit: limit
        backend = OpenPortalBackend.__new__(OpenPortalBackend)
        for patcher in (
            mock.patch.object(
                OpenPortalBackend,
                "client",
                new_callable=mock.PropertyMock,
                return_value=self.client_mock,
            ),
            mock.patch.object(
                openportal_models.Allocation, "get_backend", return_value=backend
            ),
            mock.patch.object(
                openportal_models.Allocation,
                "get_project_identifier",
                return_value="project.portal",
            ),
            mock.patch(
                "waldur_openportal.backend.openportal.Usage",
                mock.Mock(from_hours=hours),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def change_limit(self, value):
        order = marketplace_factories.OrderFactory(
            resource=self.resource,
            offering=self.resource.offering,
            plan=self.resource.plan,
            project=self.project,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
            limits={"node": value},
            attributes={"old_limits": self.resource.limits},
        )
        with self.captureOnCommitCallbacks(execute=True):
            orders_utils.process_order(order, self.user)
        order.refresh_from_db()
        self.allocation.refresh_from_db()
        self.resource.refresh_from_db()
        return order

    def test_the_plugin_that_offers_limit_updates_can_process_them(self):
        self.assertTrue(plugins.manager.can_update_limits(PLUGIN_NAME))
        self.assertIsNotNone(
            plugins.manager.get_processor(PLUGIN_NAME, "update_resource_processor")
        )

    def test_the_new_limit_reaches_openportal_and_the_order_completes(self):
        order = self.change_limit(250)

        self.assertEqual(order.state, OrderStates.DONE, order.error_message)
        self.client_mock.set_resource_limits.assert_called_once_with(
            "project.portal", hours(250)
        )
        self.assertEqual(self.allocation.node_limit, 250)
        self.assertEqual(self.allocation.state, CoreStates.OK)
        self.assertEqual(self.resource.limits, {"node": 250})

    def test_the_old_limit_stays_when_openportal_fails(self):
        self.client_mock.set_resource_limits.side_effect = RuntimeError("agent is down")

        order = self.change_limit(250)

        self.assert_failed_with_the_old_limit(order)

    def test_the_old_limit_stays_when_openportal_sets_another_one(self):
        self.client_mock.set_resource_limits.side_effect = lambda *args: hours(100)

        order = self.change_limit(250)

        self.assert_failed_with_the_old_limit(order)

    def assert_failed_with_the_old_limit(self, order):
        self.assertEqual(order.state, OrderStates.ERRED)
        self.assertEqual(self.allocation.node_limit, 100)
        self.assertEqual(self.resource.limits, {"node": 100})

    def test_a_limit_that_follows_the_project_credit_cannot_be_ordered(self):
        invoice_models.CustomerCredit.objects.create(
            customer=self.project.customer, value=1000
        )
        invoice_models.ProjectCredit.objects.create(project=self.project, value=100)

        order = self.change_limit(250)

        self.assertEqual(order.state, OrderStates.ERRED)
        self.assertIn("credit", order.error_message)
        self.client_mock.set_resource_limits.assert_not_called()
        self.assertEqual(self.allocation.node_limit, 100)
        self.assertEqual(self.allocation.state, CoreStates.OK)
        self.assertEqual(self.resource.limits, {"node": 100})
