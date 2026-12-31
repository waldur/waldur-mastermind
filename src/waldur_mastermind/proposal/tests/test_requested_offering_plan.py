from ddt import data, ddt
from rest_framework import status, test

from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.enums import RequestedOfferingStates
from waldur_mastermind.proposal.tests import factories, fixtures


@ddt
class RequestedOfferingPlanTest(test.APITestCase):
    """A call takes an offering in on one of the offering's own plans."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.requested_offering = factories.RequestedOfferingFactory(
            call=self.fixture.call, state=RequestedOfferingStates.REQUESTED
        )
        self.offering = self.requested_offering.offering
        self.url = factories.RequestedOfferingFactory.get_url(
            self.fixture.call, self.requested_offering
        )
        self.client.force_authenticate(self.fixture.staff)

    def _payload(self, plan, offering=None):
        return {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                offering or self.offering
            ),
            "plan": marketplace_factories.PlanFactory.get_url(plan),
            "attributes": {},
        }

    @data("patch", "put")
    def test_plan_of_another_offering_is_refused(self, method):
        plan = self.requested_offering.plan
        response = getattr(self.client, method)(
            self.url, self._payload(marketplace_factories.PlanFactory()), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.data), {"plan"})
        self.requested_offering.refresh_from_db()
        self.assertEqual(self.requested_offering.plan, plan)

    @data("patch", "put")
    def test_another_plan_of_the_offering_is_accepted(self, method):
        plan = marketplace_factories.PlanFactory(offering=self.offering)
        response = getattr(self.client, method)(
            self.url, self._payload(plan), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.requested_offering.refresh_from_db()
        self.assertEqual(self.requested_offering.plan, plan)

    def test_plan_already_there_does_not_block_other_changes(self):
        self.requested_offering.plan = marketplace_factories.PlanFactory()
        self.requested_offering.save()
        payload = self._payload(self.requested_offering.plan)
        response = self.client.patch(
            self.url, {**payload, "description": "New"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_adding_an_offering_on_a_plan_of_another_is_refused(self):
        offering = marketplace_factories.OfferingFactory(
            shared=True, state=OfferingStates.ACTIVE
        )
        url = factories.RequestedOfferingFactory.get_list_url(self.fixture.call)
        response = self.client.post(
            url,
            self._payload(marketplace_factories.PlanFactory(), offering),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.data), {"plan"})
        plan = marketplace_factories.PlanFactory(offering=offering)
        response = self.client.post(url, self._payload(plan, offering), format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
