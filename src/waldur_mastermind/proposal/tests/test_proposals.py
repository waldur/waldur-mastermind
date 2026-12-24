import datetime
from unittest import mock

from ddt import data, ddt, unpack
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import DESCRIPTION_LENGTH
from waldur_core.core.tests.helpers import EXPANDING_DESCRIPTION, present
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.permissions.utils import has_user
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, tasks, utils
from waldur_mastermind.proposal.enums import (
    AllocationTimes,
    CallStates,
    ProposalStates,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.models import PROJECT_SUMMARY_LENGTH
from waldur_mastermind.proposal.tests import factories, fixtures

SVG_WITH_SCRIPT = (
    b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
)


@ddt
class ProposalGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        # Submitted: call reviewers do not read drafts
        self.fixture.proposal.state = ProposalStates.SUBMITTED
        self.fixture.proposal.save()
        self.url = factories.ProposalFactory.get_url(self.fixture.proposal)
        # The call's reviewer role is its pool; the review grants the proposal.
        factories.ReviewFactory(
            proposal=self.fixture.proposal, reviewer=self.fixture.reviewer_1
        )

    @data(
        "staff", "call_manager", "proposal_creator", "reviewer_1", "call_organizer_user"
    )
    def test_proposal_should_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(len(response.json()))

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_proposal_should_not_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_proposal_should_not_be_visible_if_user_is_not_connected_to_call(self):
        another_reviewer, another_proposals_url = (
            self.create_another_call_and_proposal()
        )

        user = another_reviewer
        self.client.force_authenticate(user)
        response = self.client.get(another_proposals_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def create_another_call_and_proposal(self):
        another_call = factories.CallFactory(
            manager=self.fixture.manager,
            state=CallStates.ACTIVE,
        )
        another_round = factories.RoundFactory(call=another_call)
        another_reviewer = structure_factories.UserFactory()
        another_call.add_user(another_reviewer, CallRole.REVIEWER)
        another_proposal = factories.ProposalFactory(
            round=another_round, state=ProposalStates.SUBMITTED
        )
        factories.ReviewFactory(proposal=another_proposal, reviewer=another_reviewer)
        another_proposals_url = factories.ProposalFactory.get_url(another_proposal)
        return another_reviewer, another_proposals_url


@ddt
class ProposalCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.url = factories.ProposalFactory.get_list_url()

    @data(
        "staff",
        "owner",
        "customer_support",
        "user",
        "call_manager",
    )
    def test_user_can_add_proposal(self, user):
        response = self.create_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        proposal = models.Proposal.objects.get(uuid=response.data["uuid"])
        self.assertTrue(
            models.Proposal.objects.filter(uuid=response.data["uuid"]).exists()
        )
        # Check if user has been added to proposal in MANAGER role
        self.assertTrue(
            has_user(proposal, getattr(self.fixture, user), ProposalRole.MANAGER)
        )

    def test_project_has_not_been_created_if_proposal_has_been_created(self):
        response = self.create_proposal("staff")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.Proposal.objects.filter(uuid=response.data["uuid"]).exists()
        )
        proposal = models.Proposal.objects.get(uuid=response.data["uuid"])
        self.assertFalse(proposal.project)

    @override_config(PROJECT_NAME_REGEX=r"^.{1,32}$")
    def test_proposal_name_exceeding_pattern_is_rejected(self):
        response = self.create_proposal("staff", name="x" * 33)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)

    @override_config(PROJECT_NAME_REGEX=r"^.{1,32}$")
    def test_proposal_name_matching_pattern_is_accepted(self):
        response = self.create_proposal("staff", name="x" * 32)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def move_round(self, start_offset_days, cutoff_offset_days):
        call_round = self.fixture.round
        call_round.start_time = timezone.now() + datetime.timedelta(
            days=start_offset_days
        )
        call_round.cutoff_time = timezone.now() + datetime.timedelta(
            days=cutoff_offset_days
        )
        call_round.save()

    def test_can_not_create_before_the_round_opens(self):
        """A proposal exists only while its round is open.

        This used to be allowed, on the reasoning that a draft could be
        prepared ahead of the round; the rule is now the same as for
        submission, so a proposal can never be created into a state it could
        not then be sent from.
        """
        self.move_round(start_offset_days=5, cutoff_offset_days=10)

        response = self.create_proposal("staff")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.Proposal.objects.filter(name="new").exists())

    def test_can_not_create_after_the_round_has_closed(self):
        self.move_round(start_offset_days=-10, cutoff_offset_days=-1)

        response = self.create_proposal("staff")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.Proposal.objects.filter(name="new").exists())

    def create_proposal(self, user, **kwargs):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "name": "new",
            "round_uuid": self.fixture.round.uuid.hex,
        }
        payload.update(kwargs)

        return self.client.post(self.url, payload)


class ProposalDescriptionLengthTest(test.APITestCase):
    """Oversized proposal descriptions must be rejected with 400, not blow up in the database.

    Create and update_project_details both write the column, so both are tried.
    """

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.url = factories.ProposalFactory.get_list_url()
        self.client.force_authenticate(self.fixture.staff)

    def create_proposal(self, description):
        return self.client.post(
            self.url,
            {
                "name": "new",
                "round_uuid": self.fixture.round.uuid.hex,
                "description": description,
            },
        )

    def update_project_details(self, description):
        url = factories.ProposalFactory.get_url(
            self.fixture.proposal, "update_project_details"
        )
        return self.client.post(url, {"name": "new", "description": description})

    def test_description_over_limit_is_rejected_on_update(self):
        response = self.update_project_details("a" * (DESCRIPTION_LENGTH + 904))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)

    def test_description_expanded_by_html_clean_is_rejected_on_update(self):
        response = self.update_project_details(EXPANDING_DESCRIPTION)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)
        self.assertIn("sanitisation", str(response.data["description"]))

    def test_description_within_limit_is_accepted_on_update(self):
        response = self.update_project_details("a" * DESCRIPTION_LENGTH)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(len(self.fixture.proposal.description), DESCRIPTION_LENGTH)

    def test_description_markup_is_stripped_on_update_as_on_create(self):
        markup = '<svg onload="alert(1)">Aims</svg><script>x()</script>'

        created = self.create_proposal(markup)
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        updated = self.update_project_details(markup)
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(self.fixture.proposal.description, created.data["description"])
        self.assertNotIn("<", self.fixture.proposal.description)
        self.assertNotIn("alert", self.fixture.proposal.description)

    def test_description_over_limit_is_rejected(self):
        response = self.create_proposal("a" * (DESCRIPTION_LENGTH + 904))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)

    def test_description_expanded_by_html_clean_is_rejected(self):
        self.assertLess(len(EXPANDING_DESCRIPTION), DESCRIPTION_LENGTH)

        response = self.create_proposal(EXPANDING_DESCRIPTION)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)
        self.assertIn("sanitisation", str(response.data["description"]))

    def test_description_within_limit_is_accepted(self):
        response = self.create_proposal("a" * DESCRIPTION_LENGTH)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        proposal = models.Proposal.objects.get(uuid=response.data["uuid"])
        self.assertEqual(len(proposal.description), DESCRIPTION_LENGTH)


class ProposalSummaryLengthTest(test.APITestCase):
    """The summary column is unbounded, so the limit the form shows is enforced by the serializers."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.client.force_authenticate(self.fixture.staff)

    def create_proposal(self, summary):
        return self.client.post(
            factories.ProposalFactory.get_list_url(),
            {
                "name": "new",
                "round_uuid": self.fixture.round.uuid.hex,
                "project_summary": summary,
            },
        )

    def update_project_details(self, summary):
        url = factories.ProposalFactory.get_url(
            self.fixture.proposal, "update_project_details"
        )
        return self.client.post(url, {"name": "new", "project_summary": summary})

    def test_summary_over_limit_is_rejected_on_create(self):
        response = self.create_proposal("a" * (PROJECT_SUMMARY_LENGTH + 1))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_summary", response.data)

    def test_summary_within_limit_is_accepted_on_create(self):
        response = self.create_proposal("a" * PROJECT_SUMMARY_LENGTH)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        proposal = models.Proposal.objects.get(uuid=response.data["uuid"])
        self.assertEqual(len(proposal.project_summary), PROJECT_SUMMARY_LENGTH)

    def test_summary_over_limit_is_rejected_on_update(self):
        response = self.update_project_details("a" * (PROJECT_SUMMARY_LENGTH + 1))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_summary", response.data)

    def test_summary_within_limit_is_accepted_on_update(self):
        response = self.update_project_details("a" * PROJECT_SUMMARY_LENGTH)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(
            len(self.fixture.proposal.project_summary), PROJECT_SUMMARY_LENGTH
        )

    def test_summary_omitted_on_update_keeps_the_stored_value(self):
        self.fixture.proposal.project_summary = "kept"
        self.fixture.proposal.save(update_fields=["project_summary"])

        url = factories.ProposalFactory.get_url(
            self.fixture.proposal, "update_project_details"
        )
        response = self.client.post(url, {"name": "new"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(self.fixture.proposal.project_summary, "kept")

    def _store_summary_over_limit(self):
        # Written past the limit before it existed: through the API, an
        # import, or a preset. Nothing trims it on upgrade.
        stored = "a" * (PROJECT_SUMMARY_LENGTH + 500)
        self.fixture.proposal.project_summary = stored
        self.fixture.proposal.save(update_fields=["project_summary"])
        return stored

    def test_stored_summary_over_limit_is_kept_when_sent_back_unchanged(self):
        stored = self._store_summary_over_limit()

        response = self.update_project_details(stored)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(self.fixture.proposal.project_summary, stored)

    def test_stored_summary_over_limit_with_crlf_is_kept_when_sent_back_with_lf(self):
        stored = ("a" * 100 + "\r\n") * 12
        self.fixture.proposal.project_summary = stored
        self.fixture.proposal.save(update_fields=["project_summary"])

        response = self.update_project_details(stored.replace("\r\n", "\n"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_limit_matches_the_form(self):
        self.assertEqual(PROJECT_SUMMARY_LENGTH, 1000)

    def test_stored_summary_over_limit_still_reads(self):
        stored = self._store_summary_over_limit()

        response = self.client.get(
            factories.ProposalFactory.get_url(self.fixture.proposal)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["project_summary"], stored)

    def test_applicant_is_held_to_the_limit_on_update(self):
        self.client.force_authenticate(self.fixture.proposal_creator)
        response = self.update_project_details("a" * (PROJECT_SUMMARY_LENGTH + 1))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_summary", response.data)

    def test_stored_summary_over_limit_is_refused_once_edited(self):
        stored = self._store_summary_over_limit()

        response = self.update_project_details(stored + "b")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_summary", response.data)

        self.fixture.proposal.refresh_from_db()
        self.assertEqual(self.fixture.proposal.project_summary, stored)


@ddt
class UpdateProposalProjectDetailsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.url = factories.ProposalFactory.get_url(
            self.proposal, "update_project_details"
        )

    @data(
        "staff",
        "proposal_creator",
    )
    def test_user_can_update_proposal(self, user):
        response = self.update_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_user_can_not_update_proposal(self, user):
        response = self.update_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def _upload_proposal_document(self, file=None):
        url = factories.ProposalFactory.get_url(self.proposal, action="attach_document")
        if file is None:
            file = SimpleUploadedFile("proposal.pdf", b"%PDF-1.4\n%%EOF\n")
        payload = {"file": file}
        return self.client.post(url, payload, format="multipart")

    @data("staff", "call_manager")
    def test_upload_documents(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self._upload_proposal_document()
        proposal = models.Proposal.objects.get(uuid=self.proposal.uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(proposal.proposaldocumentation_set.count(), 1)

    @data(
        ("diagram.svg", SVG_WITH_SCRIPT),
        # The type is sniffed from the content, so renaming the file is no help.
        ("diagram.png", SVG_WITH_SCRIPT),
        ("animation.gif", b"GIF89a\x01\x00\x01\x00\x80\x00\x00"),
    )
    @unpack
    def test_non_document_upload_is_rejected(self, name, content):
        self.client.force_authenticate(self.fixture.staff)
        response = self._upload_proposal_document(SimpleUploadedFile(name, content))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def _detach_proposal_document(self, doc_uuids):
        url = factories.ProposalFactory.get_url(
            self.proposal, action="detach_documents"
        )
        payload = {"documents": doc_uuids}
        return self.client.post(url, payload)

    @data("staff", "call_manager")
    def test_detach_documents(self, user):
        # First upload a document
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        self._upload_proposal_document()
        proposal = models.Proposal.objects.get(uuid=self.proposal.uuid)
        self.assertEqual(proposal.proposaldocumentation_set.count(), 1)

        # Then detach it
        doc = proposal.proposaldocumentation_set.first()
        assert doc is not None
        response = self._detach_proposal_document([str(doc.uuid)])
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        proposal.refresh_from_db()
        self.assertEqual(proposal.proposaldocumentation_set.count(), 0)

    @data("staff", "call_manager")
    def test_detach_nonexistent_document(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        # Try to detach a non-existent document - should succeed without error
        response = self._detach_proposal_document(
            ["00000000-0000-0000-0000-000000000000"]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data(
        "staff",
        "proposal_creator",
    )
    def test_user_can_not_update_not_draft_proposal(self, user):
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        response = self.update_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def update_proposal(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "name": "new",
        }
        response = self.client.post(self.url, payload)
        self.proposal.refresh_from_db()
        return response

    def test_update_project_details_ignores_duration_in_days(self):
        # Older clients still send the retired field; it is neither rejected
        # nor echoed back.
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.post(
            self.url, {"name": self.proposal.name, "duration_in_days": 99}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        proposal = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertNotIn("duration_in_days", proposal.data)

    def test_science_fields_can_be_set(self):
        astro = structure_factories.ScienceSubDomainFactory()
        plasma = structure_factories.ScienceSubDomainFactory(domain=astro.domain)
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.post(
            self.url,
            {
                "name": self.proposal.name,
                "science_fields": [
                    {"sub_domain": astro.uuid.hex, "share": 40},
                    {"sub_domain": plasma.uuid.hex, "share": 60},
                ],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        fields = self.client.get(factories.ProposalFactory.get_url(self.proposal)).data[
            "science_fields"
        ]
        self.assertEqual(
            [(f["sub_domain_name"], f["share"], f["is_primary"]) for f in fields],
            [(astro.name, 40, False), (plasma.name, 60, True)],
        )
        self.assertEqual(fields[0]["domain_uuid"], astro.domain.uuid.hex)

    def test_science_fields_can_be_cleared(self):
        factories.set_science_fields(
            self.proposal, (structure_factories.ScienceSubDomainFactory(), 100)
        )
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.post(
            self.url,
            {"name": self.proposal.name, "science_fields": []},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.proposal.science_fields.exists())

    def test_science_fields_are_kept_when_left_out(self):
        factories.set_science_fields(
            self.proposal, (structure_factories.ScienceSubDomainFactory(), 100)
        )
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.post(self.url, {"name": "Renamed"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.science_fields.count(), 1)


@ddt
class ProposalDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.url = factories.ProposalFactory.get_url(self.proposal)

    @data(
        "staff",
        "proposal_creator",
    )
    def test_user_can_delete(self, user):
        response = self.delete_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data(
        "owner",
        "customer_support",
    )
    def test_customer_user_can_not_delete(self, user):
        response = self.delete_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("user")
    def test_user_can_not_delete(self, user):
        response = self.delete_proposal(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def delete_proposal(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        return self.client.delete(self.url)


@ddt
class ActionTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.DRAFT
        self.proposal.save()
        # A proposal must have a project team to be submitted (in production the
        # creator is auto-added; the factory doesn't, so add them here).
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        # Tests in this class exercise the no-workflow submission path
        # (DRAFT -> SUBMITTED). Clear the auto-seeded allocation_decision
        # step so submit() doesn't transition the proposal into IN_REVIEW.
        models.CallWorkflowStep.objects.filter(call=self.proposal.round.call).delete()
        self.submit_url = factories.ProposalFactory.get_url(self.proposal, "submit")
        structure_factories.NotificationFactory(
            key="proposal.proposal_state_changed",
        )
        structure_factories.NotificationFactory(
            key="proposal.new_proposal_submitted",
        )
        structure_factories.NotificationFactory(
            key="proposal.proposal_decision_for_reviewer",
        )

    @mock.patch(
        "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
    )
    @data(
        "staff",
        "proposal_creator",
    )
    def test_user_can_submit_proposal(self, user, mock_notify):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.submit_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.proposal.refresh_from_db()
        self.assertTrue(self.proposal.state, ProposalStates.SUBMITTED)

        # Verify that notification task has been called
        mock_notify.assert_called_once()

    @override_settings(task_always_eager=True)
    @data("proposal_creator")
    def test_notifications_are_sent_after_submission(self, user):
        # Pinned to a call-managed deployment, which is what this test has
        # always meant by "proposal": 0258_derive_service_access_mode leaves a
        # database with no call-management feature flags — every fresh one,
        # test databases included — in marketplace mode, where the applicant's
        # mail says "access request" instead.
        self.enterContext(override_config(SERVICE_ACCESS_MODE="both"))
        user = getattr(self.fixture, user)
        call_manager = self.fixture.call_manager
        self.proposal.round.call.add_user(call_manager, CallRole.MANAGER)
        self.client.force_authenticate(user)
        self.client.post(self.submit_url)
        # Verify that notification email has been sent to proposal creator
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [user.email])
        # Verify notification content
        proposal_url = core_utils.format_homeport_link(
            "proposals/{proposal_uuid}/",
            proposal_uuid=self.proposal.uuid,
        )
        body = mail.outbox[0].body
        self.assertIn("Your proposal has been successfully submitted", body)
        self.assertIn(f"Dear {user.full_name}", body)
        self.assertIn(self.proposal.name, body)
        self.assertIn(f"Previous state: {ProposalStates.DRAFT}", body)
        self.assertIn(f"New state: {ProposalStates.SUBMITTED}", body)
        self.assertIn(f"View Proposal: {proposal_url}", body)

        # Verify that notification email has been sent to call manager
        self.assertEqual(mail.outbox[1].to, [call_manager.email])
        proposal_url = core_utils.format_homeport_link(
            "call-management/{customer_uuid}/proposals/{proposal_uuid}/",
            customer_uuid=self.proposal.round.call.manager.customer.uuid,
            proposal_uuid=self.proposal.uuid,
        )
        body = mail.outbox[1].body
        self.assertIn("A new proposal has been submitted to the call", body)
        self.assertIn(self.proposal.name, body)
        self.assertIn(proposal_url, body)
        self.assertIn(self.proposal.created_by.full_name, body)
        self.assertIn(self.proposal.round.name, body)
        self.assertIn(self.proposal.round.call.name, body)

    @data(
        "owner",
        "customer_support",
    )
    def test_user_can_not_submit_proposal(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.submit_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def move_round(self, start_offset_days, cutoff_offset_days):
        call_round = self.proposal.round
        call_round.start_time = timezone.now() + datetime.timedelta(
            days=start_offset_days
        )
        call_round.cutoff_time = timezone.now() + datetime.timedelta(
            days=cutoff_offset_days
        )
        call_round.save()

    def test_can_not_submit_after_the_round_has_closed(self):
        """The cutoff is a hard deadline, enforced when the proposal is sent.

        Before, this returned 200: the call managers were notified and the
        proposal entered review, only to be cancelled by the hourly sweeper.
        """
        self.move_round(start_offset_days=-10, cutoff_offset_days=-1)

        self.client.force_authenticate(self.fixture.proposal_creator)
        response = self.client.post(self.submit_url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

    def test_can_not_submit_before_the_round_opens(self):
        """A draft may be prepared ahead of the round, but not sent early."""
        self.move_round(start_offset_days=5, cutoff_offset_days=10)

        self.client.force_authenticate(self.fixture.proposal_creator)
        response = self.client.post(self.submit_url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

    def test_set_project_start_date_on_fixed_date_allocation(self):
        new_proposal = factories.ProposalFactory(
            round=self.fixture.round,
            state=ProposalStates.IN_REVIEW,
            project=None,
        )
        allocation_date = timezone.now() + datetime.timedelta(weeks=1)
        new_proposal.round.allocation_date = allocation_date
        new_proposal.round.save()
        # Allocation timing is a call-level policy on the allocation_decision
        # workflow step; the concrete date stays on the round.
        factories.CallWorkflowStepFactory(
            call=new_proposal.round.call,
            step="allocation_decision",
            allocation_time=AllocationTimes.FIXED_DATE,
        )

        utils.allocate_proposal(new_proposal, approved_by=self.fixture.staff)
        new_proposal.refresh_from_db()
        self.assertEqual(
            present(new_proposal.project).start_date, allocation_date.date()
        )

    def test_fixed_date_allocation_sets_project_start_date_as_a_date(self):
        # Regression: Project.start_date is a DateField but the round's
        # allocation_date is a DateTimeField. allocate_proposal must coerce it,
        # otherwise the in-memory project carries a datetime and downstream
        # date comparisons (the order-created notification handler) crash with
        # a datetime-vs-date TypeError.
        new_proposal = factories.ProposalFactory(
            round=self.fixture.round,
            state=ProposalStates.IN_REVIEW,
            project=None,
        )
        new_proposal.round.allocation_date = timezone.now() + datetime.timedelta(
            weeks=1
        )
        new_proposal.round.save()
        factories.CallWorkflowStepFactory(
            call=new_proposal.round.call,
            step="allocation_decision",
            allocation_time=AllocationTimes.FIXED_DATE,
        )

        utils.allocate_proposal(new_proposal)

        # Check the in-memory value (a reload would coerce it regardless).
        start_date = present(new_proposal.project).start_date
        self.assertIsInstance(start_date, datetime.date)
        self.assertNotIsInstance(start_date, datetime.datetime)


@ddt
class RequestedResourceGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.url = factories.RequestedResourceFactory.get_list_url(
            self.fixture.proposal
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_requested_resource_should_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(len(response.json()))

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_call_should_not_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@ddt
class RequestedResourceCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.requested_offering_accepted = self.fixture.requested_offering_accepted
        self.requested_offering = self.fixture.requested_offering
        self.url = factories.RequestedResourceFactory.get_list_url(self.proposal)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_add_resource_to_proposal(self, user):
        response = self.add_resource(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.RequestedResource.objects.filter(uuid=response.data["uuid"]).exists()
        )

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_user_can_not_add_resource_to_proposal(self, user):
        response = self.add_resource(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "staff",
    )
    def test_user_can_not_add_resource_to_not_draft_proposal(self, user):
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        response = self.add_resource(user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(
        "staff",
    )
    def test_user_can_not_add_if_requested_offering_is_not_accepted(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        payload = {
            "requested_offering": self.requested_offering.uuid.hex,
        }
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def add_resource(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {"requested_offering_uuid": self.requested_offering_accepted.uuid.hex}

        return self.client.post(self.url, payload)


@ddt
class RequestedResourceUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.requested_resource = self.fixture.requested_resource
        self.proposal = self.fixture.proposal
        self.url = factories.RequestedResourceFactory.get_url(
            self.proposal, self.requested_resource
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_update_requested_resource(self, user):
        response = self.update_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_user_can_not_update_requested_resource(self, user):
        response = self.update_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "staff",
    )
    def test_user_can_not_update_not_draft_requested_resource(self, user):
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        response = self.update_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def update_requested_resource(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "description": "description",
            "requested_offering_uuid": self.requested_resource.requested_offering.uuid.hex,
        }
        response = self.client.patch(self.url, payload)
        self.requested_resource.refresh_from_db()
        return response


@ddt
class RequestedResourceDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.requested_resource = self.fixture.requested_resource
        self.proposal = self.fixture.proposal
        self.url = factories.RequestedResourceFactory.get_url(
            self.proposal, self.requested_resource
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_delete_requested_resource(self, user):
        response = self.delete_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_user_can_not_delete_requested_resource(self, user):
        response = self.delete_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "staff",
    )
    def test_user_can_not_delete_not_draft_requested_resource(self, user):
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        response = self.delete_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @data(
        "owner",
        "customer_support",
    )
    def test_customer_user_can_not_delete_not_draft_requested_resource(self, user):
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        response = self.delete_requested_resource(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def delete_requested_resource(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        return self.client.delete(self.url)


@ddt
class TaskTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.DRAFT
        self.proposal.save()
        self.round = self.fixture.round

    def test_proposals_for_ended_rounds_should_be_cancelled(self):
        self.round.cutoff_time = timezone.now() + datetime.timedelta(days=1)
        self.round.save()
        tasks.proposals_for_ended_rounds_should_be_cancelled()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

        self.round.cutoff_time = timezone.now() - datetime.timedelta(days=1)
        self.round.save()
        tasks.proposals_for_ended_rounds_should_be_cancelled()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.CANCELED)

        from waldur_core.logging.models import Event

        self.assertTrue(Event.objects.filter(event_type="proposal_canceled").exists())

    @data(ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW)
    def test_submitted_proposals_survive_round_end(self, state):
        # Review normally happens after the cutoff, so a proposal that was sent
        # in time must not be swept up with the unsent drafts.
        self.proposal.state = state
        self.proposal.save()
        step_instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step="administrative_check",
            status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        review = factories.ReviewFactory(
            proposal=self.proposal, state=models.Review.States.IN_REVIEW
        )
        self.round.cutoff_time = timezone.now() - datetime.timedelta(days=1)
        self.round.save()

        with mock.patch.object(
            tasks.notify_proposal_creator_about_cancelled_proposal, "apply_async"
        ) as notify:
            tasks.proposals_for_ended_rounds_should_be_cancelled()

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, state)
        step_instance.refresh_from_db()
        self.assertEqual(step_instance.status, WorkflowStepInstanceStatuses.ACTIVE)
        review.refresh_from_db()
        self.assertEqual(review.state, models.Review.States.IN_REVIEW)
        notified = {call.kwargs["args"][0] for call in notify.call_args_list}
        self.assertNotIn(self.proposal.uuid, notified)

    @override_settings(task_always_eager=True)
    def test_notifications_for_cancelled_proposals(self):
        structure_factories.NotificationFactory(
            key="proposal.proposal_cancelled",
        )
        self.round.cutoff_time = timezone.now() - datetime.timedelta(days=1)
        self.round.save()
        tasks.proposals_for_ended_rounds_should_be_cancelled()
        self.proposal.refresh_from_db()

        # The fixture's round also holds a submitted proposal; only the draft's
        # creator is told about a cancellation.
        self.assertEqual(
            [email.to for email in mail.outbox], [[self.proposal.created_by.email]]
        )
        self.fixture.proposal_submitted.refresh_from_db()
        self.assertEqual(
            self.fixture.proposal_submitted.state, ProposalStates.SUBMITTED
        )

        # Find the email for self.proposal and verify its content
        proposal_email = None
        for email in mail.outbox:
            if email.to == [self.proposal.created_by.email]:
                proposal_email = email
                break

        self.assertIsNotNone(proposal_email, "Email for self.proposal not found")
        assert proposal_email is not None
        body = proposal_email.body
        self.assertIn(
            f'Your proposal "{self.proposal.name}" in call "{self.proposal.round.call.name}" has been canceled',
            body,
        )
        self.assertIn("Cancellation details:", body)
