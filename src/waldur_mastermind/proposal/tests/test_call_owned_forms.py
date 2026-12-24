"""A call owns forms: whoever may update the call edits their questions,
options and conditions through the checklist administration, and no other
call takes them up. The other forms the call uses they read there."""

from datetime import timedelta
from importlib import import_module
from typing import Any, cast

from django.apps import apps
from django.db import connection
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.configuration.testing import override_config
from waldur_core.core.models import PersonalAccessToken
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import call_transfer, dry_run, models, utils
from waldur_mastermind.proposal.enums import CallStates
from waldur_mastermind.proposal.tests import factories, fixtures

migration = import_module("waldur_mastermind.proposal.migrations.0135_call_owned_forms")

CHECKLISTS_URL = checklist_factories.ChecklistFactory.get_admin_list_url()
QUESTIONS_URL = checklist_factories.QuestionFactory.get_admin_list_url()
OPTIONS_URL = checklist_factories.QuestionOptionFactory.get_admin_list_url()
DEPENDENCIES_URL = checklist_factories.QuestionDependencyFactory.get_admin_list_url()
STEP_FORMS_URL = "/api/proposal-protected-calls/step_checklists/"


def checklist_url(checklist, action=None):
    url = checklist_factories.ChecklistFactory.get_admin_url(checklist)
    return url if action is None else url + action + "/"


def question_url(question):
    return checklist_factories.QuestionFactory.get_admin_url(question)


class OwnedFormsMixin(ApiTestCaseHost):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.customer = self.fixture.customer
        self.staff = self.fixture.staff
        self.call = self.fixture.call
        self.call_manager = self.fixture.call_manager
        # A call of the same organisation, with a manager of its own.
        self.other_call = factories.CallFactory(manager=self.fixture.manager)
        self.other_manager = structure_factories.UserFactory()
        self.other_call.add_user(self.other_manager, CallRole.MANAGER)

        self.form = self.own_step_form(self.call, "Own review")
        self.question = checklist_factories.QuestionFactory(
            checklist=self.form, description="Own question"
        )
        self.other_form = self.own_step_form(self.other_call, "Other review")
        self.other_question = checklist_factories.QuestionFactory(
            checklist=self.other_form
        )

    def step_form(self, name, organization=None):
        return checklist_factories.ChecklistFactory(
            name=name,
            checklist_type=ChecklistTypes.WORKFLOW_STEP,
            organization=organization,
        )

    def own_step_form(self, call, name, key="administrative_check"):
        form = self.step_form(name, self.customer)
        step = call.workflow_steps.get(key=key)
        step.checklist = form
        step.save(update_fields=["checklist"])
        models.CallOwnedForm.objects.create(call=call, checklist=form)
        return form

    def names(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {item["name"] for item in response.data}

    def assert_read_only(self, form, question):
        """The current user reads ``form`` and its ``question``, and changes
        neither."""
        response = self.client.get(checklist_url(form))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.get(checklist_url(form, "questions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn(question.description, [q["description"] for q in response.data])

        def descriptions():
            return list(form.questions.order_by("id").values_list("description"))

        before = descriptions()
        for response in (
            self.client.patch(checklist_url(form), {"name": "Changed"}),
            self.client.patch(question_url(question), {"description": "Changed"}),
            self.client.post(question_url(question) + "duplicate/"),
            self.client.post(
                QUESTIONS_URL,
                {
                    "checklist": checklist_url(form),
                    "description": "Changed",
                    "question_type": QuestionTypes.TEXT_INPUT,
                },
            ),
            self.client.delete(question_url(question)),
        ):
            self.assertIn(
                response.status_code,
                (
                    status.HTTP_400_BAD_REQUEST,
                    status.HTTP_403_FORBIDDEN,
                    status.HTTP_404_NOT_FOUND,
                ),
            )
        self.assertEqual(descriptions(), before)
        form.refresh_from_db()
        self.assertNotEqual(form.name, "Changed")


class OwnedFormAccessTest(OwnedFormsMixin, test.APITestCase):
    def test_call_manager_lists_only_their_calls_own_forms(self):
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(self.names(self.client.get(CHECKLISTS_URL)), {"Own review"})

    def test_call_organizer_reaches_every_call_of_the_organisation(self):
        self.client.force_authenticate(self.fixture.call_organizer_user)
        self.assertEqual(
            self.names(self.client.get(CHECKLISTS_URL)),
            {"Own review", "Other review"},
        )

    def test_call_manager_reads_the_questions_of_their_form(self):
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(checklist_url(self.form, "questions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([q["description"] for q in response.data], ["Own question"])
        response = self.client.get(QUESTIONS_URL)
        self.assertEqual({q["description"] for q in response.data}, {"Own question"})

    def test_call_manager_reads_the_other_forms_the_call_uses(self):
        shared = self.step_form("Shared review")
        self.call.workflow_steps.filter(key="technical_assessment").update(
            checklist=shared
        )
        compliance = checklist_factories.ChecklistFactory(
            name="Shared application form",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
        )
        self.call.compliance_checklist = compliance
        self.call.save(update_fields=["compliance_checklist"])
        questions = {
            form: checklist_factories.QuestionFactory(checklist=form)
            for form in (shared, compliance)
        }
        dependency = checklist_models.QuestionDependency.objects.create(
            question=questions[shared],
            depends_on_question=checklist_factories.QuestionFactory(checklist=shared),
            operator="not_empty",
            required_answer_value=[],
        )

        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.names(self.client.get(CHECKLISTS_URL)),
            {"Own review", "Shared review", "Shared application form"},
        )
        for form, question in questions.items():
            self.assert_read_only(form, question)
        # A condition within a form they read is read with it.
        self.assertEqual(len(self.client.get(DEPENDENCIES_URL).data), 1)
        url = checklist_factories.QuestionDependencyFactory.get_admin_url(dependency)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.patch(
            question_url(self.question), {"description": "Changed"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        # Forms no call owns are templates, read by every call's managers.
        self.client.force_authenticate(self.other_manager)
        self.assertEqual(
            self.names(self.client.get(CHECKLISTS_URL)),
            {"Other review", "Shared review", "Shared application form"},
        )

    def test_other_forms_are_not_found(self):
        other_organisation = self.step_form(
            "Organisation review", structure_factories.CustomerFactory()
        )
        # Owned by the call, yet not a call's form.
        metadata = checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROJECT_METADATA,
            organization=self.customer,
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=metadata)
        self.client.force_authenticate(self.call_manager)
        for form in (other_organisation, self.other_form, metadata):
            response = self.client.get(checklist_url(form))
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, form)
            response = self.client.patch(checklist_url(form), {"name": "Changed"})
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, form)
        response = self.client.patch(
            question_url(self.other_question), {"description": "Changed"}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_whoever_may_not_update_the_call_is_refused(self):
        reviewer = self.fixture.reviewer_1
        stranger = structure_factories.UserFactory()
        for user in (reviewer, stranger, self.fixture.owner):
            self.client.force_authenticate(user)
            for url in (CHECKLISTS_URL, checklist_url(self.form), QUESTIONS_URL):
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            response = self.client.patch(
                question_url(self.question), {"description": "Changed"}
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_archived_calls_forms_are_read_only(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save(update_fields=["state"])
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(self.names(self.client.get(CHECKLISTS_URL)), {"Own review"})
        self.assert_read_only(self.form, self.question)
        # Activated again, with no other call having taken them up.
        self.call.state = CallStates.ACTIVE
        self.call.save(update_fields=["state"])
        response = self.client.patch(
            question_url(self.question), {"description": "Changed"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_form_shared_with_a_duplicate_is_left_to_staff(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        self.assertEqual(
            copy.workflow_steps.get(key="administrative_check").checklist, self.form
        )
        self.assertEqual(self.form.call_ownership.call, self.call)
        copy_manager = structure_factories.UserFactory()
        copy.add_user(copy_manager, CallRole.MANAGER)
        for user in (self.call_manager, copy_manager):
            self.client.force_authenticate(user)
            self.assert_read_only(self.form, self.question)
        self.client.force_authenticate(self.staff)
        response = self.client.patch(
            question_url(self.question), {"description": "Changed"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_forms_copied_with_a_duplicate_are_its_own(self):
        copy = utils.duplicate_call(
            self.call, "Copy", self.staff, sections={"copy_forms": True}
        )
        form = copy.workflow_steps.get(key="administrative_check").checklist
        assert form is not None
        self.assertNotEqual(form, self.form)
        self.assertEqual(cast(Any, form).call_ownership.call, copy)
        copy_manager = structure_factories.UserFactory()
        copy.add_user(copy_manager, CallRole.MANAGER)
        self.client.force_authenticate(copy_manager)
        self.assertEqual(self.names(self.client.get(CHECKLISTS_URL)), {form.name})

    def test_staff_reach_every_form_as_before(self):
        self.client.force_authenticate(self.staff)
        self.assertTrue(
            {"Own review", "Other review"}
            <= self.names(self.client.get(CHECKLISTS_URL))
        )
        response = self.client.patch(
            question_url(self.other_question), {"description": "Changed"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class SharedFormFieldTest(OwnedFormsMixin, test.APITestCase):
    def shared(self, call, user=None):
        self.client.force_authenticate(user or self.staff)
        response = self.client.get(factories.CallFactory.get_protected_url(call))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["compliance_checklist_shared"]

    def use_form(self, call, owner=None):
        form = checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        if owner is not None:
            models.CallOwnedForm.objects.create(call=owner, checklist=form)
        call.compliance_checklist = form
        call.save(update_fields=["compliance_checklist"])
        return form

    def test_a_call_without_a_form_has_none(self):
        self.assertIsNone(self.shared(self.call))

    def test_a_form_the_call_does_not_own_is_shared(self):
        self.use_form(self.call)
        self.assertTrue(self.shared(self.call, self.call_manager))
        self.use_form(self.call, owner=self.other_call)
        self.assertTrue(self.shared(self.call, self.call_manager))

    def test_the_calls_own_form_is_not_shared(self):
        form = self.use_form(self.call, owner=self.call)
        self.assertFalse(self.shared(self.call))
        self.assertFalse(self.shared(self.call, self.call_manager))
        response = self.client.patch(checklist_url(form), {"name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_form_a_duplicate_uses_too_is_shared_for_both(self):
        self.use_form(self.call, owner=self.call)
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        self.assertEqual(copy.compliance_checklist, self.call.compliance_checklist)
        self.assertTrue(self.shared(self.call))
        self.assertTrue(self.shared(copy))

    def test_a_form_copied_with_a_duplicate_is_not_shared(self):
        self.use_form(self.call, owner=self.call)
        copy = utils.duplicate_call(
            self.call, "Copy", self.staff, sections={"copy_forms": True}
        )
        self.assertNotEqual(copy.compliance_checklist, self.call.compliance_checklist)
        self.assertFalse(self.shared(self.call))
        self.assertFalse(self.shared(copy))

    def test_the_call_list_asks_once(self):
        self.use_form(self.call, owner=self.call)
        self.use_form(self.other_call)
        self.client.force_authenticate(self.staff)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(factories.CallFactory.get_protected_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        shared = {
            row["uuid"]: row["compliance_checklist_shared"] for row in response.data
        }
        self.assertFalse(shared[self.call.uuid.hex])
        self.assertTrue(shared[self.other_call.uuid.hex])
        per_call = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].startswith('SELECT 1 AS "a" FROM "proposal_callownedform"')
        ]
        self.assertEqual(per_call, [])


class OwnedFormEditTest(OwnedFormsMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.call_manager)

    def test_call_manager_edits_the_form(self):
        response = self.client.patch(
            checklist_url(self.form), {"name": "Renamed", "description": "Why"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.form.refresh_from_db()
        self.assertEqual(self.form.name, "Renamed")

    def test_call_manager_adds_changes_and_deletes_questions(self):
        response = self.client.post(
            QUESTIONS_URL,
            {
                "checklist": checklist_url(self.form),
                "description": "Pick one",
                "question_type": QuestionTypes.SINGLE_SELECT,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        select = checklist_models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(select.checklist, self.form)

        response = self.client.patch(question_url(select), {"description": "Pick"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.client.post(
            OPTIONS_URL, {"question": question_url(select), "label": "Yes"}
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        option = checklist_models.QuestionOption.objects.get(uuid=response.data["uuid"])
        option_url = checklist_factories.QuestionOptionFactory.get_admin_url(option)
        response = self.client.patch(option_url, {"label": "Sure"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.client.post(
            DEPENDENCIES_URL,
            {
                "question": question_url(self.question),
                "depends_on_question": question_url(select),
                "operator": "not_empty",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        dependency_url = checklist_factories.QuestionDependencyFactory.get_admin_url(
            checklist_models.QuestionDependency.objects.get(uuid=response.data["uuid"])
        )

        for url in (dependency_url, option_url, question_url(select)):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, url)
        self.assertFalse(
            checklist_models.Question.objects.filter(pk=select.pk).exists()
        )

    def test_nothing_goes_into_or_comes_from_another_form(self):
        response = self.client.post(
            QUESTIONS_URL,
            {
                "checklist": checklist_url(self.other_form),
                "description": "Sneaked in",
                "question_type": QuestionTypes.TEXT_INPUT,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklist", response.data)

        response = self.client.patch(
            question_url(self.question), {"checklist": checklist_url(self.other_form)}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.question.refresh_from_db()
        self.assertEqual(self.question.checklist, self.form)

        response = self.client.post(
            OPTIONS_URL, {"question": question_url(self.other_question), "label": "x"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("question", response.data)

        response = self.client.post(
            DEPENDENCIES_URL,
            {
                "question": question_url(self.question),
                "depends_on_question": question_url(self.other_question),
                "operator": "not_empty",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("depends_on_question", response.data)
        self.assertFalse(checklist_models.QuestionDependency.objects.exists())

    def test_a_condition_reads_only_an_earlier_steps_form(self):
        # Both forms are the call's own; the review comes after this one's step.
        self.call.workflow_steps.filter(key="expert_review").update(is_enabled=True)
        second = self.own_step_form(self.call, "Second review", "expert_review")
        later = checklist_factories.QuestionFactory(checklist=second)

        def depend(question, source):
            return self.client.post(
                DEPENDENCIES_URL,
                {
                    "question": question_url(question),
                    "depends_on_question": question_url(source),
                    "operator": "not_empty",
                },
                format="json",
            )

        # The test client of DRF, unlike that of Django, keeps the user it signs in.
        signed_in = self.client.handler._force_user  # ty: ignore[missing-attribute]
        for user in (signed_in, self.staff):
            self.client.force_authenticate(user)
            response = depend(self.question, later)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("does not come before", str(response.data))
        self.assertFalse(checklist_models.QuestionDependency.objects.exists())

    def test_a_condition_on_a_form_no_call_links_is_for_staff(self):
        # Two templates: no call says which comes first.
        first = checklist_factories.QuestionFactory()
        second = checklist_factories.QuestionFactory()
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            DEPENDENCIES_URL,
            {
                "question": question_url(first),
                "depends_on_question": question_url(second),
                "operator": "not_empty",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_nothing_moves_to_another_of_the_calls_forms(self):
        # Its conditions, or a group's questions, would span two forms.
        second = self.own_step_form(self.call, "Second review", "expert_review")
        group = checklist_factories.QuestionFactory(
            checklist=self.form, question_type=QuestionTypes.REPEATING_GROUP
        )
        checklist_factories.QuestionFactory(checklist=self.form, parent=group)
        moves = (
            (question_url(self.question), {"checklist": checklist_url(second)}),
            (question_url(group), {"checklist": checklist_url(second)}),
        )
        for url, change in moves:
            response = self.client.patch(url, change)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, url)
        self.assertFalse(second.questions.exists())

        self.client.force_authenticate(self.staff)
        response = self.client.patch(*moves[0])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_question_another_form_depends_on_is_left_to_staff(self):
        # Deleting it would delete the other form's condition too.
        dependent = checklist_factories.QuestionFactory(
            checklist=self.step_form("Shared review")
        )
        checklist_models.QuestionDependency.objects.create(
            question=dependent,
            depends_on_question=self.question,
            operator="not_empty",
            required_answer_value=[],
        )
        response = self.client.delete(question_url(self.question))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            checklist_models.QuestionDependency.objects.filter(
                question=dependent
            ).exists()
        )

        self.client.force_authenticate(self.staff)
        response = self.client.delete(question_url(self.question))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_call_manager_copies_a_question_of_their_form(self):
        url = question_url(self.question) + "duplicate/"
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self.form.questions.count(), 2)

        response = self.client.post(question_url(self.other_question) + "duplicate/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Once the form has answers, a copy must not add a required question.
        checklist_factories.AnswerFactory(question=self.question)
        self.question.required = True
        self.question.save(update_fields=["required"])
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.form.questions.count(), 2)

    def test_a_question_with_a_condition_on_another_form_is_copied_by_staff(self):
        # The copy would keep the condition: one form's on another's question.
        elsewhere = checklist_factories.QuestionFactory(
            checklist=self.step_form("Shared review")
        )
        checklist_models.QuestionDependency.objects.create(
            question=self.question,
            depends_on_question=elsewhere,
            operator="not_empty",
            required_answer_value=[],
        )
        url = question_url(self.question) + "duplicate/"
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.form.questions.count(), 1)

        self.client.force_authenticate(self.staff)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_condition_on_another_forms_question_is_not_shown(self):
        # Staff may make one; it names the other form's question.
        elsewhere = checklist_factories.QuestionFactory(
            checklist=self.step_form(
                "Another organisation's review", structure_factories.CustomerFactory()
            )
        )
        dependency = checklist_models.QuestionDependency.objects.create(
            question=self.question,
            depends_on_question=elsewhere,
            operator="not_empty",
            required_answer_value=[],
        )
        response = self.client.get(DEPENDENCIES_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])
        url = checklist_factories.QuestionDependencyFactory.get_admin_url(dependency)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.staff)
        self.assertEqual(len(self.client.get(DEPENDENCIES_URL).data), 1)

    def test_creating_deleting_and_moving_forms_stay_with_staff(self):
        response = self.client.post(
            CHECKLISTS_URL,
            {"name": "New", "checklist_type": ChecklistTypes.WORKFLOW_STEP},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.delete(checklist_url(self.form))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        for change in (
            {"checklist_type": ChecklistTypes.PROPOSAL_COMPLIANCE},
            {"customer": None},
            {"customer": structure_factories.CustomerFactory().uuid.hex},
        ):
            response = self.client.patch(
                checklist_url(self.form), change, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, change)
        self.form.refresh_from_db()
        self.assertEqual(self.form.checklist_type, ChecklistTypes.WORKFLOW_STEP)
        self.assertEqual(self.form.organization, self.customer)

        # Sending them unchanged, as a whole form does, is no change.
        response = self.client.put(
            checklist_url(self.form),
            {
                "name": "Renamed",
                "checklist_type": ChecklistTypes.WORKFLOW_STEP,
                "customer": self.customer.uuid.hex,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


@override_config(PAT_ENABLED=True)
class OwnedFormTokenTest(OwnedFormsMixin, test.APITestCase):
    def token(self, scopes):
        self.call_manager.can_use_personal_access_tokens = True
        self.call_manager.save(update_fields=["can_use_personal_access_tokens"])
        expires_at = timezone.now() + timedelta(days=30)
        full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
        PersonalAccessToken.objects.create(
            user=self.call_manager,
            name="forms",
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=scopes,
            expires_at=expires_at,
        )
        return f"Bearer {full_token}"

    def test_token_edits_only_with_the_call_update_scope(self):
        self.client.credentials(
            HTTP_AUTHORIZATION=self.token([PermissionEnum.LIST_CALLS.value])
        )
        response = self.client.get(CHECKLISTS_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.credentials(
            HTTP_AUTHORIZATION=self.token([PermissionEnum.UPDATE_CALL.value])
        )
        self.assertEqual(self.names(self.client.get(CHECKLISTS_URL)), {"Own review"})


class OwnedFormAttachTest(OwnedFormsMixin, test.APITestCase):
    def attach_to_step(self, user, call, form, key="administrative_check"):
        self.client.force_authenticate(user)
        step = call.workflow_steps.get(key=key)
        return self.client.patch(
            factories.CallWorkflowStepFactory.get_url(call, step),
            {"checklist": form.uuid.hex},
        )

    def test_another_calls_form_cannot_be_attached_to_a_step(self):
        for user in (self.other_manager, self.staff):
            response = self.attach_to_step(user, self.other_call, self.form)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("another call", str(response.data["checklist"]))
        self.client.force_authenticate(self.other_manager)
        response = self.client.post(
            factories.CallWorkflowStepFactory.get_list_url(self.other_call),
            {
                "name": "Extra review",
                "kind": "assessment",
                "checklist": self.form.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_call_attaches_its_own_form_to_another_of_its_steps(self):
        response = self.attach_to_step(
            self.other_manager, self.other_call, self.other_form, "expert_review"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_an_archived_calls_form_is_free_again(self):
        models.Call.objects.filter(pk=self.other_call.pk).update(
            state=CallStates.ARCHIVED
        )
        self.client.force_authenticate(self.call_manager)
        offered = self.names(
            self.client.get(STEP_FORMS_URL, {"call_uuid": self.call.uuid.hex})
        )
        self.assertIn("Other review", offered)
        response = self.attach_to_step(
            self.call_manager, self.call, self.other_form, "expert_review"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        # Activated again, the call finds its form used by another one.
        models.Call.objects.filter(pk=self.other_call.pk).update(
            state=CallStates.ACTIVE
        )
        self.client.force_authenticate(self.other_manager)
        self.assert_read_only(self.other_form, self.other_question)

    def test_a_duplicate_keeps_the_form_it_was_copied_with(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        response = self.attach_to_step(self.staff, copy, self.form)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Once let go, it is the source call's again.
        response = self.attach_to_step(self.staff, copy, self.step_form("Shared"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.attach_to_step(self.staff, copy, self.form)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_another_calls_compliance_form_is_refused(self):
        compliance = checklist_factories.ChecklistFactory(
            name="Own compliance",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=compliance)
        self.client.force_authenticate(self.other_manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(self.other_call),
            {"compliance_checklist": compliance.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another call", str(response.data["compliance_checklist"]))


class OwnedFormPickerTest(OwnedFormsMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.shared = self.step_form("Shared review")

    def step_forms(self, user, **params):
        self.client.force_authenticate(user)
        return self.names(self.client.get(STEP_FORMS_URL, params))

    def test_call_manager_is_offered_only_their_calls_forms(self):
        self.assertEqual(
            self.step_forms(self.call_manager), {"Shared review", "Own review"}
        )

    def test_without_a_call_staff_and_organizers_are_offered_every_form(self):
        for user in (self.staff, self.fixture.call_organizer_user):
            self.assertEqual(
                self.step_forms(user),
                {"Shared review", "Own review", "Other review"},
            )

    def test_a_call_is_offered_its_own_forms_and_no_other_calls(self):
        for user in (self.staff, self.fixture.call_organizer_user):
            self.assertEqual(
                self.step_forms(user, call_uuid=self.other_call.uuid.hex),
                {"Shared review", "Other review"},
            )
        # A call the caller does not configure brings its forms nowhere.
        self.assertEqual(
            self.step_forms(self.call_manager, call_uuid=self.other_call.uuid.hex),
            {"Shared review"},
        )

    def owned(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {item["name"]: item["owned_by_call"] for item in response.data}

    def test_the_calls_own_forms_are_told_from_the_shared_ones(self):
        # An archived call's form is offered again, but not as this call's.
        archived = factories.CallFactory(
            manager=self.fixture.manager, state=CallStates.ARCHIVED
        )
        self.own_step_form(archived, "Archived review")
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.owned(
                self.client.get(STEP_FORMS_URL, {"call_uuid": self.call.uuid.hex})
            ),
            {"Shared review": False, "Own review": True, "Archived review": False},
        )

    def test_a_form_a_duplicate_uses_too_is_not_the_calls_own(self):
        # Only staff edit it now, so the pickers offer the call a copy.
        utils.duplicate_call(self.call, "Copy", self.staff)
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.owned(
                self.client.get(STEP_FORMS_URL, {"call_uuid": self.call.uuid.hex})
            ),
            {"Shared review": False, "Own review": False},
        )

    def test_another_application_form_user_makes_it_not_the_calls_own(self):
        compliance = checklist_factories.ChecklistFactory(
            name="Own compliance",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=compliance)
        url = factories.CallFactory.get_protected_list_url(
            "available_compliance_checklists"
        )
        params = {
            "customer_uuid": self.customer.uuid.hex,
            "call_uuid": self.call.uuid.hex,
        }
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.owned(self.client.get(url, params)), {"Own compliance": True}
        )
        # Its own application form too, as a duplicate leaves it.
        self.other_call.compliance_checklist = compliance
        self.other_call.save(update_fields=["compliance_checklist"])
        self.assertEqual(
            self.owned(self.client.get(url, params)), {"Own compliance": False}
        )

    def test_a_form_used_twice_by_the_call_itself_stays_its_own(self):
        self.call.compliance_checklist = self.form
        self.call.save(update_fields=["compliance_checklist"])
        step = self.call.workflow_steps.exclude(key="administrative_check").first()
        step.checklist = self.form
        step.save(update_fields=["checklist"])
        self.client.force_authenticate(self.call_manager)
        self.assertTrue(
            self.owned(
                self.client.get(STEP_FORMS_URL, {"call_uuid": self.call.uuid.hex})
            )["Own review"]
        )

    def test_a_call_the_caller_does_not_configure_marks_nothing(self):
        # An archived call's form is offered to every call, its owner's
        # name included; only those who configure that call learn it is
        # the call's own.
        archived = factories.CallFactory(
            manager=self.fixture.manager, state=CallStates.ARCHIVED
        )
        self.own_step_form(archived, "Archived review")
        params = {"call_uuid": archived.uuid.hex}
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.owned(self.client.get(STEP_FORMS_URL, params))["Archived review"],
            False,
        )
        self.client.force_authenticate(self.staff)
        self.assertEqual(
            self.owned(self.client.get(STEP_FORMS_URL, params))["Archived review"],
            True,
        )

    def test_without_a_call_no_form_is_the_calls_own(self):
        self.client.force_authenticate(self.call_manager)
        self.assertEqual(
            self.owned(self.client.get(STEP_FORMS_URL)),
            {"Shared review": False, "Own review": False},
        )

    def test_malformed_call_is_refused(self):
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(STEP_FORMS_URL, {"call_uuid": "nope"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_compliance_forms_offered_for_a_call(self):
        for call, name in ((self.call, "Own"), (self.other_call, "Other")):
            form = checklist_factories.ChecklistFactory(
                name=f"{name} compliance",
                checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
                organization=self.customer,
            )
            models.CallOwnedForm.objects.create(call=call, checklist=form)
        self.client.force_authenticate(self.fixture.call_organizer_user)
        url = factories.CallFactory.get_protected_list_url(
            "available_compliance_checklists"
        )
        params = {"customer_uuid": self.customer.uuid.hex}
        self.assertEqual(
            self.names(self.client.get(url, params)),
            {"Own compliance", "Other compliance"},
        )
        self.assertEqual(
            self.names(
                self.client.get(url, {**params, "call_uuid": self.call.uuid.hex})
            ),
            {"Own compliance"},
        )

    def test_compliance_forms_tell_the_calls_own(self):
        own = checklist_factories.ChecklistFactory(
            name="Own compliance",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=own)
        checklist_factories.ChecklistFactory(
            name="Shared compliance",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
        )
        self.client.force_authenticate(self.call_manager)
        url = factories.CallFactory.get_protected_list_url(
            "available_compliance_checklists"
        )
        params = {"customer_uuid": self.customer.uuid.hex}
        self.assertEqual(
            self.owned(
                self.client.get(url, {**params, "call_uuid": self.call.uuid.hex})
            ),
            {"Own compliance": True, "Shared compliance": False},
        )
        self.assertEqual(
            self.owned(self.client.get(url, params)),
            {"Own compliance": False, "Shared compliance": False},
        )


class OwnedFormImportTest(OwnedFormsMixin, test.APITestCase):
    def document(self, form_name, definition=False):
        data, _ = call_transfer.export_call(self.other_call)
        data.pop("checklists", None)
        for step in data["workflow_steps"]:
            step["checklist"] = None
        step = next(
            s for s in data["workflow_steps"] if s["key"] == "administrative_check"
        )
        step["checklist"] = {
            "name": form_name,
            "checklist_type": ChecklistTypes.WORKFLOW_STEP,
        }
        data["compliance_checklist"] = None
        if definition:
            data["checklists"] = [
                {
                    "name": form_name,
                    "checklist_type": ChecklistTypes.WORKFLOW_STEP,
                    "description": "",
                    "questions": [],
                }
            ]
        return data

    def import_(self, data):
        self.client.force_authenticate(self.fixture.call_organizer_user)
        response = self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {"manager": self.fixture.manager.uuid.hex, "call_data": data},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        call = models.Call.objects.get(uuid=response.data["call_uuid"])
        form = call.workflow_steps.get(key="administrative_check").checklist
        return call, form, response.data["warnings"]

    def test_a_form_the_import_defines_is_the_calls_own(self):
        call, form, _ = self.import_(self.document("Brand new form", True))
        self.assertEqual(form.call_ownership.call, call)
        manager = structure_factories.UserFactory()
        call.add_user(manager, CallRole.MANAGER)
        self.client.force_authenticate(manager)
        self.assertEqual(
            self.names(self.client.get(CHECKLISTS_URL)), {"Brand new form"}
        )

    def test_another_calls_form_is_not_bound_by_name(self):
        _, form, warnings = self.import_(self.document("Own review"))
        self.assertIsNone(form)
        self.assertEqual(
            warnings,
            [
                "Workflow step checklist 'Own review' was not found on this "
                "portal, skipped."
            ],
        )

    def test_an_archived_calls_form_is_bound_by_name(self):
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.ARCHIVED)
        _, form, warnings = self.import_(self.document("Own review"))
        self.assertEqual(form, self.form)
        self.assertEqual(warnings, [])

    def test_a_dry_runs_copy_uses_the_calls_own_forms(self):
        # The copy is an import of the call's export, which names the
        # application form rather than defining it.
        compliance = checklist_factories.ChecklistFactory(
            name="Own compliance",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        models.Call.objects.filter(pk=self.call.pk).update(
            compliance_checklist=compliance
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=compliance)
        self.call.refresh_from_db()
        the_run, _ = dry_run.replay(self.call, {"actions": []}, {}, float("inf"))
        self.assertNotEqual(the_run.call, self.call)
        self.assertEqual(the_run.call.compliance_checklist, compliance)


class OwnSingleCallFormsMigrationTest(test.APITestCase):
    def setUp(self):
        self.historical_apps = ProjectState.from_apps(apps).apps
        self.fixture = fixtures.ProposalFixture()
        self.customer = self.fixture.customer
        self.call = self.fixture.call
        self.second_call = factories.CallFactory(manager=self.fixture.manager)
        self.foreign_call = factories.CallFactory()

    def form(self, organization, *uses, kind=ChecklistTypes.WORKFLOW_STEP):
        form = checklist_factories.ChecklistFactory(
            checklist_type=kind, organization=organization
        )
        for call, key in uses:
            if key is None:
                models.Call.objects.filter(pk=call.pk).update(compliance_checklist=form)
            else:
                call.workflow_steps.filter(key=key).update(checklist=form)
        return form

    def migrate(self):
        migration.own_single_call_forms(self.historical_apps, None)

    def test_only_an_organisations_form_one_of_its_calls_alone_uses_is_owned(self):
        one_step = self.form(self.customer, (self.call, "administrative_check"))
        compliance_and_step = self.form(
            self.customer,
            (self.call, "expert_review"),
            (self.call, None),
            kind=ChecklistTypes.PROPOSAL_COMPLIANCE,
        )
        two_calls = self.form(
            self.customer,
            (self.second_call, "administrative_check"),
            (self.second_call, None),
            (self.call, "technical_assessment"),
        )
        portal_wide = self.form(None, (self.second_call, "expert_review"))
        other_organisation = self.form(
            self.customer, (self.foreign_call, "administrative_check")
        )
        unused = self.form(self.customer)

        self.migrate()
        self.migrate()  # idempotent

        owners = dict(
            models.CallOwnedForm.objects.values_list("checklist_id", "call_id")
        )
        self.assertEqual(owners.get(one_step.pk), self.call.pk)
        self.assertEqual(owners.get(compliance_and_step.pk), self.call.pk)
        for form in (two_calls, portal_wide, other_organisation, unused):
            self.assertNotIn(form.pk, owners)
