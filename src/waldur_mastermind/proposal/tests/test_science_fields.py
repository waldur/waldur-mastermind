"""A proposal's science fields: several sub-domains, each with a share
(waldur/waldur-mastermind#1449)."""

from unittest import mock

from ddt import data, ddt
from django.test import SimpleTestCase
from rest_framework import status, test

from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, proposal_pdf, science_fields
from waldur_mastermind.proposal.enums import ProposalFieldStates
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_change_requests import ChangeRequestBase
from waldur_mastermind.proposal.tests.test_exports import BaseExportTest, read_csv


def entry(sub_domain, share):
    return {"sub_domain": sub_domain.uuid.hex, "share": share}


@ddt
class SavingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.url = factories.ProposalFactory.get_url(
            self.proposal, "update_project_details"
        )
        self.domain = structure_factories.ScienceDomainFactory()

    def sub_domain(self):
        return structure_factories.ScienceSubDomainFactory(domain=self.domain)

    def save(self, fields):
        self.client.force_authenticate(self.fixture.proposal_creator)
        return self.client.post(
            self.url,
            {"name": self.proposal.name, "science_fields": fields},
            format="json",
        )

    def test_a_draft_may_total_less_than_100(self):
        response = self.save([entry(self.sub_domain(), 60)])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [row.share for row in science_fields.rows(self.proposal)], [60]
        )

    def test_shares_over_100_are_refused(self):
        response = self.save(
            [entry(self.sub_domain(), 60), entry(self.sub_domain(), 50)]
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("total 110%", str(response.data))
        self.assertFalse(self.proposal.science_fields.exists())

    def test_a_sub_domain_is_listed_once(self):
        sub_domain = self.sub_domain()

        response = self.save([entry(sub_domain, 50), entry(sub_domain, 50)])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("more than once", str(response.data))

    def test_at_most_20_fields(self):
        response = self.save(
            [entry(self.sub_domain(), 1) for _ in range(science_fields.MAX_FIELDS + 1)]
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("at most 20", str(response.data))

    def test_20_fields_are_accepted(self):
        response = self.save(
            [entry(self.sub_domain(), 5) for _ in range(science_fields.MAX_FIELDS)]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.science_fields.count(), 20)

    @data(0, 101, 12.5, "half")
    def test_a_share_is_a_whole_percentage(self, share):
        response = self.save([entry(self.sub_domain(), share)])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_order_given_is_kept(self):
        first, second, third = self.sub_domain(), self.sub_domain(), self.sub_domain()

        self.save([entry(third, 20), entry(first, 30), entry(second, 50)])

        self.assertEqual(
            [row.sub_domain for row in science_fields.rows(self.proposal)],
            [third, first, second],
        )

    def test_creating_a_proposal_with_fields(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.post(
            factories.ProposalFactory.get_list_url(),
            {
                "name": "With fields",
                "round_uuid": self.fixture.round.uuid.hex,
                "science_fields": [entry(self.sub_domain(), 100)],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(response.data["science_fields"]), 1)
        self.assertTrue(response.data["science_fields"][0]["is_primary"])


class PrimaryTest(test.APITestCase):
    def setUp(self):
        self.proposal = factories.ProposalFactory()
        self.a, self.b, self.c = (
            structure_factories.ScienceSubDomainFactory() for _ in range(3)
        )

    def test_none_without_fields(self):
        self.assertIsNone(science_fields.primary(self.proposal))
        self.assertIsNone(science_fields.primary_sub_domain(self.proposal))

    def test_the_largest_share(self):
        factories.set_science_fields(
            self.proposal, (self.a, 20), (self.b, 50), (self.c, 30)
        )

        self.assertEqual(science_fields.primary_sub_domain(self.proposal), self.b)

    def test_the_first_listed_on_a_tie(self):
        factories.set_science_fields(
            self.proposal, (self.c, 40), (self.a, 40), (self.b, 20)
        )

        self.assertEqual(science_fields.primary_sub_domain(self.proposal), self.c)

    def test_described_in_order(self):
        factories.set_science_fields(self.proposal, (self.a, 60), (self.b, 40))

        self.assertEqual(
            science_fields.describe(self.proposal),
            f"{self.a.name} 60%; {self.b.name} 40%",
        )


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class SubmitVerdictTest(test.APITestCase):
    """The form is told, through ``can_submit``, what the submit action will
    refuse."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.call = self.proposal.round.call
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        models.CallWorkflowStep.objects.filter(call=self.call).delete()
        self.client.force_authenticate(self.fixture.staff)
        factories.set_science_fields(
            self.proposal, (structure_factories.ScienceSubDomainFactory(), 60)
        )

    def configure(self, state):
        models.CallProposalFieldConfig.objects.filter(call=self.call).update(
            field_science_fields=state
        )
        self.call.refresh_from_db()

    def verdicts(self):
        detail = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        listed = self.client.get(
            factories.ProposalFactory.get_list_url(),
            {"round_uuid": self.proposal.round.uuid.hex},
        )
        row = next(r for r in listed.data if r["uuid"] == self.proposal.uuid.hex)
        return detail.data["can_submit"], row["can_submit"]

    def test_a_total_short_of_100_is_reported_and_refused(self, _notify):
        message = "The shares of the science fields total 60%; they must total 100%."

        detail, listed = self.verdicts()
        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "submit")
        )

        self.assertEqual(
            detail,
            {
                "can_submit": False,
                "error": message,
                "code": None,
                "unanswered_questions": None,
            },
        )
        self.assertEqual(listed, detail)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(message, str(response.data))

    def test_hidden_fields_are_not_checked(self, _notify):
        self.configure(ProposalFieldStates.HIDDEN)

        detail, listed = self.verdicts()

        self.assertEqual(
            detail,
            {
                "can_submit": True,
                "error": None,
                "code": None,
                "unanswered_questions": None,
            },
        )
        self.assertEqual(listed, detail)


class SubmittedFieldsTest(ChangeRequestBase):
    def setUp(self):
        super().setUp()
        self.astro = structure_factories.ScienceSubDomainFactory()
        self.plasma = structure_factories.ScienceSubDomainFactory()
        factories.set_science_fields(self.proposal, (self.astro, 70), (self.plasma, 30))

    def test_sending_the_same_fields_back_is_no_change(self):
        response = self.update_details(
            science_fields=[entry(self.astro, 70), entry(self.plasma, 30)]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_other_fields_are_refused_while_locked(self):
        response = self.update_details(
            science_fields=[entry(self.astro, 30), entry(self.plasma, 70)]
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("science_fields", response.data)

    def test_unlocked_fields_can_change_and_must_total_100_to_submit(self):
        response = self.request_changes(parts=["field:science_fields"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.update_details(science_fields=[entry(self.plasma, 60)])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.submit_changes()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("total 60%", str(response.data))
        verdict = self.client.get(
            factories.ProposalFactory.get_url(self.proposal)
        ).data["can_submit"]
        self.assertFalse(verdict["can_submit"])
        self.assertIn("total 60%", verdict["error"])

        response = self.update_details(
            science_fields=[entry(self.plasma, 60), entry(self.astro, 40)]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.submit_changes()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class FilterTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.physics = structure_factories.ScienceDomainFactory()
        self.astro = structure_factories.ScienceSubDomainFactory(domain=self.physics)
        self.plasma = structure_factories.ScienceSubDomainFactory(domain=self.physics)
        self.materials = structure_factories.ScienceSubDomainFactory()
        self.proposal = self.fixture.proposal
        # Physics is the minor field, named twice.
        factories.set_science_fields(
            self.proposal, (self.materials, 60), (self.astro, 20), (self.plasma, 20)
        )
        self.other = factories.ProposalFactory(round=self.fixture.round)
        factories.set_science_fields(self.other, (self.materials, 100))

    def list(self, **query):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(factories.ProposalFactory.get_list_url(), query)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [row["uuid"] for row in response.data]

    def test_a_domain_matches_any_field_once(self):
        self.assertEqual(
            self.list(science_domain_uuid=self.physics.uuid.hex),
            [self.proposal.uuid.hex],
        )

    def test_a_sub_domain_matches_any_field(self):
        self.assertEqual(
            self.list(science_sub_domain_uuid=self.plasma.uuid.hex),
            [self.proposal.uuid.hex],
        )
        self.assertCountEqual(
            self.list(science_sub_domain_uuid=self.materials.uuid.hex),
            [self.proposal.uuid.hex, self.other.uuid.hex],
        )


class ExportTest(BaseExportTest):
    def test_the_primary_and_every_field_are_exported(self):
        astro = structure_factories.ScienceSubDomainFactory(name="Astrophysics")
        plasma = structure_factories.ScienceSubDomainFactory(name="Plasma physics")
        factories.set_science_fields(self.proposal, (astro, 40), (plasma, 60))

        header, *body = read_csv(self.get("staff", "export-proposals"))

        row = next(row for row in body if row[0] == "ROUND-001")
        self.assertEqual(
            row[header.index("Primary science sub-domain")], "Plasma physics"
        )
        self.assertEqual(
            row[header.index("Science fields")], "Astrophysics 40%; Plasma physics 60%"
        )


class PdfTest(SimpleTestCase):
    def test_every_field_is_printed_with_the_primary_marked(self):
        line = proposal_pdf._science_fields(
            {
                "science_fields": [
                    {
                        "domain_name": "Physics",
                        "sub_domain_name": "Astrophysics",
                        "share": 40,
                        "is_primary": False,
                    },
                    {
                        "domain_name": "Chemistry",
                        "sub_domain_name": "Materials",
                        "share": 60,
                        "is_primary": True,
                    },
                ]
            }
        )

        self.assertEqual(
            line, "Physics › Astrophysics 40%; Chemistry › Materials 60% (primary)"
        )
        self.assertEqual(proposal_pdf._science_fields({}), "")
