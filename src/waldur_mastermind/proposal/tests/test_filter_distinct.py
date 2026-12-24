"""The proposal lists without the DISTINCT their state filters used to add.

Which filters de-duplicate, codebase-wide, is checked by
waldur_core/core/tests/test_filter_distinct.py.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import CallStates, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures


class CallProviderFilterTest(test.APITestCase):
    """A call with two offerings of one provider is listed once on that
    provider's Calls tab, with a state filter and without."""

    def setUp(self):
        self.call = factories.CallFactory(state=CallStates.ACTIVE)
        first = factories.RequestedOfferingFactory(call=self.call)
        self.provider = present(first.offering.customer)
        factories.RequestedOfferingFactory(
            call=self.call,
            offering=marketplace_factories.OfferingFactory(customer=self.provider),
        )
        self.client.force_authenticate(structure_factories.UserFactory())

    def list_calls(self, **params):
        response = self.client.get(
            factories.CallFactory.get_public_list_url(),
            {"offerings_provider_uuid": self.provider.uuid.hex, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_listed_once_with_a_state_filter(self):
        response = self.list_calls(state=[CallStates.ACTIVE])
        self.assertEqual([c["uuid"] for c in response.data], [self.call.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_listed_once_without_one(self):
        response = self.list_calls()
        self.assertEqual([c["uuid"] for c in response.data], [self.call.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")


class ProposalStateFilterQueryTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save(update_fields=["state"])
        self.url = factories.ProposalFactory.get_list_url()
        self.client.force_authenticate(self.fixture.staff)

    def list_sql(self, params):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sql = [
            q["sql"]
            for q in captured.captured_queries
            if "proposal_proposal" in q["sql"]
        ]
        return response, sql

    def assert_lists(self, response, states):
        expected = {
            p.uuid.hex for p in models.Proposal.objects.filter(state__in=states)
        }
        self.assertEqual({p["uuid"] for p in response.data}, expected)
        self.assertEqual(response["X-Result-Count"], str(len(expected)))

    def test_state_filter_issues_no_distinct(self):
        # The default filter of My proposals.
        states = [
            ProposalStates.DRAFT,
            ProposalStates.SUBMITTED,
            ProposalStates.IN_REVIEW,
            ProposalStates.ACCEPTED,
        ]
        response, sql = self.list_sql({"state": states})
        self.assertTrue(sql)
        self.assertFalse([q for q in sql if "DISTINCT" in q.upper()])
        self.assert_lists(response, states)
        self.assertIn(self.proposal.uuid.hex, {p["uuid"] for p in response.data})

    def test_state_filter_still_excludes_other_states(self):
        response, _ = self.list_sql({"state": [ProposalStates.ACCEPTED]})
        self.assert_lists(response, [ProposalStates.ACCEPTED])
        self.assertNotIn(self.proposal.uuid.hex, {p["uuid"] for p in response.data})
