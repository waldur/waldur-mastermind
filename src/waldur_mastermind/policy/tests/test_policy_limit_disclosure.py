import json

from ddt import data, ddt, unpack
from django.core import mail
from django.test import override_settings
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import enable_notifications
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import models, tasks, utils
from waldur_mastermind.policy.tests import factories

LIMIT = 14257
# What the offering has cost its customers so far: over no limit by itself.
SPENT = 14199
VISIBILITY = structure_models.ProjectBillingVisibility
NOTIFICATION = "marketplace_policy.notification_about_project_cost_exceeded_limit"


@ddt
@override_settings(WALDUR_COST_POLICY_DEBOUNCE_SECONDS=0)
@freeze_time("2026-07-15")
class OrderRefusalTest(test.APITestCase):
    """An order refused by a cost policy does not tell what the policy allows
    or what has been spent: whoever may order need not be shown the costs."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        self.customer.project_billing_visibility = VISIBILITY.NONE
        self.customer.save()
        for role in (ProjectRole.MANAGER, CustomerRole.OWNER):
            role.add_permission(PermissionEnum.CREATE_ORDER)
        self.offering = marketplace_factories.OfferingFactory(customer=self.customer)
        self.plan = marketplace_factories.PlanFactory(
            offering=self.offering, unit_price=0
        )
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, billing_type=BillingTypes.LIMIT, type="cpu"
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.plan, component=component, price=10
        )
        self.resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=ResourceStates.OK,
        )

    def add_cost(self, cost):
        invoice, _ = invoices_models.Invoice.objects.get_or_create(
            customer=self.customer, month=7, year=2026, defaults={"tax_percent": 0}
        )
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=self.resource,
            unit_price=cost,
            quantity=1,
        )

    def create_policy(self, factory, scope):
        return factory(
            scope=scope,
            limit_cost=LIMIT,
            period=models.ProjectEstimatedCostPolicy.Periods.TOTAL,
            actions="block_creation_of_new_resources",
        )

    def order(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.post(
            marketplace_factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
                "offering": marketplace_factories.OfferingFactory.get_public_url(
                    self.offering
                ),
                "plan": marketplace_factories.PlanFactory.get_public_url(self.plan),
                "limits": {"cpu": 10},
                "attributes": {"name": "test"},
            },
        )

    def assert_refused_without_figures(self, scope):
        for user in ("manager", "owner"):
            with self.subTest(user=user):
                response = self.order(user)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                message = json.dumps(response.data, default=str)
                self.assertIn("prohibited by", message)
                self.assertIn(scope.uuid.hex, message)
                self.assertNotIn(str(LIMIT), message)
                self.assertNotIn(str(SPENT + 100), message)

    @data(
        (factories.ProjectEstimatedCostPolicyFactory, "project"),
        (factories.CustomerEstimatedCostPolicyFactory, "customer"),
    )
    @unpack
    def test_order_that_would_go_over_the_limit(self, factory, scope):
        self.add_cost(SPENT)
        self.create_policy(factory, getattr(self.fixture, scope))
        self.assert_refused_without_figures(getattr(self.fixture, scope))

    def test_order_that_would_go_over_the_offerings_limit(self):
        self.add_cost(SPENT)
        policy = self.create_policy(
            factories.OfferingEstimatedCostPolicyFactory, self.offering
        )
        policy.apply_to_all = True
        policy.save()
        self.assert_refused_without_figures(self.offering)

    def test_order_under_a_fired_policy(self):
        self.add_cost(LIMIT + 1)
        policy = self.create_policy(
            factories.ProjectEstimatedCostPolicyFactory, self.fixture.project
        )
        utils.evaluate_policies([policy])
        policy.refresh_from_db()
        self.assertTrue(policy.has_fired)
        self.assert_refused_without_figures(self.fixture.project)


@ddt
class CostAlertMailTest(test.APITestCase):
    """The alert to the project team tells the limit only to those of the team
    the organization shows the project's costs to."""

    def setUp(self):
        enable_notifications(NOTIFICATION)
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.team = {
            name: getattr(self.fixture, name) for name in ("member", "manager", "admin")
        }

    def set_visibility(self, value):
        self.fixture.customer.project_billing_visibility = value
        self.fixture.customer.save()

    def told_limit(self, message):
        parts = [message.body, *(part[0] for part in message.alternatives)]
        told = {str(LIMIT) in part for part in parts}
        self.assertEqual(len(told), 1, parts)
        return told.pop()

    @data(
        (VISIBILITY.NONE, set()),
        (VISIBILITY.MANAGERS, {"manager", "admin"}),
        (VISIBILITY.ALL, {"member", "manager", "admin"}),
    )
    @unpack
    def test_project_team(self, visibility, readers):
        self.set_visibility(visibility)
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=self.fixture.project, limit_cost=LIMIT
        )

        tasks.notify_project_team(core_utils.serialize_instance(policy))

        told = {message.to[0]: self.told_limit(message) for message in mail.outbox}
        self.assertEqual(
            told, {user.email: name in readers for name, user in self.team.items()}
        )
        for message in mail.outbox:
            self.assertIn("cost has exceeded the limit", message.body)
            self.assertNotIn("None", message.body)

    def test_organization_owners(self):
        self.set_visibility(VISIBILITY.NONE)
        owner = self.fixture.owner
        policy = factories.CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, limit_cost=LIMIT
        )

        tasks.notify_customer_owners(core_utils.serialize_instance(policy))

        self.assertEqual([message.to for message in mail.outbox], [[owner.email]])
        self.assertTrue(self.told_limit(mail.outbox[0]))
