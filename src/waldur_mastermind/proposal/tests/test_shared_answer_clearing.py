"""Clearing an answer of a form several people fill in together.

Answers are stored per user and the latest one stands for the question. On a
form the whole team fills in, or a contribution to a workflow step, whoever
clears an answer clears the question, not only their own row: a colleague's
answer would otherwise show again.
"""

from typing import TYPE_CHECKING

from django.contrib.contenttypes.models import ContentType
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.mixins import UserChecklistMixin
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import OfferingRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_contribution_delegation import (
    OfferingTeamDelegationBase,
)
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)
from waldur_mastermind.proposal.tests.test_step_inputs import StepInputsTestMixin

if TYPE_CHECKING:
    _TestCaseBase = test.APITestCase
else:
    _TestCaseBase = object


class SharedFormMixin(_TestCaseBase):
    """Two managers of one proposal answering the same form."""

    checklist_type: str

    def setUp(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.author = fixtures.author_as_manager(self.proposal)
        self.colleague = structure_factories.UserFactory()
        self.proposal.add_user(self.colleague, ProposalRole.MANAGER)
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=self.checklist_type
        )
        self.question = self.add_question("Objectives", required=True, order=1)
        self.set_up_form()

    def add_question(self, description, **kwargs):
        kwargs.setdefault("question_type", QuestionTypes.TEXT_INPUT)
        return checklist_factories.QuestionFactory(
            checklist=self.checklist, description=description, **kwargs
        )

    def set_up_form(self):
        raise NotImplementedError

    def form_url(self, action):
        raise NotImplementedError

    def save(self, user, *answers):
        self.client.force_authenticate(user)
        return self.client.post(
            self.form_url("submit_answers"),
            [
                {"question_uuid": question.uuid.hex, "answer_data": value}
                for question, value in answers
            ],
            format="json",
        )

    def saved(self, user, *answers):
        response = self.save(user, *answers)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def read(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(self.form_url("checklist"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {
            question["description"]: question["existing_answer"]
            for question in response.data["questions"]
        }


class SharedAnswersMixin(SharedFormMixin):
    def test_a_colleagues_answer_can_be_cleared(self):
        self.saved(self.author, (self.question, "Faster batteries"))
        self.saved(self.colleague, (self.question, None))

        self.assertIsNone(self.read(self.colleague)["Objectives"])
        self.assertIsNone(self.read(self.author)["Objectives"])

    def test_clearing_ones_own_answer_does_not_bring_back_an_older_one(self):
        self.saved(self.author, (self.question, "Faster batteries"))
        self.saved(self.colleague, (self.question, "Safer batteries"))
        self.saved(self.colleague, (self.question, None))

        self.assertIsNone(self.read(self.author)["Objectives"])

    def test_a_cleared_required_question_is_unanswered(self):
        data = self.saved(self.author, (self.question, "Faster batteries"))
        self.assertTrue(data["completion"]["is_completed"])

        data = self.saved(self.colleague, (self.question, None))
        self.assertFalse(data["completion"]["is_completed"])

    def test_other_answers_are_kept(self):
        other = self.add_question("Methods", required=False, order=2)
        self.saved(self.author, (self.question, "Batteries"), (other, "Simulation"))
        self.saved(self.colleague, (self.question, None))

        self.assertEqual(self.read(self.author)["Methods"]["answer_data"], "Simulation")

    def test_a_cleared_answer_no_longer_shows_the_column_it_showed(self):
        # The validator has to expect what the save then does: with the
        # colleague's "yes" gone too, the column it showed is not checked.
        parallel = self.add_question(
            "Parallel jobs?", question_type=QuestionTypes.BOOLEAN, required=False
        )
        group = self.add_question(
            "Jobs", question_type=QuestionTypes.REPEATING_GROUP, required=False
        )
        cores = self.add_question(
            "Cores",
            question_type=QuestionTypes.NUMBER,
            parent=group,
            min_value=1,
            required=False,
        )
        checklist_models.QuestionDependency.objects.create(
            question=cores,
            depends_on_question=parallel,
            required_answer_value=True,
            operator="equals",
        )
        self.saved(self.author, (parallel, True))

        self.saved(self.colleague, (parallel, None), (group, [{cores.uuid.hex: 0}]))


class ApplicationFormMixin(SharedFormMixin):
    checklist_type = ChecklistTypes.PROPOSAL_COMPLIANCE

    def set_up_form(self):
        call = self.fixture.call
        call.compliance_checklist = self.checklist
        call.save()
        checklist_models.ChecklistCompletion.objects.get_or_create(
            scope_content_type=ContentType.objects.get_for_model(models.Proposal),
            scope_object_id=self.proposal.pk,
            checklist=self.checklist,
        )

    def form_url(self, action):
        return f"{factories.ProposalFactory.get_url(self.proposal)}{action}/"


class ClearApplicationFormAnswerTest(
    ApplicationFormMixin, SharedAnswersMixin, test.APITestCase
):
    pass


class ResourceRequestFormMixin(SharedFormMixin):
    checklist_type = ChecklistTypes.RESOURCE_REQUEST

    def set_up_form(self):
        self.request = self.fixture.requested_resource
        models.RequestedOffering.objects.filter(
            pk=self.fixture.requested_offering_accepted.pk
        ).update(request_checklist=self.checklist)

    def form_url(self, action):
        url = factories.RequestedResourceFactory.get_url(self.proposal, self.request)
        return f"{url}{action}/"


class ClearResourceRequestAnswerTest(
    ResourceRequestFormMixin, SharedAnswersMixin, test.APITestCase
):
    pass


class ClearOfferingContributionAnswerTest(PerOfferingAssessmentBase):
    """An offering's team answering its contribution to a step."""

    def setUp(self):
        super().setUp()
        self.colleague = structure_factories.UserFactory()
        self.offering_a.add_user(self.colleague, OfferingRole.MANAGER)
        self.slot = self._slot(self.requested_a)

    def _saved(self, user, contribution, answer_data):
        response = self._answer(user, contribution, answer_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["completion"]

    def _read(self, user, contribution):
        self.client.force_authenticate(user)
        response = self.client.get(
            self._url("step-checklist"),
            {
                "step_uuid": self.call_step.uuid.hex,
                "contribution_uuid": contribution.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [question] = response.data["questions"]
        return question["existing_answer"]

    def test_a_colleagues_answer_can_be_cleared(self):
        completion = self._saved(self.manager_a, self.slot, "Fits")
        self.assertTrue(completion["is_completed"])

        completion = self._saved(self.colleague, self.slot, None)

        # The question is required.
        self.assertFalse(completion["is_completed"])
        for user in (self.manager_a, self.colleague, self.call_manager):
            self.assertIsNone(self._read(user, self.slot))

    def test_clearing_ones_own_answer_does_not_bring_back_an_older_one(self):
        self._saved(self.manager_a, self.slot, "Fits")
        self._saved(self.colleague, self.slot, "Does not fit")
        self._saved(self.colleague, self.slot, None)

        self.assertIsNone(self._read(self.manager_a, self.slot))

    def test_another_contributors_answer_is_kept(self):
        other_slot = self._slot(self.requested_b)
        self._saved(self.manager_a, self.slot, "Fits")
        self._saved(self.manager_b, other_slot, "Fits too")
        self._saved(self.colleague, self.slot, None)

        self.assertEqual(
            self._read(self.manager_b, other_slot)["answer_data"], "Fits too"
        )

    def test_a_cleared_answer_no_longer_shows_the_column_it_showed(self):
        # The answers sent together are checked against the form as it stands
        # after the save, the colleague's answer cleared.
        parallel = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type=QuestionTypes.BOOLEAN,
            required=False,
        )
        group = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type=QuestionTypes.REPEATING_GROUP,
            required=False,
        )
        cores = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type=QuestionTypes.NUMBER,
            parent=group,
            min_value=1,
            required=False,
        )
        checklist_models.QuestionDependency.objects.create(
            question=cores,
            depends_on_question=parallel,
            required_answer_value=True,
            operator="equals",
        )

        def save(user, *answers):
            self.client.force_authenticate(user)
            response = self.client.post(
                self._url("submit-step-checklist-answers")
                + f"?step_uuid={self.call_step.uuid.hex}"
                + f"&contribution_uuid={self.slot.uuid.hex}",
                [
                    {"question_uuid": question.uuid.hex, "answer_data": value}
                    for question, value in answers
                ],
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        save(self.manager_a, (parallel, True))
        save(self.colleague, (parallel, None), (group, [{cores.uuid.hex: 0}]))


class ClearHandedOverAnswerTest(OfferingTeamDelegationBase, test.APITestCase):
    def test_whoever_takes_the_contribution_over_clears_an_earlier_answer(self):
        response = self._answer(self.manager_a, self.slot, "Fits")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.handed_over()
        response = self.accept(self.reviewer, self.slot)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self._answer(self.reviewer, self.slot, None)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["completion"]["is_completed"])
        self.assertFalse(
            checklist_models.Answer.objects.filter(question=self.question).exists()
        )


class ClearApplicantStepAnswerTest(StepInputsTestMixin, test.APITestCase):
    """Each manager of a proposal has a contribution of their own to an
    applicant step; the call's managers may fill it in for them."""

    def setUp(self):
        super().setUp()
        self.colleague = structure_factories.UserFactory()
        self.proposal.add_user(self.colleague, ProposalRole.MANAGER)
        self.reach_response_step()

    def _saved(self, user, value, contribution=None):
        response = self.answer(
            user, self.response_step, self.response_question, value, contribution
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _read(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            self.url("step-checklist"), {"step_uuid": self.response_step.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [question] = response.data["questions"]
        return question["existing_answer"]

    def test_the_applicant_clears_an_answer_given_for_them(self):
        self._saved(self.applicant, "It scales linearly.")
        contribution = self.instance(self.response_step).contributions.get(
            contributor=self.applicant
        )
        self._saved(self.manager, "It scales well.", contribution)
        self._saved(self.applicant, None)

        self.assertIsNone(self._read(self.applicant))

    def test_a_colleagues_own_contribution_is_kept(self):
        self._saved(self.colleague, "It scales well.")
        self._saved(self.applicant, "It scales linearly.")
        self._saved(self.applicant, None)

        self.assertIsNone(self._read(self.applicant))
        self.assertEqual(self._read(self.colleague)["answer_data"], "It scales well.")


class ClearPersonalAnswerTest(test.APITestCase):
    def test_other_checklists_clear_only_the_users_own_answer(self):
        user, other = structure_factories.UserFactory.create_batch(2)
        question = checklist_factories.QuestionFactory()
        completion = checklist_models.ChecklistCompletion.objects.create(
            scope=structure_factories.ProjectFactory(), checklist=question.checklist
        )
        for author in (user, other):
            checklist_models.Answer.objects.create(
                completion=completion, question=question, user=author, answer_data="Yes"
            )

        UserChecklistMixin().save_answers(
            completion, [{"question": question, "answer_data": None}], user
        )

        self.assertEqual(
            list(completion.answers.values_list("user", flat=True)), [other.pk]
        )
