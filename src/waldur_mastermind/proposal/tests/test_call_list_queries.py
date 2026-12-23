"""What a call shows of its offerings is loaded once per page of calls, however
many plans and components those offerings have."""

import datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import CallStates, RequestedOfferingStates
from waldur_mastermind.proposal.tests import factories


class CallListQueriesTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.call = factories.CallFactory(state=CallStates.ACTIVE)

    def add_offering(self):
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)
        for component_type in ("cpu", "ram", "gpu"):
            marketplace_factories.PlanComponentFactory(
                plan=plan,
                component=marketplace_factories.OfferingComponentFactory(
                    offering=offering, type=component_type
                ),
            )
        requested_offering = factories.RequestedOfferingFactory(
            call=self.call,
            offering=offering,
            plan=plan,
            state=RequestedOfferingStates.ACCEPTED,
        )
        models.CallResourceTemplate.objects.create(
            call=self.call,
            requested_offering=requested_offering,
            name=f"template-{requested_offering.pk}",
        )

    def count_queries(self, url):
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        return len(context)

    def assert_constant(self, url):
        self.add_offering()
        self.count_queries(url)  # Warms up what is cached per process.
        before = self.count_queries(url)
        for _ in range(4):
            self.add_offering()
        self.assertEqual(self.count_queries(url), before)

    def test_protected_calls(self):
        self.assert_constant(factories.CallFactory.get_protected_list_url())

    def test_public_calls(self):
        self.assert_constant(factories.CallFactory.get_public_list_url())

    def test_only_accepted_offerings_are_listed(self):
        self.add_offering()
        factories.RequestedOfferingFactory(
            call=self.call, state=RequestedOfferingStates.REQUESTED
        )
        response = self.client.get(factories.CallFactory.get_public_list_url())
        self.assertEqual(len(response.data[0]["offerings"]), 1)

    @freeze_time("2026-06-15")
    def test_rounds_are_open_then_scheduled_then_closed(self):
        now = timezone.now()
        day = datetime.timedelta(days=1)
        closed = factories.RoundFactory(
            call=self.call, start_time=now - 9 * day, cutoff_time=now - 5 * day
        )
        scheduled = factories.RoundFactory(
            call=self.call, start_time=now + 5 * day, cutoff_time=now + 9 * day
        )
        without_cutoff = factories.RoundFactory(
            call=self.call, start_time=now - day, cutoff_time=None
        )
        response = self.client.get(factories.CallFactory.get_public_list_url())
        call = response.data[0]
        self.assertEqual(
            [str(r["uuid"]).replace("-", "") for r in call["rounds"]],
            [r.uuid.hex for r in (without_cutoff, scheduled, closed)],
        )
        self.assertEqual(call["start_date"], closed.start_time)

    def add_component_rule(self, call, component_type="cpu"):
        return models.CallOfferingComponent.objects.create(
            requested_offering=factories.RequestedOfferingFactory(
                call=call, state=RequestedOfferingStates.ACCEPTED
            ),
            component_type=component_type,
        )

    def test_component_rules_are_loaded_once_per_page(self):
        url = factories.CallFactory.get_public_list_url()
        for _ in range(3):
            self.add_component_rule(factories.CallFactory(state=CallStates.ACTIVE))

        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url, {"field": ["uuid", "component_rules"]})

        self.assertEqual(len(response.data), 4)
        self.assertEqual(
            sorted(len(call["component_rules"]) for call in response.data), [0, 1, 1, 1]
        )
        queries = [
            q for q in context if 'FROM "proposal_callofferingcomponent"' in q["sql"]
        ]
        self.assertEqual(len(queries), 1)
        # The plans each rule's unit is read from, too: one query for the rules
        # and one for the offerings of the calls, however many calls there are.
        queries = [q for q in context if 'FROM "marketplace_plancomponent"' in q["sql"]]
        self.assertEqual(len(queries), 2)

    def test_locked_rules_are_looked_up_once_per_page(self):
        self.add_offering()
        locked = factories.RequestedOfferingFactory(call=self.call)
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.call), submitted_at=timezone.now()
        )
        for _ in range(2):
            factories.RequestedResourceFactory(
                proposal=proposal, requested_offering=locked
            )

        with CaptureQueriesContext(connection) as context:
            response = self.client.get(
                factories.RequestedOfferingFactory.get_list_url(self.call)
            )

        self.assertEqual(
            {str(o["uuid"]): o["rules_locked"] for o in response.data},
            {
                offering.uuid.hex: offering == locked
                for offering in self.call.requestedoffering_set.all()
            },
        )
        queries = [
            q for q in context if 'FROM "proposal_requestedresource"' in q["sql"]
        ]
        self.assertEqual(len(queries), 1)
