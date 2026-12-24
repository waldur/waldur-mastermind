"""A workflow step starts a form of its call's own: a copy of a template or
of a step's form, or a blank one (waldur-mastermind#1664)."""

from unittest import mock

from rest_framework import serializers, status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import error_detail
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, permissions, utils
from waldur_mastermind.proposal.enums import CallStates, WorkflowStepInstanceStatuses
from waldur_mastermind.proposal.tests import factories, fixtures


def step_form(name, organization=None):
    return checklist_factories.ChecklistFactory(
        name=name,
        checklist_type=ChecklistTypes.WORKFLOW_STEP,
        organization=organization,
    )


def own_form(call, name):
    form = step_form(name, call.manager.customer)
    models.CallOwnedForm.objects.create(call=call, checklist=form)
    return form


class StartStepFormTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.customer = self.fixture.customer
        self.call = factories.CallFactory(
            manager=self.fixture.manager, state=CallStates.ACTIVE
        )
        self.call_manager = structure_factories.UserFactory()
        self.call.add_user(self.call_manager, CallRole.MANAGER)
        self.step = factories.CallWorkflowStepFactory(
            call=self.call, key="step_a", name="Step A", order=50
        )
        self.other_step = factories.CallWorkflowStepFactory(
            call=self.call, key="step_b", name="Step B", order=51
        )

        self.template = step_form("Portal step template")
        self.section = checklist_factories.QuestionFactory(
            checklist=self.template,
            question_type=QuestionTypes.SECTION,
            description="Assessment",
            order=1,
        )
        self.choice = checklist_factories.QuestionFactory(
            checklist=self.template,
            question_type=QuestionTypes.SINGLE_SELECT,
            description="Is it feasible?",
            section=self.section,
            order=2,
        )
        self.yes = checklist_factories.QuestionOptionFactory(
            question=self.choice, label="Yes"
        )
        self.details = checklist_factories.QuestionFactory(
            checklist=self.template, description="Why?", order=3
        )
        checklist_factories.QuestionDependencyFactory(
            question=self.details,
            depends_on_question=self.choice,
            required_answer_value=[str(self.yes.uuid)],
        )

        # A step of another call of the organisation, with its own form.
        self.other_call = factories.CallFactory(manager=self.fixture.manager)
        self.other_call.add_user(self.call_manager, CallRole.MANAGER)
        self.other_call_form = own_form(self.other_call, "Other call step form")
        checklist_factories.QuestionFactory(
            checklist=self.other_call_form, description="Other question"
        )
        self.other_call_step = factories.CallWorkflowStepFactory(
            call=self.other_call,
            key="step_x",
            order=50,
            checklist=self.other_call_form,
        )

    def url(self, step=None, call=None):
        step = step or self.step
        return (
            factories.CallWorkflowStepFactory.get_url(call or step.call, step)
            + "start_form/"
        )

    def start(self, user=None, target=None, **payload):
        self.client.force_authenticate(user or self.call_manager)
        payload.setdefault("name", "Our step form")
        return self.client.post(self.url(target), payload)

    def step_own_form(self, step=None):
        step = step or self.step
        step.refresh_from_db()
        form = step.checklist
        assert form is not None
        self.assertTrue(
            models.CallOwnedForm.objects.filter(call=self.call, checklist=form).exists()
        )
        self.assertEqual(form.organization, self.customer)
        return form

    def reach(self, step):
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.call)
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal,
            call_step=step,
            step=step.key,
            order=step.order,
            status=WorkflowStepInstanceStatuses.ACTIVE,
        )

    # Sources

    def test_template_is_copied_with_sections_options_and_conditions(self):
        response = self.start(source="template", checklist=self.template.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.step_own_form()
        self.assertNotEqual(form, self.template)
        self.assertEqual(form.name, "Our step form")
        self.assertEqual(form.checklist_type, ChecklistTypes.WORKFLOW_STEP)
        self.assertEqual(response.data["checklist_name"], "Our step form")
        self.assertFalse(response.data["checklist_shared"])
        questions = {q.description: q for q in form.questions.all()}
        self.assertEqual(set(questions), {"Assessment", "Is it feasible?", "Why?"})
        choice = questions["Is it feasible?"]
        self.assertEqual(choice.section, questions["Assessment"])
        option = choice.question_options.get()
        self.assertEqual(option.label, "Yes")
        dependency = questions["Why?"].dependencies.get()
        self.assertEqual(dependency.depends_on_question, choice)
        self.assertEqual(dependency.required_answer_value, [str(option.uuid)])

    def test_copy_and_source_change_independently(self):
        self.start(source="template", checklist=self.template.uuid.hex)
        copy = self.step_own_form().questions.get(description="Why?")
        copy.description = "Changed in the copy"
        copy.save()
        self.details.refresh_from_db()
        self.assertEqual(self.details.description, "Why?")
        self.details.description = "Changed in the source"
        self.details.save()
        copy.refresh_from_db()
        self.assertEqual(copy.description, "Changed in the copy")

    def test_answers_are_never_copied(self):
        checklist_factories.AnswerFactory(question=self.details)
        self.start(source="template", checklist=self.template.uuid.hex)
        form = self.step_own_form()
        self.assertFalse(
            checklist_models.Answer.objects.filter(question__checklist=form).exists()
        )

    def test_step_of_another_call_is_copied(self):
        response = self.start(source="step", step=self.other_call_step.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.step_own_form()
        self.assertNotEqual(form, self.other_call_form)
        self.assertEqual(
            list(form.questions.values_list("description", flat=True)),
            ["Other question"],
        )
        self.other_call_step.refresh_from_db()
        self.assertEqual(self.other_call_step.checklist, self.other_call_form)

    def test_blank_form(self):
        response = self.start(source="blank")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.step_own_form()
        self.assertEqual(form.checklist_type, ChecklistTypes.WORKFLOW_STEP)
        self.assertFalse(form.questions.exists())

    def test_staff_may_start_a_form(self):
        response = self.start(user=self.fixture.staff, source="blank")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_taken_name_gets_the_calls_name(self):
        step_form("Our step form")
        self.start(source="blank")
        self.assertEqual(
            self.step_own_form().name, f"Our step form ({self.call.name[:60]})"
        )

    # Refusals

    def test_user_without_call_update_is_refused(self):
        outsider = structure_factories.UserFactory()
        response = self.start(user=outsider, source="blank")
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.step.refresh_from_db()
        self.assertIsNone(self.step.checklist)

    def test_call_reviewer_is_refused(self):
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        response = self.start(user=reviewer, source="blank")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.step.refresh_from_db()
        self.assertIsNone(self.step.checklist)

    def test_step_of_a_call_the_user_may_not_update_is_refused(self):
        stranger_call = factories.CallFactory(manager=self.fixture.manager)
        stranger_step = factories.CallWorkflowStepFactory(
            call=stranger_call,
            key="step_y",
            order=50,
            checklist=own_form(stranger_call, "Stranger form"),
        )
        response = self.start(source="step", step=stranger_step.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)

    def test_template_of_another_organisation_is_refused(self):
        foreign = step_form("Foreign", structure_factories.CustomerFactory())
        response = self.start(
            user=self.fixture.staff, source="template", checklist=foreign.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklist", response.data)

    def test_step_of_another_organisation_is_refused(self):
        foreign_call = factories.CallFactory()
        foreign_step = factories.CallWorkflowStepFactory(
            call=foreign_call,
            key="step_z",
            order=50,
            checklist=own_form(foreign_call, "Foreign step form"),
        )
        response = self.start(
            user=self.fixture.staff, source="step", step=foreign_step.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)

    def test_another_calls_own_form_is_refused_as_template(self):
        response = self.start(
            source="template", checklist=self.other_call_form.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklist", response.data)

    def test_missing_source_object_is_refused(self):
        self.assertIn("checklist", self.start(source="template").data)
        self.assertIn("step", self.start(source="step").data)
        response = self.start(source="step", step=self.other_step.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)

    def test_reached_step_is_refused(self):
        self.reach(self.step)
        response = self.start(source="blank")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Proposals have reached this step", str(response.data))
        self.step.refresh_from_db()
        self.assertIsNone(self.step.checklist)

    def test_archived_call_is_refused(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save(update_fields=["state"])
        response = self.start(user=self.fixture.staff, source="blank")
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_unknown_step_is_404(self):
        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            self.url(self.other_call_step, call=self.call),
            {"source": "blank", "name": "X"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    # Replacing

    def test_replacing_needs_confirmation(self):
        current = own_form(self.call, "Current")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("replace", response.data)
        self.step.refresh_from_db()
        self.assertEqual(self.step.checklist, current)

    def test_own_unused_form_is_deleted_on_replace(self):
        current = own_form(self.call, "Current")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank", replace=True, name="Current")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(
            checklist_models.Checklist.objects.filter(pk=current.pk).exists()
        )
        # The replaced form freed its name.
        self.assertEqual(self.step_own_form().name, "Current")

    def test_shared_form_is_only_detached_and_copied_for_the_step(self):
        self.step.checklist = self.template
        self.step.save(update_fields=["checklist"])
        response = self.start(
            source="step", step=self.step.uuid.hex, replace=True, name="Our copy"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=self.template.pk).exists()
        )
        form = self.step_own_form()
        self.assertNotEqual(form, self.template)
        self.assertEqual(form.questions.count(), self.template.questions.count())

    def test_copy_is_a_step_form_whatever_its_source(self):
        # A step may use a form of another kind, set in its settings.
        source = own_form(self.call, "Application kind")
        source.checklist_type = ChecklistTypes.PROPOSAL_COMPLIANCE
        source.save(update_fields=["checklist_type"])
        self.other_step.checklist = source
        self.other_step.save(update_fields=["checklist"])
        response = self.start(source="step", step=self.other_step.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.step_own_form().checklist_type, ChecklistTypes.WORKFLOW_STEP
        )

    def test_form_two_steps_share_is_split(self):
        shared = own_form(self.call, "Two steps")
        for step in (self.step, self.other_step):
            step.checklist = shared
            step.save(update_fields=["checklist"])
        response = self.start(
            source="step", step=self.step.uuid.hex, replace=True, name="Step A form"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.other_step.refresh_from_db()
        self.assertEqual(self.other_step.checklist, shared)
        self.assertNotEqual(self.step_own_form(), shared)

    def test_application_form_is_kept_when_a_step_stops_using_it(self):
        current = own_form(self.call, "Also applying")
        self.call.compliance_checklist = current
        self.call.save(update_fields=["compliance_checklist"])
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank", replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotEqual(self.step_own_form(), current)
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=current.pk).exists()
        )

    def test_own_form_another_call_uses_is_only_detached(self):
        current = own_form(self.call, "Lent out")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        factories.CallWorkflowStepFactory(
            call=self.other_call, key="lent", order=1, checklist=current
        )
        response = self.start(source="blank", replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotEqual(self.step_own_form(), current)
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=current.pk).exists()
        )

    def test_form_with_answers_on_a_pending_step_is_only_detached(self):
        # Staff and the call's managers may fill a step's form before
        # proposals reach the step: replacing it keeps those answers.
        current = own_form(self.call, "Answered early")
        question = checklist_factories.QuestionFactory(checklist=current)
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.call)
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal,
            call_step=self.step,
            step=self.step.key,
            order=self.step.order,
            status=WorkflowStepInstanceStatuses.PENDING,
        )
        completion = factories.contribution_completion(
            proposal, self.step.key, self.call_manager
        )
        answer = checklist_factories.AnswerFactory(
            completion=completion, question=question, user=self.call_manager
        )
        response = self.start(source="blank", replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotEqual(self.step_own_form(), current)
        self.assertTrue(checklist_models.Answer.objects.filter(pk=answer.pk).exists())

    def test_form_changed_meanwhile_changes_nothing(self):
        current = own_form(self.call, "Current")
        with self.assertRaises(serializers.ValidationError) as caught:
            utils.start_step_form(self.step, None, "Late", current.pk)
        self.assertIn(
            "changed meanwhile", str(error_detail(caught.exception)["replacing"])
        )
        self.step.refresh_from_db()
        self.assertIsNone(self.step.checklist)

    # The form the user agreed to replace (waldur-mastermind#1666)

    def test_stale_replacing_is_refused_and_changes_nothing(self):
        # The page showed one form; another tab set this one meanwhile.
        seen = own_form(self.call, "Seen")
        current = own_form(self.call, "Set meanwhile")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank", replace=True, replacing=seen.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("changed meanwhile", str(response.data["replacing"]))
        self.step.refresh_from_db()
        self.assertEqual(self.step.checklist, current)
        self.assertEqual(
            checklist_models.Checklist.objects.filter(
                pk__in=[seen.pk, current.pk]
            ).count(),
            2,
        )

    def test_matching_replacing_replaces(self):
        current = own_form(self.call, "Current")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank", replace=True, replacing=current.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotEqual(self.step_own_form(), current)
        self.assertFalse(
            checklist_models.Checklist.objects.filter(pk=current.pk).exists()
        )

    def test_null_replacing_is_refused_once_the_step_has_a_form(self):
        current = own_form(self.call, "Set meanwhile")
        self.step.checklist = current
        self.step.save(update_fields=["checklist"])
        response = self.start(source="blank", replace=True, replacing=None)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("changed meanwhile", str(response.data["replacing"]))
        self.step.refresh_from_db()
        self.assertEqual(self.step.checklist, current)

    def test_null_replacing_starts_the_first_form(self):
        response = self.start(source="blank", replacing=None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.step_own_form()


class StepFormFlagsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = factories.CallFactory(
            manager=self.fixture.manager, state=CallStates.ACTIVE
        )
        self.own = factories.CallWorkflowStepFactory(
            call=self.call,
            key="own",
            order=50,
            checklist=own_form(self.call, "Own"),
        )
        self.shared = factories.CallWorkflowStepFactory(
            call=self.call, key="shared", order=51, checklist=step_form("Portal")
        )
        self.reached = factories.CallWorkflowStepFactory(
            call=self.call, key="reached", order=52
        )
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.call)
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal,
            call_step=self.reached,
            step=self.reached.key,
            order=52,
            status=WorkflowStepInstanceStatuses.COMPLETED,
        )
        self.client.force_authenticate(self.fixture.staff)

    def steps(self):
        response = self.client.get(
            factories.CallWorkflowStepFactory.get_list_url(self.call)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {step["key"]: step for step in response.data}

    def test_flags(self):
        steps = self.steps()
        self.assertIs(steps["own"]["checklist_shared"], False)
        self.assertIs(steps["shared"]["checklist_shared"], True)
        self.assertIsNone(steps["reached"]["checklist_shared"])
        self.assertIs(steps["reached"]["checklist_locked"], True)
        self.assertIs(steps["own"]["checklist_locked"], False)

    def test_own_form_another_call_uses_is_shared(self):
        other = factories.CallFactory(manager=self.fixture.manager)
        factories.CallWorkflowStepFactory(
            call=other, key="borrowed", order=50, checklist=self.own.checklist
        )
        self.assertIs(self.steps()["own"]["checklist_shared"], True)

    def test_flags_are_read_once_per_call(self):
        with (
            mock.patch.object(
                utils, "reached_steps", wraps=utils.reached_steps
            ) as reached,
            mock.patch.object(
                permissions,
                "unshared_own_form_ids",
                wraps=permissions.unshared_own_form_ids,
            ) as unshared,
        ):
            self.steps()
        self.assertEqual(reached.call_count, 1)
        self.assertEqual(unshared.call_count, 1)
