"""Questions a call offering asks of each resource request.

A call offering may name a request checklist (``RequestedOffering.
request_checklist``). Each request on it keeps its own answers -- a completion
scoped to the request -- created with the request, or on first read for a
request made before. They are read by whoever reads the request, written by
whoever may change the requests, required before submission, and shown in the
proposal PDF and the call's Excel export.
"""

import io
from unittest import mock

import openpyxl
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import (
    AutofillSources,
    ChecklistTypes,
    QuestionTypes,
)
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import present, streamed_content
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import (
    call_transfer,
    models,
    proposal_pdf,
    request_checklists,
    utils,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    ProposalStates,
    RequestedOfferingStates,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_provider_scope import (
    TwoProviderProposalBase,
)


def request_form(name="Partition details"):
    checklist = checklist_factories.ChecklistFactory(
        checklist_type=ChecklistTypes.RESOURCE_REQUEST, name=name
    )
    node_hours = checklist_factories.QuestionFactory(
        checklist=checklist,
        description="Expected node hours",
        question_type=QuestionTypes.TEXT_INPUT,
        required=True,
        order=1,
    )
    profile = checklist_factories.QuestionFactory(
        checklist=checklist,
        description="Job profile",
        question_type=QuestionTypes.SINGLE_SELECT,
        required=False,
        order=2,
    )
    many_small = checklist_factories.QuestionOptionFactory(
        question=profile, label="Many small jobs"
    )
    return checklist, node_hours, profile, many_small


def completions_of(requested_resource):
    return checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(models.RequestedResource),
        scope_object_id=requested_resource.pk,
    )


def request_url(proposal, requested_resource, action):
    return (
        factories.RequestedResourceFactory.get_url(proposal, requested_resource)
        + action
        + "/"
    )


class RequestChecklistBase(test.APITestCase):
    def setUp(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.proposal = self.fixture.proposal
        self.applicant = fixtures.author_as_manager(self.proposal)
        self.checklist, self.node_hours, self.profile, self.many_small = request_form()
        self.requested_offering = self.fixture.requested_offering_accepted
        # The fixture's request was made before the offering asked anything.
        self.old_request = self.fixture.requested_resource
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=self.checklist
        )
        self.requested_offering.refresh_from_db()

    def new_request(self, proposal=None):
        return factories.RequestedResourceFactory(
            proposal=proposal or self.proposal,
            requested_offering=self.requested_offering,
            resource=None,
        )

    def answer(self, user, requested_resource, answers, proposal=None):
        self.client.force_authenticate(user)
        return self.client.post(
            request_url(
                proposal or self.proposal, requested_resource, "submit_answers"
            ),
            [
                {"question_uuid": question.uuid.hex, "answer_data": value}
                for question, value in answers
            ],
            format="json",
        )

    def read(self, user, requested_resource, proposal=None):
        self.client.force_authenticate(user)
        return self.client.get(
            request_url(proposal or self.proposal, requested_resource, "checklist")
        )

    @staticmethod
    def answered(response):
        return {
            question["description"]: question["existing_answer"]["answer_data"]
            for question in response.data["questions"]
            if question.get("existing_answer")
        }


class CompletionLifecycleTest(RequestChecklistBase):
    def test_a_new_request_gets_its_own_completion(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            factories.RequestedResourceFactory.get_list_url(self.proposal),
            {"requested_offering_uuid": self.requested_offering.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        requested_resource = models.RequestedResource.objects.get(
            uuid=response.data["uuid"]
        )
        completion = completions_of(requested_resource).get()
        self.assertEqual(completion.checklist, self.checklist)
        self.assertEqual(completion.scope, requested_resource)

    def test_an_existing_request_gets_one_on_first_read(self):
        self.assertFalse(completions_of(self.old_request).exists())

        response = self.read(self.applicant, self.old_request)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [question["description"] for question in response.data["questions"]],
            ["Expected node hours", "Job profile"],
        )
        self.assertEqual(completions_of(self.old_request).count(), 1)
        # Read again, it is the same one.
        self.read(self.applicant, self.old_request)
        self.assertEqual(completions_of(self.old_request).count(), 1)

    def test_the_completion_goes_with_the_request(self):
        requested_resource = self.new_request()
        self.answer(self.applicant, requested_resource, [(self.node_hours, "1000")])
        completion = completions_of(requested_resource).get()

        requested_resource.delete()

        self.assertFalse(
            checklist_models.ChecklistCompletion.objects.filter(
                pk=completion.pk
            ).exists()
        )
        self.assertFalse(
            checklist_models.Answer.objects.filter(completion_id=completion.pk).exists()
        )

    def test_the_completion_goes_with_the_proposal(self):
        requested_resource = self.new_request()
        completion = completions_of(requested_resource).get()

        self.proposal.delete()

        self.assertFalse(
            checklist_models.ChecklistCompletion.objects.filter(
                pk=completion.pk
            ).exists()
        )


class AnswersTest(RequestChecklistBase):
    def test_the_applicant_answers_a_draft_request(self):
        requested_resource = self.new_request()

        response = self.answer(
            self.applicant,
            requested_resource,
            [(self.node_hours, "1000"), (self.profile, [self.many_small.uuid.hex])],
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])
        self.assertEqual(
            self.answered(self.read(self.applicant, requested_resource))[
                "Expected node hours"
            ],
            "1000",
        )

    def test_answers_stay_with_their_request(self):
        same_proposal = self.new_request()
        other_proposal = factories.ProposalFactory(round=self.fixture.round)
        fixtures.author_as_manager(other_proposal)
        on_other_proposal = self.new_request(proposal=other_proposal)
        answered = self.new_request()

        response = self.answer(self.applicant, answered, [(self.node_hours, "1000")])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(
            self.answered(self.read(self.applicant, answered)),
            {"Expected node hours": "1000"},
        )
        self.assertEqual(self.answered(self.read(self.applicant, same_proposal)), {})
        self.assertEqual(
            self.answered(
                self.read(self.fixture.staff, on_other_proposal, other_proposal)
            ),
            {},
        )

    def test_a_request_of_another_proposal_is_not_found_here(self):
        other_proposal = factories.ProposalFactory(round=self.fixture.round)
        foreign = self.new_request(proposal=other_proposal)

        response = self.read(self.fixture.staff, foreign)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_the_applicant_cannot_answer_once_submitted(self):
        requested_resource = self.new_request()
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save()

        response = self.answer(
            self.applicant, requested_resource, [(self.node_hours, "1000")]
        )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertFalse(
            checklist_models.Answer.objects.filter(
                completion__in=completions_of(requested_resource)
            ).exists()
        )
        # They still read them.
        self.assertEqual(
            self.read(self.applicant, requested_resource).status_code,
            status.HTTP_200_OK,
        )

    def test_a_stranger_reads_nothing(self):
        response = self.read(structure_factories.UserFactory(), self.old_request)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_an_offering_without_a_form_asks_nothing(self):
        plain = factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=factories.RequestedOfferingFactory(
                call=self.call,
                state=RequestedOfferingStates.ACCEPTED,
                offering=marketplace_factories.OfferingFactory(),
            ),
            resource=None,
        )

        self.assertFalse(completions_of(plain).exists())
        response = self.read(self.applicant, plain)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(completions_of(plain).exists())


class AutofillTest(RequestChecklistBase):
    """Only the applicant team gets its own profile value suggested."""

    def setUp(self):
        super().setUp()
        self.node_hours.autofill_source = AutofillSources.ORGANIZATION
        self.node_hours.save(update_fields=["autofill_source"])
        self.applicant.organization = "Applicant University"
        self.applicant.save()

    def suggestion(self, user):
        user.organization = user.organization or "Reader's own organization"
        user.save()
        response = self.read(user, self.old_request)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [question] = [
            question
            for question in response.data["questions"]
            if question["uuid"] == self.node_hours.uuid.hex
        ]
        return question["autofill_value"]

    def test_the_applicant_gets_their_own_value(self):
        self.assertEqual(self.suggestion(self.applicant), "Applicant University")

    def test_staff_changing_the_applicants_answers_gets_none(self):
        self.assertIsNone(self.suggestion(self.fixture.staff))

    def test_the_call_manager_gets_none(self):
        self.assertIsNone(self.suggestion(self.fixture.call_manager))


class SubmitTest(RequestChecklistBase):
    def setUp(self):
        super().setUp()
        models.CallWorkflowStep.objects.filter(call=self.call).delete()

    def test_an_unanswered_required_question_names_offering_and_question(self):
        allowed, message = self.proposal.can_submit()

        self.assertFalse(allowed)
        self.assertIn(
            "Answer the required questions of the resource requests: "
            f"{self.requested_offering.offering.name} (Expected node hours).",
            str(message),
        )

    def test_the_submit_action_refuses(self):
        self.client.force_authenticate(self.applicant)
        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "submit")
        )

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("Expected node hours", str(response.data))
        self.assertIn(self.requested_offering.offering.name, str(response.data))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

    def test_answering_lifts_the_refusal(self):
        self.answer(self.applicant, self.old_request, [(self.node_hours, "1000")])

        self.assertEqual(self.proposal.requests_missing_answers(), [])

    def test_each_request_is_checked(self):
        self.answer(self.applicant, self.old_request, [(self.node_hours, "1000")])
        self.new_request()

        self.assertEqual(
            self.proposal.requests_missing_answers(),
            [f"{self.requested_offering.offering.name} (Expected node hours)"],
        )

    def test_a_call_without_request_forms_is_not_held_back(self):
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=None
        )

        self.assertEqual(self.proposal.requests_missing_answers(), [])
        allowed, message = self.proposal.can_submit()
        self.assertNotIn("resource requests", str(message or ""))

    def test_the_list_annotation_spares_the_query(self):
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=None
        )
        proposal = models.Proposal.objects.annotate(
            **models.can_submit_annotations()
        ).get(pk=self.proposal.pk)

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(proposal.requests_missing_answers(), [])
        self.assertEqual(len(queries), 0)


class ProviderReadTest(TwoProviderProposalBase):
    """A per-offering assessor reads the answers on its own offering's
    requests only."""

    def setUp(self):
        super().setUp()
        self.checklist, self.node_hours, *_ = request_form()
        for requested in (self.requested_a, self.requested_b):
            models.RequestedOffering.objects.filter(pk=requested.pk).update(
                request_checklist=self.checklist
            )

    def _read(self, user, requested_resource):
        self.client.force_authenticate(user)
        return self.client.get(
            request_url(self.proposal, requested_resource, "checklist")
        )

    def test_a_provider_reads_its_own_requests_answers(self):
        response = self._read(self.manager_a, self.resource_a)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_provider_does_not_read_another_providers_request(self):
        response = self._read(self.manager_a, self.resource_b)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(self.manager_a)
        response = self.client.get(
            request_url(self.proposal, self.resource_b, "completion_status")
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_provider_does_not_answer(self):
        self.client.force_authenticate(self.manager_a)
        response = self.client.post(
            request_url(self.proposal, self.resource_a, "submit_answers"),
            [{"question_uuid": self.node_hours.uuid.hex, "answer_data": "1"}],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_call_manager_reads_every_request(self):
        for requested_resource in (self.resource_a, self.resource_b):
            response = self._read(self.call_manager, requested_resource)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_the_answers_files_follow_the_same_rule(self):
        self.assertTrue(self.resource_a.user_can_read_checklist(self.manager_a))
        self.assertFalse(self.resource_b.user_can_read_checklist(self.manager_a))
        self.assertTrue(self.resource_b.user_can_read_checklist(self.call_manager))
        self.assertFalse(
            self.resource_a.user_can_read_checklist(structure_factories.UserFactory())
        )


class SettingTheFormTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.checklist, *_ = request_form()
        self.requested_offering = factories.RequestedOfferingFactory(
            call=self.call,
            offering=marketplace_factories.OfferingFactory(),
            state=RequestedOfferingStates.ACCEPTED,
        )

    def _set(self, user, checklist, requested_offering=None):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.RequestedOfferingFactory.get_url(
                self.call, requested_offering or self.requested_offering
            )
            + "request_checklist/",
            {"request_checklist": checklist.uuid.hex if checklist else None},
            format="json",
        )

    def test_a_call_manager_sets_the_form_of_an_accepted_offering(self):
        response = self._set(self.fixture.call_manager, self.checklist)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            str(response.data["request_checklist"]), self.checklist.uuid.hex
        )
        self.assertEqual(response.data["request_checklist_name"], "Partition details")
        self.requested_offering.refresh_from_db()
        self.assertEqual(self.requested_offering.request_checklist, self.checklist)

    def test_and_clears_it(self):
        self._set(self.fixture.call_manager, self.checklist)
        response = self._set(self.fixture.call_manager, None)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.requested_offering.refresh_from_db()
        self.assertIsNone(self.requested_offering.request_checklist)

    def test_the_form_is_fixed_once_a_proposal_requests_the_offering(self):
        self._set(self.fixture.call_manager, self.checklist)
        factories.RequestedResourceFactory(
            proposal=self.fixture.proposal,
            requested_offering=self.requested_offering,
            resource=None,
        )
        other, *_ = request_form("Other form")

        for checklist in (other, None):
            with self.subTest(checklist=checklist):
                response = self._set(self.fixture.call_manager, checklist)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                self.assertIn("request_checklist", response.data)
        # Sending the form in place changes nothing, and is accepted.
        response = self._set(self.fixture.call_manager, self.checklist)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_only_a_resource_request_form(self):
        compliance = checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        response = self._set(self.fixture.call_manager, compliance)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_another_organisations_form_is_refused(self):
        foreign, *_ = request_form("Foreign")
        foreign.organization = structure_factories.CustomerFactory()
        foreign.save()
        response = self._set(self.fixture.staff, foreign)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_who_does_not_manage_the_call_cannot(self):
        response = self._set(self.fixture.owner, self.checklist)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_set_when_the_offering_is_added(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "offerings"),
            {
                "offering": marketplace_factories.OfferingFactory.get_public_url(
                    self.fixture.offering
                ),
                "request_checklist": self.checklist.uuid.hex,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            str(response.data["request_checklist"]), self.checklist.uuid.hex
        )

    def test_the_offering_lists_say_which_form(self):
        self._set(self.fixture.call_manager, self.checklist)
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "offerings")
        )
        rows = {row["uuid"]: row for row in response.data}
        row = rows[self.requested_offering.uuid.hex]
        self.assertEqual(str(row["request_checklist"]), self.checklist.uuid.hex)


class CopyingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.checklist, *_ = request_form()
        self.requested_offering = self.fixture.requested_offering_accepted
        self.requested_offering.request_checklist = self.checklist
        self.requested_offering.save()

    def test_the_call_document_names_the_form(self):
        data, _warnings = call_transfer.export_call(self.call)
        refs = [entry["request_checklist"] for entry in data["requested_offerings"]]
        self.assertIn(None, refs)
        self.assertIn(
            {
                "name": "Partition details",
                "checklist_type": ChecklistTypes.RESOURCE_REQUEST,
            },
            refs,
        )

    def test_an_import_takes_the_form_up(self):
        data, _warnings = call_transfer.export_call(self.call)
        new_call, _sections, warnings = call_transfer.import_call(
            data, self.fixture.manager, self.fixture.staff
        )
        self.assertEqual(
            [
                ro.request_checklist
                for ro in new_call.requestedoffering_set.filter(
                    request_checklist__isnull=False
                )
            ],
            [self.checklist],
            warnings,
        )

    def test_an_import_skips_a_form_of_another_kind(self):
        checklist_factories.ChecklistFactory(
            name="Compliance", checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        data, _warnings = call_transfer.export_call(self.call)
        for entry in data["requested_offerings"]:
            entry["request_checklist"] = {
                "name": "Compliance",
                "checklist_type": ChecklistTypes.PROPOSAL_COMPLIANCE,
            }
        new_call, _sections, warnings = call_transfer.import_call(
            data, self.fixture.manager, self.fixture.staff
        )
        self.assertFalse(
            new_call.requestedoffering_set.filter(
                request_checklist__isnull=False
            ).exists()
        )
        self.assertTrue(any("not a resource request form" in w for w in warnings))

    def test_a_duplicate_keeps_the_form(self):
        copy = utils.duplicate_call(self.call, "Copy", self.fixture.staff)
        copied = copy.requestedoffering_set.get(request_checklist__isnull=False)
        self.assertEqual(copied.request_checklist, self.checklist)

    def test_a_duplicate_with_its_forms_asks_its_own_copy(self):
        copy = utils.duplicate_call(
            self.call, "Copy", self.fixture.staff, sections={"copy_forms": True}
        )
        copied = copy.requestedoffering_set.get(request_checklist__isnull=False)
        self.assertNotEqual(copied.request_checklist, self.checklist)
        self.assertEqual(
            present(copied.request_checklist).checklist_type,
            ChecklistTypes.RESOURCE_REQUEST,
        )
        self.assertEqual(
            list(
                present(copied.request_checklist).questions.values_list(
                    "description", flat=True
                )
            ),
            ["Expected node hours", "Job profile"],
        )
        self.assertTrue(
            models.CallOwnedForm.objects.filter(
                call=copy, checklist=copied.request_checklist
            ).exists()
        )


class ExportTest(RequestChecklistBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.answer(
            self.applicant,
            self.old_request,
            [(self.node_hours, "1000"), (self.profile, [self.many_small.uuid.hex])],
        )

    def _workbook(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "export-proposals"),
            {"file_format": "xlsx"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return openpyxl.load_workbook(io.BytesIO(streamed_content(response)))

    def test_the_workbook_has_a_sheet_of_requests_with_their_answers(self):
        workbook = self._workbook()

        self.assertEqual(workbook.sheetnames, ["Proposals", "Resource requests"])
        rows = [
            list(row)
            for row in workbook["Resource requests"].iter_rows(values_only=True)
        ]
        header = rows[0]
        self.assertEqual(
            header,
            [
                "Proposal ID",
                "Proposal name",
                "Round",
                "Offering",
                "Plan",
                "Limits",
                "Expected node hours",
                "Job profile",
            ],
        )
        row = next(row for row in rows[1:] if row[0] == self.proposal.slug and row[6])
        self.assertEqual(row[3], self.requested_offering.offering.name)
        self.assertEqual(row[6], "1000")
        self.assertEqual(row[7], "Many small jobs")

    def test_an_export_alias_heads_its_question_column(self):
        self.node_hours.export_alias = "node_hours"
        self.node_hours.save(update_fields=["export_alias"])

        header = next(self._workbook()["Resource requests"].iter_rows(values_only=True))

        self.assertEqual(list(header[-2:]), ["node_hours", "Job profile"])

    def test_a_call_without_request_forms_exports_as_before(self):
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=None
        )
        self.assertEqual(self._workbook().sheetnames, ["Proposals"])

    def test_answers_are_read_in_a_fixed_number_of_queries(self):
        for _ in range(3):
            requested_resource = self.new_request()
            self.answer(self.applicant, requested_resource, [(self.node_hours, "5")])
        requests = list(
            models.RequestedResource.objects.select_related("requested_offering")
        )
        with CaptureQueriesContext(connection) as queries:
            answers = request_checklists.answers_by_request(requests)
        self.assertEqual(len(answers), 4)
        self.assertLessEqual(len(queries), 3)

    def test_the_pdf_shows_the_answers_under_the_request(self):
        self.client.force_authenticate(self.applicant)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "pdf")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        with mock.patch.object(
            proposal_pdf.pdf, "render_pdf_isolated", return_value=b"%PDF"
        ) as render:
            cache.clear()
            self.client.get(factories.ProposalFactory.get_url(self.proposal, "pdf"))
        document = render.call_args[0][1]
        resources = next(
            section
            for section in document["sections"]
            if section.get("heading") == "Requested resources"
        )
        cells = [line for row in resources["rows"] for cell in row for line in cell]
        self.assertIn("Expected node hours: 1000", cells)
        self.assertIn("Job profile: Many small jobs", cells)


class GroupCellsHiddenByTheFormTest(RequestChecklistBase):
    """A request's "Cores" column is asked only of parallel runs. Cores typed
    in while the run was parallel are kept once it no longer is, but the
    request's answers, which the proposal PDF and the call export show, leave
    them out."""

    def setUp(self):
        super().setUp()
        self.parallel = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Runs in parallel",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
            order=3,
        )
        self.group = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Codes",
            question_type=QuestionTypes.REPEATING_GROUP,
            operator="",
            order=4,
        )
        self.code = self.column("Code", QuestionTypes.TEXT_INPUT, 1)
        self.cores = self.column("Cores", QuestionTypes.NUMBER, 2)
        checklist_factories.QuestionDependencyFactory(
            question=self.cores,
            depends_on_question=self.parallel,
            operator="equals",
            required_answer_value=True,
        )
        self.request = self.new_request()
        response = self.answer(
            self.applicant,
            self.request,
            [
                (self.parallel, True),
                (
                    self.group,
                    [{self.code.uuid.hex: "LAMMPS", self.cores.uuid.hex: 64}],
                ),
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def column(self, description, question_type, order):
        return checklist_factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description=description,
            question_type=question_type,
            operator="",
            order=order,
        )

    def group_text(self):
        requests = list(
            models.RequestedResource.objects.filter(pk=self.request.pk).select_related(
                "requested_offering"
            )
        )
        answers = request_checklists.answers_by_request(requests)[self.request.pk]
        return next(text for question, text in answers if question == self.group)

    def test_a_cell_hidden_by_the_form_is_left_out(self):
        self.answer(self.applicant, self.request, [(self.parallel, False)])
        self.assertEqual(self.group_text(), "Code: LAMMPS")

    def test_a_cell_shown_by_the_form_is_kept(self):
        self.assertEqual(self.group_text(), "Code: LAMMPS; Cores: 64")


class ResourceRowTest(SimpleTestCase):
    def test_answers_follow_the_requested_amounts(self):
        row = proposal_pdf._resource_row(
            {
                "requested_offering": {"offering_name": "Booster"},
                "limits": {},
                "request_answers": [
                    {"question": "Expected node hours", "answer": "1000"},
                    {"question": "Unanswered", "answer": ""},
                ],
            }
        )
        self.assertEqual(row[1], ["Expected node hours: 1000"])


class PublicFormTest(test.APITestCase):
    """The questions of a call offering, read before any request exists, so
    the request can be filled in with them in one go."""

    def setUp(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.checklist, self.node_hours, self.profile, self.many_small = request_form()
        self.hidden = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Why many small jobs?",
            question_type=QuestionTypes.TEXT_INPUT,
            order=3,
        )
        checklist_factories.QuestionDependencyFactory(
            question=self.hidden,
            depends_on_question=self.profile,
            required_answer_value=[self.many_small.uuid.hex],
            operator="in",
        )
        self.requested_offering = self.fixture.requested_offering_accepted
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=self.checklist
        )

    def url(self, requested_offering=None, call=None):
        return (
            factories.CallFactory.get_public_url(call or self.call)
            + "offerings/"
            + (requested_offering or self.requested_offering).uuid.hex
            + "/request_checklist/"
        )

    def get(self, user=None, **params):
        if user is not None:
            self.client.force_authenticate(user)
        return self.client.get(self.url(), params)

    def test_anyone_who_sees_the_call_reads_the_questions(self):
        for name, user in (
            ("anonymous", None),
            ("applicant", structure_factories.UserFactory()),
            ("staff", self.fixture.staff),
        ):
            with self.subTest(name):
                self.client.force_authenticate(user)
                response = self.client.get(self.url())
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertEqual(
                    response.data["checklist"]["uuid"], str(self.checklist.uuid)
                )
                self.assertIsNone(response.data["completion"])

    def test_the_shape_is_a_requests_checklist_without_answers(self):
        data = self.get().data
        questions = {q["description"]: q for q in data["questions"]}
        self.assertEqual(list(questions), ["Expected node hours", "Job profile"])
        self.assertTrue(questions["Expected node hours"]["required"])
        self.assertIsNone(questions["Expected node hours"]["existing_answer"])
        self.assertEqual(
            [o["label"] for o in questions["Job profile"]["question_options"]],
            ["Many small jobs"],
        )

    def test_include_all_lists_the_questions_shown_later(self):
        data = self.get(include_all="true").data
        questions = {q["description"]: q for q in data["questions"]}
        self.assertIn("Why many small jobs?", questions)
        self.assertTrue(questions["Why many small jobs?"]["dependencies_info"])

    def test_an_offering_without_a_form(self):
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            request_checklist=None
        )
        self.assertEqual(self.get().status_code, status.HTTP_400_BAD_REQUEST)

    def test_an_offering_not_accepted_is_not_found(self):
        models.RequestedOffering.objects.filter(pk=self.requested_offering.pk).update(
            state=RequestedOfferingStates.REQUESTED
        )
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)

    def test_another_calls_offering_is_not_found(self):
        other = factories.CallFactory(state=self.call.state)
        response = self.client.get(self.url(call=other))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_draft_call_is_not_found_and_an_archived_one_is_read(self):
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.DRAFT)
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.get(self.fixture.call_manager).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.ARCHIVED)
        self.assertEqual(self.get().status_code, status.HTTP_200_OK)

    def test_answers_follow_in_one_flow_after_the_request_is_made(self):
        proposal = self.fixture.proposal
        applicant = fixtures.author_as_manager(proposal)
        questions = self.get(applicant).data["questions"]

        response = self.client.post(
            factories.RequestedResourceFactory.get_list_url(proposal),
            {"requested_offering_uuid": self.requested_offering.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        requested_resource = models.RequestedResource.objects.get(
            uuid=response.data["uuid"]
        )
        response = self.client.post(
            request_url(proposal, requested_resource, "submit_answers"),
            [
                {"question_uuid": questions[0]["uuid"], "answer_data": "1000"},
                {
                    "question_uuid": questions[1]["uuid"],
                    "answer_data": [questions[1]["question_options"][0]["uuid"]],
                },
            ],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])
        self.assertEqual(requested_resource.unanswered_request_questions(), [])
