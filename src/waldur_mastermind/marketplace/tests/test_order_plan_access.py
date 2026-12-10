"""An order may move a resource only onto a plan its organization may use: one
that is not archived, and whose organization groups, if any, include one of
the organization's. A resource keeps the plan it already has."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, APITestCase

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.services import OrderActor, OrderCheckSkip
from waldur_mastermind.marketplace.tests import factories

# The checks a plan is held to, with everything else settled elsewhere.
PLAN_CHECKS = OrderCheckSkip.DECIDED_ELSEWHERE & ~(
    OrderCheckSkip.AVAILABILITY | OrderCheckSkip.OFFERING_ACCESS
)


class PlanAccessBase(APITestCase):
    def setUp(self):
        self.fixture = ProjectFixture()
        self.project = self.fixture.project
        for permission in (
            PermissionEnum.CREATE_ORDER,
            PermissionEnum.SWITCH_RESOURCE_PLAN,
        ):
            CustomerRole.OWNER.add_permission(permission)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE, shared=True
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def archived_plan(self):
        return factories.PlanFactory(offering=self.offering, archived=True)

    def plan_of_another_group(self):
        plan = factories.PlanFactory(offering=self.offering)
        plan.organization_groups.add(structure_factories.OrganizationGroupFactory())
        return plan


class CreateOrderPlanAccessTest(PlanAccessBase):
    def order(self, plan, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        return self.client.post(
            factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(self.project),
                "offering": factories.OfferingFactory.get_public_url(self.offering),
                "plan": factories.PlanFactory.get_public_url(plan),
                "attributes": {"name": "new-vm"},
            },
            format="json",
        )

    def test_an_archived_plan_is_refused(self):
        response = self.order(self.archived_plan())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("archived", str(response.data))
        self.assertFalse(models.Order.objects.exists())

    def test_a_plan_closed_to_the_organization_is_refused(self):
        response = self.order(self.plan_of_another_group())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("org group", str(response.data))

    def test_a_plan_of_the_organization_group_is_accepted(self):
        plan = self.plan_of_another_group()
        group = plan.organization_groups.get()
        self.project.customer.organization_groups.add(group)

        response = self.order(plan)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_staff_may_order_on_a_plan_closed_to_the_organization(self):
        response = self.order(self.plan_of_another_group(), user=self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class SwitchPlanAccessTest(PlanAccessBase):
    def setUp(self):
        super().setUp()
        self.resource = factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.OK,
        )

    def switch_plan(self, plan):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            factories.ResourceFactory.get_url(self.resource, "switch_plan"),
            {"plan": factories.PlanFactory.get_public_url(plan)},
        )

    def test_switching_onto_an_archived_plan_is_refused(self):
        response = self.switch_plan(self.archived_plan())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.Order.objects.filter(resource=self.resource).exists())

    def test_switching_onto_a_plan_closed_to_the_organization_is_refused(self):
        response = self.switch_plan(self.plan_of_another_group())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_switching_onto_an_open_plan_is_accepted(self):
        response = self.switch_plan(factories.PlanFactory(offering=self.offering))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class ResourceKeepsItsPlanTest(PlanAccessBase):
    """Orders that keep the resource's plan are not held to the plan's access,
    so a resource on a plan archived or closed since can still be changed."""

    def actor(self):
        request = Request(APIRequestFactory().post("/"))
        request.user = self.fixture.owner
        return OrderActor.from_request(request)

    def resource_on(self, plan):
        return factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=plan,
            state=ResourceStates.OK,
        )

    def test_a_resource_on_a_closed_plan_can_be_terminated_or_resized(self):
        for plan in (self.archived_plan(), self.plan_of_another_group()):
            for order_type in (OrderTypes.TERMINATE, OrderTypes.UPDATE):
                with self.subTest(archived=plan.archived, type=order_type):
                    resource = self.resource_on(plan)

                    order = orders_services.place_order(
                        project=self.project,
                        offering=self.offering,
                        resource=resource,
                        actor=self.actor(),
                        type=order_type,
                        plan=plan,
                        skip=PLAN_CHECKS,
                    )

                    self.assertIsNotNone(order.pk)
