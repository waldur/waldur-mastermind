"""Usage policies with ``block_creation_of_new_resources`` refuse new orders."""

import re

from ddt import data, ddt
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.utils import month_start
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import tasks
from waldur_mastermind.policy.models import CustomerUsagePolicyComponent
from waldur_mastermind.policy.tests import factories

BLOCK = "block_creation_of_new_resources"


@ddt
class BlockCreationTest(test.APITestCase):
    def setUp(self):
        fixture = structure_fixtures.ProjectFixture()
        self.project = fixture.project
        self.customer = fixture.customer
        self.offering = marketplace_factories.OfferingFactory(
            type="Marketplace.Basic", state=OfferingStates.ACTIVE, shared=True
        )
        self.component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            billing_type=BillingTypes.LIMIT,
            limit_period=LimitPeriods.MONTH,
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        marketplace_factories.PlanComponentFactory(
            plan=self.plan, component=self.component, amount=1, price=1
        )
        self.resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits={"cpu": 10},
            state=ResourceStates.OK,
        )
        self.usage = marketplace_factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=10,
            date=timezone.now(),
            billing_period=month_start(timezone.now()).date(),
        )
        self.client.force_authenticate(fixture.staff)

    def _policy(self, kind, actions=BLOCK, **kwargs):
        if kind == "customer":
            policy = factories.CustomerComponentUsagePolicyFactory(
                scope=self.customer, actions=actions
            )
            CustomerUsagePolicyComponent.objects.create(
                policy=policy, component=self.component, limit=9
            )
            return policy
        if kind == "offering":
            factory = factories.OfferingUsagePolicyFactory
        else:
            factory = factories.SlurmPeriodicUsagePolicyFactory
            kwargs["carryover_enabled"] = False
        kwargs.setdefault("apply_to_all", True)
        policy = factory(scope=self.offering, actions=actions, **kwargs)
        factories.OfferingUsageComponentLimitFactory(
            policy=policy, component=self.component, limit=9
        )
        return policy

    def _use(self, amount):
        self.usage.usage = amount
        self.usage.save()
        tasks.check_polices()

    def _order(self, project=None, offering=None, plan=None, with_plan=True):
        payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                offering or self.offering
            ),
            "project": structure_factories.ProjectFactory.get_url(
                project or self.project
            ),
            "attributes": {"name": "new"},
            "limits": {"cpu": 1},
            "accepting_terms_of_service": True,
        }
        if with_plan:
            payload["plan"] = marketplace_factories.PlanFactory.get_public_url(
                plan or self.plan
            )
        return self.client.post(
            marketplace_factories.OrderFactory.get_list_url(), payload, format="json"
        )

    def assertRefused(self, response):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("prohibited by", str(response.data))
        self.assertFalse(Resource.objects.filter(name="new").exists())
        self.assertFalse(Order.objects.exists())

    def assertAccepted(self, response):
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @data("offering", "customer", "slurm")
    def test_order_is_refused_while_over_the_limit(self, kind):
        self._policy(kind)
        self._use(10)
        self.assertRefused(self._order())
        self._use(5)
        self.assertAccepted(self._order())

    @data("offering", "customer", "slurm")
    def test_policy_without_the_action_refuses_nothing(self, kind):
        self._policy(kind, actions="notify_organization_owners")
        self._use(10)
        self.assertAccepted(self._order())

    @data("offering", "slurm")
    def test_only_covered_organizations_are_refused(self, kind):
        group = structure_factories.OrganizationGroupFactory()
        policy = self._policy(kind, apply_to_all=False)
        policy.organization_groups.add(group)
        self._use(10)
        self.assertAccepted(self._order())

    @data("offering", "slurm")
    def test_covered_organization_is_refused(self, kind):
        group = structure_factories.OrganizationGroupFactory()
        self.customer.organization_groups.add(group)
        policy = self._policy(kind, apply_to_all=False)
        policy.organization_groups.add(group)
        self._use(10)
        self.assertRefused(self._order())

    @data("offering", "customer", "slurm")
    def test_order_without_a_plan_is_refused(self, kind):
        # A plan is required for a shared offering only.
        self.offering.shared = False
        self.offering.customer = self.customer
        self.offering.save()
        self.assertAccepted(self._order(with_plan=False))
        Order.objects.all().delete()
        Resource.objects.filter(name="new").delete()
        self._policy(kind)
        self._use(10)
        self.assertRefused(self._order(with_plan=False))

    @data("offering", "customer", "slurm")
    def test_refusal_gives_no_figures(self, kind):
        self._policy(kind)
        self._use(12345)
        response = self._order()
        self.assertRefused(response)
        text = re.sub(r"UUID: \w+", "", str(response.data))
        self.assertNotIn("12345", text)
        self.assertNotIn(" 9", text)

    @data("offering", "customer")
    def test_flag_left_from_the_last_period_does_not_refuse(self, kind):
        policy = self._policy(kind)
        self._use(5)
        type(policy).objects.update(has_fired=True)
        self.assertAccepted(self._order())

    @data("offering", "customer", "slurm")
    def test_existing_backend_resource_can_be_imported(self, kind):
        self._policy(kind)
        self._use(10)
        resource = Resource(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            limits={"cpu": 1},
            name="new",
        )
        resource.init_cost()
        resource.save()

    def test_offering_policy_refuses_other_projects_too(self):
        self._policy("offering")
        self._use(10)
        self.assertRefused(self._order(structure_factories.ProjectFactory()))

    def test_slurm_policy_lets_other_projects_order(self):
        self._policy("slurm")
        self._use(10)
        project = structure_factories.ProjectFactory(customer=self.customer)
        self.assertAccepted(self._order(project))

    def test_slurm_policy_ignores_terminated_resources(self):
        self._policy("slurm")
        self._use(10)
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save()
        self.assertAccepted(self._order())

    def test_slurm_policy_is_not_checked_by_its_fired_flag(self):
        policy = self._policy("slurm")
        self._use(5)
        type(policy).objects.update(has_fired=True)
        self.assertAccepted(self._order())

    def test_customer_policy_refuses_other_offerings_but_not_organizations(self):
        self._policy("customer")
        self._use(10)
        offering = marketplace_factories.OfferingFactory(
            type="Marketplace.Basic", state=OfferingStates.ACTIVE, shared=True
        )
        marketplace_factories.OfferingComponentFactory(
            offering=offering, type="cpu", billing_type=BillingTypes.LIMIT
        )
        plan = marketplace_factories.PlanFactory(offering=offering)
        self.assertRefused(self._order(offering=offering, plan=plan))
        self.assertAccepted(self._order(structure_factories.ProjectFactory()))

    @data("offering", "customer", "slurm")
    def test_existing_resource_can_still_change(self, kind):
        self._policy(kind)
        self._use(10)
        url = marketplace_factories.ResourceFactory.get_url(
            self.resource, "update_limits"
        )
        response = self.client.post(url, {"limits": {"cpu": 20}}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
