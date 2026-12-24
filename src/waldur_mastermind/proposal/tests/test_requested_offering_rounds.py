import datetime
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.fixtures import ProposalRole
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import call_transfer, models, utils
from waldur_mastermind.proposal.enums import ProposalStates, RequestedOfferingStates
from waldur_mastermind.proposal.tests import factories, fixtures


class RoundsTestMixin:
    """A call with an open round and a later one, an accepted offering and
    a draft proposal in the open round."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.round_a = self.fixture.round
        now = timezone.now()
        self.round_b = factories.RoundFactory(
            call=self.call,
            start_time=now + datetime.timedelta(days=20),
            cutoff_time=now + datetime.timedelta(days=30),
        )
        self.requested_offering = factories.RequestedOfferingFactory(
            call=self.call,
            offering=self.fixture.offering,
            state=RequestedOfferingStates.ACCEPTED,
        )
        self.proposal = self.fixture.proposal
        self.proposal.requestedresource_set.all().delete()

    def rounds_url(self, requested_offering):
        return (
            factories.RequestedOfferingFactory.get_url(self.call, requested_offering)
            + "rounds/"
        )


class SetRoundsTest(RoundsTestMixin, test.APITestCase):
    def test_existing_offering_is_open_to_every_round(self):
        self.assertTrue(self.requested_offering.is_open_to_round(self.round_a))
        self.assertTrue(self.requested_offering.is_open_to_round(self.round_b))

    def test_call_manager_limits_an_accepted_offering_to_some_rounds(self):
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.post(
            self.rounds_url(self.requested_offering),
            {"rounds": [self.round_b.uuid.hex]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.json()["rounds"], [self.round_b.uuid.hex])
        self.assertFalse(self.requested_offering.is_open_to_round(self.round_a))
        self.assertTrue(self.requested_offering.is_open_to_round(self.round_b))

    def test_an_empty_list_opens_the_offering_to_every_round(self):
        self.requested_offering.rounds.set([self.round_b])
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.post(
            self.rounds_url(self.requested_offering), {"rounds": []}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.requested_offering.rounds.exists())

    def test_a_round_of_another_call_is_refused(self):
        other_round = factories.RoundFactory()
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.post(
            self.rounds_url(self.requested_offering),
            {"rounds": [other_round.uuid.hex]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rounds", response.data)
        self.assertFalse(self.requested_offering.rounds.exists())

    def test_an_applicant_cannot_set_the_rounds(self):
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.post(
            self.rounds_url(self.requested_offering),
            {"rounds": [self.round_b.uuid.hex]},
            format="json",
        )

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(self.requested_offering.rounds.exists())

    def test_rounds_are_set_when_the_offering_is_added(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            factories.RequestedOfferingFactory.get_list_url(self.call),
            {
                "offering": marketplace_factories.OfferingFactory.get_public_url(
                    self.fixture.offering
                ),
                "rounds": [self.round_a.uuid.hex],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = models.RequestedOffering.objects.get(uuid=response.data["uuid"])
        self.assertEqual(list(created.rounds.all()), [self.round_a])

    def test_rounds_are_listed_on_the_call_offerings(self):
        self.requested_offering.rounds.set([self.round_b])
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.get(
            factories.RequestedOfferingFactory.get_list_url(self.call)
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(
            r for r in response.json() if r["uuid"] == self.requested_offering.uuid.hex
        )
        self.assertEqual(row["rounds"], [self.round_b.uuid.hex])


class PublicCallRoundFilterTest(RoundsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.everywhere = factories.RequestedOfferingFactory(
            call=self.call, state=RequestedOfferingStates.ACCEPTED
        )
        self.requested_offering.rounds.set([self.round_b])
        self.url = factories.CallFactory.get_public_url(self.call)

    def offering_uuids(self, params=None):
        response = self.client.get(self.url, params or {})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {o["uuid"] for o in response.data["offerings"]}

    def test_without_a_round_every_offering_is_listed(self):
        self.assertTrue(
            {self.requested_offering.uuid.hex, self.everywhere.uuid.hex}
            <= self.offering_uuids()
        )

    def test_an_offering_of_another_round_is_left_out(self):
        uuids = self.offering_uuids({"round_uuid": self.round_a.uuid.hex})

        self.assertIn(self.everywhere.uuid.hex, uuids)
        self.assertNotIn(self.requested_offering.uuid.hex, uuids)

    def test_an_offering_of_the_round_is_listed(self):
        uuids = self.offering_uuids({"round_uuid": self.round_b.uuid.hex})

        self.assertIn(self.everywhere.uuid.hex, uuids)
        self.assertIn(self.requested_offering.uuid.hex, uuids)

    def test_resource_templates_follow_their_offering(self):
        template = factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.requested_offering
        )

        response = self.client.get(self.url, {"round_uuid": self.round_a.uuid.hex})
        self.assertNotIn(
            template.uuid.hex, {t["uuid"] for t in response.data["resource_templates"]}
        )
        response = self.client.get(self.url, {"round_uuid": self.round_b.uuid.hex})
        self.assertIn(
            template.uuid.hex, {t["uuid"] for t in response.data["resource_templates"]}
        )

    def test_an_invalid_round_uuid_is_refused(self):
        response = self.client.get(self.url, {"round_uuid": "not-a-uuid"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class RequestCreationTest(RoundsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.url = factories.RequestedResourceFactory.get_list_url(self.proposal)
        self.client.force_authenticate(self.fixture.proposal_creator)

    def request(self, requested_offering):
        return self.client.post(
            self.url,
            {"requested_offering_uuid": requested_offering.uuid.hex},
            format="json",
        )

    def test_an_offering_open_to_every_round_can_be_requested(self):
        response = self.request(self.requested_offering)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_an_offering_of_the_proposal_round_can_be_requested(self):
        self.requested_offering.rounds.set([self.round_a, self.round_b])

        response = self.request(self.requested_offering)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_an_offering_of_another_round_is_refused(self):
        self.requested_offering.rounds.set([self.round_b])

        response = self.request(self.requested_offering)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = str(response.data["requested_offering_uuid"])
        self.assertIn(self.fixture.offering.name, message)
        self.assertIn(self.round_a.name, message)
        self.assertFalse(self.proposal.requestedresource_set.exists())

    def test_a_template_of_an_offering_of_another_round_is_refused(self):
        template = factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.requested_offering
        )
        self.requested_offering.rounds.set([self.round_b])

        response = self.client.post(
            self.url,
            {"call_resource_template_uuid": template.uuid.hex},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("call_resource_template_uuid", response.data)


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_call_managers_about_new_proposal_submission.delay"
)
class SubmitTest(RoundsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.proposal.state = ProposalStates.DRAFT
        self.proposal.save()
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        models.CallWorkflowStep.objects.filter(call=self.call).delete()
        factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.requested_offering,
            resource=None,
        )
        self.url = factories.ProposalFactory.get_url(self.proposal, "submit")
        self.client.force_authenticate(self.fixture.staff)

    def test_a_request_open_to_the_round_is_submitted(self, *mocks):
        self.requested_offering.rounds.set([self.round_a])

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_request_limited_to_another_round_since_is_refused(self, *mocks):
        self.requested_offering.rounds.set([self.round_b])

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(self.fixture.offering.name, str(response.data))
        self.assertIn(self.round_a.name, str(response.data))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)
        can_submit, reason = self.proposal.can_submit()
        self.assertFalse(can_submit)
        self.assertIn(self.fixture.offering.name, str(reason))


class OpenForProposalsTest(RoundsTestMixin, test.APITestCase):
    def open_offerings(self):
        return models.RequestedOffering.objects.open_for_proposals()

    def test_an_offering_of_the_open_round_is_open(self):
        self.requested_offering.rounds.set([self.round_a])

        self.assertIn(self.requested_offering, self.open_offerings())

    def test_an_offering_of_a_later_round_only_is_not_open(self):
        self.requested_offering.rounds.set([self.round_b])

        self.assertNotIn(self.requested_offering, self.open_offerings())

    def test_an_offering_of_every_round_is_open(self):
        self.assertIn(self.requested_offering, self.open_offerings())

    def test_open_to_round(self):
        self.requested_offering.rounds.set([self.round_b])
        queryset = models.RequestedOffering.objects.filter(call=self.call)

        self.assertNotIn(self.requested_offering, queryset.open_to_round(self.round_a))
        self.assertIn(self.requested_offering, queryset.open_to_round(self.round_b))


class TransferTest(RoundsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.requested_offering.rounds.set([self.round_b])

    def exported_entry(self, document):
        return next(
            entry
            for entry in document["requested_offerings"]
            if entry["offering"]["name"] == self.fixture.offering.name
            and entry["rounds"]
        )

    def test_export_names_the_rounds(self):
        document, _ = call_transfer.export_call(self.call)

        self.assertEqual(self.exported_entry(document)["rounds"], [self.round_b.name])

    def test_import_limits_the_offering_to_the_rounds_of_those_names(self):
        document, _ = call_transfer.export_call(self.call)

        call, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.staff
        )

        limited = [ro for ro in call.requestedoffering_set.all() if ro.rounds.exists()]
        self.assertEqual(len(limited), 1)
        (imported_round,) = limited[0].rounds.all()
        self.assertEqual(imported_round.call, call)
        self.assertEqual(imported_round.name, self.round_b.name)

    def test_a_round_the_call_does_not_have_is_left_out_with_a_warning(self):
        document, _ = call_transfer.export_call(self.call)

        call, _, warnings = call_transfer.import_call(
            document,
            self.call.manager,
            self.fixture.staff,
            sections={"rounds": False},
        )

        self.assertFalse(
            models.RequestedOffering.rounds.through.objects.filter(
                requestedoffering__call=call
            ).exists()
        )
        self.assertTrue(any(self.round_b.name in w for w in warnings), warnings)
        self.assertTrue(any("open to every round" in w for w in warnings), warnings)


class DuplicateTest(RoundsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.requested_offering.rounds.set([self.round_b])

    def limited_rounds(self, call):
        return [
            (ro.offering_id, [r.name for r in ro.rounds.all()])
            for ro in call.requestedoffering_set.all()
            if ro.rounds.exists()
        ]

    def test_copy_keeps_the_offering_to_the_copied_rounds(self):
        copy = utils.duplicate_call(self.call, "Copy", self.fixture.staff)

        ((offering_id, names),) = self.limited_rounds(copy)
        self.assertEqual(offering_id, self.fixture.offering.id)
        self.assertEqual(names, [self.round_b.name])
        self.assertTrue(
            models.Round.objects.filter(
                call=copy, requested_offerings__offering=self.fixture.offering
            ).exists()
        )

    def test_copy_without_rounds_opens_the_offering_to_every_round(self):
        copy = utils.duplicate_call(
            self.call, "Copy", self.fixture.staff, {"copy_rounds": False}
        )

        self.assertEqual(self.limited_rounds(copy), [])


class ProviderReadsRoundsTest(RoundsTestMixin, test.APITestCase):
    """The provider's list says which rounds its offering is open to."""

    def list(self, **query):
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.get(
            factories.RequestedOfferingFactory.get_provider_list_url(),
            {"call_uuid": self.call.uuid.hex, **query},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.json()

    def row(self):
        rows = [
            row
            for row in self.list(offering_uuid=self.fixture.offering.uuid.hex)
            if row["uuid"] == self.requested_offering.uuid.hex
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_an_unrestricted_offering_lists_no_rounds(self):
        self.assertEqual(self.row()["rounds"], [])

    def test_a_restricted_offering_names_its_rounds(self):
        self.requested_offering.rounds.set([self.round_b])

        (round_,) = self.row()["rounds"]

        self.assertEqual(round_["uuid"], self.round_b.uuid.hex)
        self.assertEqual(round_["name"], self.round_b.name)
        self.assertIn("cutoff_time", round_)

    def test_rounds_are_listed_in_the_order_they_start(self):
        # Created last, so newest-first would list it before round_b.
        round_c = factories.RoundFactory(
            call=self.call,
            start_time=present(self.round_b.cutoff_time) + datetime.timedelta(days=5),
            cutoff_time=present(self.round_b.cutoff_time) + datetime.timedelta(days=10),
        )
        self.requested_offering.rounds.set([round_c, self.round_b])

        names = [round_["name"] for round_ in self.row()["rounds"]]

        self.assertEqual(names, [self.round_b.name, round_c.name])

    def test_rounds_of_every_row_are_read_in_one_query(self):
        for _ in range(3):
            factories.RequestedOfferingFactory(
                call=self.call,
                offering=marketplace_factories.OfferingFactory(
                    customer=self.fixture.offering.customer
                ),
                state=RequestedOfferingStates.ACCEPTED,
            ).rounds.set([self.round_a, self.round_b])

        with CaptureQueriesContext(connection) as queries:
            rows = self.list()

        self.assertGreater(len(rows), 3)
        reads = [
            query
            for query in queries.captured_queries
            if "proposal_requestedoffering_rounds" in query["sql"]
        ]
        self.assertEqual(len(reads), 1)

    def test_more_rows_cost_no_more_queries(self):
        def add_row():
            requested = factories.RequestedOfferingFactory(
                call=self.call,
                offering=marketplace_factories.OfferingFactory(
                    customer=self.fixture.offering.customer
                ),
                state=RequestedOfferingStates.ACCEPTED,
            )
            requested.rounds.set([self.round_b])
            rule = models.CallOfferingComponent.objects.create(
                requested_offering=requested, component_type="cpu"
            )
            models.CallResourcePool.objects.create(
                offering_component=rule, offered_total=100
            )
            models.CallResourcePool.objects.create(
                offering_component=rule, round=self.round_b, offered_total=50
            )

        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                rows = self.list()
            return len(rows), len(queries)

        add_row()
        # The first request also sets up the user's roles and settings.
        self.list()
        few_rows, few_queries = count_queries()
        for _ in range(3):
            add_row()
        many_rows, many_queries = count_queries()

        self.assertEqual(many_rows, few_rows + 3)
        self.assertEqual(many_queries, few_queries)
