"""A step's form reading what an earlier step answered: a question shown on
such an answer, and one that starts from it.

The call runs a technical assessment per requested offering, a report by one
person, the applicant's own report and the allocation decision.
"""

import io
import json
import os
import tempfile
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.exceptions import ValidationError

from waldur_core.checklist import answered_changes
from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.demo_presets.management.commands import import_structure
from waldur_mastermind.proposal import (
    call_transfer,
    contributions,
    earlier_answers,
    models,
    my_tasks,
    utils,
    workflow_checks,
    workflow_diff,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ApplicantVisibilityTimings,
    ContributionOutcomes,
    ContributorSources,
    OutcomeSets,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)

Types = checklist_enums.QuestionTypes
SECRET = "Should they benchmark?"


def make_form(name):
    return checklist_factories.ChecklistFactory(
        name=name, checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
    )


def ask(form, text, question_type=Types.BOOLEAN, labels=(), **values):
    question = checklist_factories.QuestionFactory(
        checklist=form, description=text, question_type=question_type, **values
    )
    for order, label in enumerate(labels):
        checklist_models.QuestionOption.objects.create(
            question=question, label=label, order=order
        )
    return question


def show_when(question, source, value=True, operator="equals"):
    return checklist_models.QuestionDependency.objects.create(
        question=question,
        depends_on_question=source,
        required_answer_value=value,
        operator=operator,
    )


class EarlierAnswersBase(PerOfferingAssessmentBase):
    def setUp(self):
        super().setUp()
        self.benchmark = ask(self.checklist, SECRET, required=False)

        self.report_form = make_form("Consolidated report")
        self.score = ask(
            self.report_form, "Score", Types.SINGLE_SELECT, ("4", "5"), required=False
        )
        self.report = self._step(
            "report",
            StepKinds.ASSESSMENT,
            self.report_form,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        self.final_form = make_form("Final report")
        self.results = ask(
            self.final_form, "Benchmark results", Types.TEXT_INPUT, required=True
        )
        self.final = self._step(
            "final",
            StepKinds.APPLICANT_ACTION,
            self.final_form,
            completer=ResponsibleRoles.APPLICANT,
            outcome_set=OutcomeSets.SUBMITTED,
            checklist_required=True,
        )
        self.decision_form = make_form("Decision")
        self.decided = ask(
            self.decision_form,
            "Final score",
            Types.SINGLE_SELECT,
            ("5", "4"),
            required=False,
        )
        self.decision = self.call.workflow_steps.get(key="allocation_decision")
        self.decision.checklist = self.decision_form
        self.decision.save()

        self.call.refresh_from_db()
        self.proposal.workflow_step_instances.all().delete()
        workflow_service.create_step_instances(self.proposal)
        workflow_service.activate_first_step(self.proposal)
        self.proposal.refresh_from_db()
        self.instance = self.proposal.current_step

    def _step(self, key, kind, form, **values):
        order = self.call.workflow_steps.get(key="allocation_decision").order
        models.CallWorkflowStep.make_room(self.call.pk, order)
        return models.CallWorkflowStep.objects.create(
            call=self.call,
            key=key,
            name=key.title(),
            kind=kind,
            order=order,
            checklist=form,
            **values,
        )

    def _at(self, call_step):
        """The proposal's instance of ``call_step``, made its current one."""
        self.proposal.workflow_step_instances.filter(
            order__lt=call_step.order, status=WorkflowStepInstanceStatuses.ACTIVE
        ).update(status=WorkflowStepInstanceStatuses.COMPLETED)
        instance = self.proposal.workflow_step_instances.get(call_step=call_step)
        instance.status = WorkflowStepInstanceStatuses.ACTIVE
        instance.save()
        self.proposal.refresh_from_db()
        return instance

    def _assess(self, requested, value, submitted=True, slot=None):
        slot = slot or self.proposal.workflow_step_instances.get(
            call_step=self.call_step
        ).contributions.get(requested_offering=requested, is_additional=False)
        return self._fill(slot, self.benchmark, value, submitted)

    def _fill(self, slot, question, value, submitted=True):
        completion = slot.ensure_checklist_completion(question.checklist)
        checklist_models.Answer.objects.update_or_create(
            completion=completion,
            question=question,
            user=self.call_manager,
            defaults={"answer_data": value},
        )
        if submitted:
            slot.status = StepContributionStatuses.SUBMITTED
            slot.outcome = ContributionOutcomes.ACCEPTED
            slot.save()
        return slot

    def _report(self, label="5", submitted=True):
        instance = self.proposal.workflow_step_instances.get(call_step=self.report)
        slot, _ = models.StepContribution.objects.get_or_create(
            proposal_step=instance, contributor=self.call_manager
        )
        option = self.score.question_options.get(label=label)
        return self._fill(slot, self.score, [option.uuid.hex], submitted)

    def _form(self, user, call_step, **params):
        self.client.force_authenticate(user)
        response = self.client.get(
            self._url("step-checklist"),
            {"step_uuid": call_step.uuid.hex, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response

    def _shown(self, user, call_step):
        return [
            question["description"]
            for question in self._form(user, call_step).data["questions"]
        ]


class ConditionOnEarlierStepTest(EarlierAnswersBase):
    def setUp(self):
        super().setUp()
        self.dependency = show_when(self.results, self.benchmark)
        self.applicant = self.proposal.created_by

    def test_shown_when_any_offering_answers_so(self):
        self._assess(self.requested_a, False)
        self._assess(self.requested_b, True)
        self._at(self.final)
        self.assertEqual(self._shown(self.applicant, self.final), ["Benchmark results"])

    def test_hidden_when_no_offering_does(self):
        self._assess(self.requested_a, False)
        self._assess(self.requested_b, False)
        self._at(self.final)
        self.assertEqual(self._shown(self.applicant, self.final), [])

    def test_an_assessment_not_submitted_decides_nothing(self):
        self._assess(self.requested_a, True, submitted=False)
        self._at(self.final)
        self.assertEqual(self._shown(self.applicant, self.final), [])

    def test_an_additional_assessment_decides_nothing(self):
        self._assess(self.requested_a, False)
        slot = models.StepContribution.objects.create(
            proposal_step=self.instance,
            requested_offering=self.requested_a,
            contributor=self.manager_b,
            is_additional=True,
        )
        self._assess(self.requested_a, True, slot=slot)
        self._at(self.final)
        self.assertEqual(self._shown(self.applicant, self.final), [])

    def test_the_applicant_learns_only_whether_it_is_met(self):
        self._assess(self.requested_a, True)
        self._at(self.final)
        response = self._form(self.applicant, self.final, include_all="true")
        condition = response.data["questions"][0]["dependencies_info"]["conditions"][0]
        self.assertIs(condition["is_met"], True)
        self.assertIsNone(condition["required_value"])
        self.assertEqual(condition["operator"], "")
        self.assertNotIn(SECRET, response.content.decode())

    def test_a_condition_of_the_same_form_is_given_whole(self):
        follow_up = ask(self.final_form, "More", Types.TEXT_INPUT, required=False)
        show_when(follow_up, self.results, "yes")
        self._at(self.final)
        response = self._form(self.applicant, self.final, include_all="true")
        conditions = {
            question["description"]: question["dependencies_info"]["conditions"][0]
            for question in response.data["questions"]
        }
        self.assertIsNone(conditions["More"]["is_met"])
        self.assertEqual(conditions["More"]["required_value"], "yes")
        self.assertIs(conditions["Benchmark results"]["is_met"], False)

    def test_nothing_is_told_before_the_step_starts(self):
        self._assess(self.requested_a, True)
        response = self._form(self.applicant, self.final, include_all="true")
        condition = response.data["questions"][0]["dependencies_info"]["conditions"][0]
        self.assertIs(condition["is_met"], False)
        self.assertEqual(self._shown(self.applicant, self.final), [])

    def test_a_step_shown_at_results_publication_is_told_only_then(self):
        self.call_step.applicant_visibility_timing = (
            ApplicantVisibilityTimings.AT_RESULTS_PUBLICATION
        )
        self.call_step.save()
        self._assess(self.requested_a, True)
        self._at(self.final)
        with mock.patch.object(models.Proposal, "results_released", return_value=False):
            self.assertEqual(self._shown(self.applicant, self.final), [])
        with mock.patch.object(models.Proposal, "results_released", return_value=True):
            self.assertEqual(
                self._shown(self.applicant, self.final), ["Benchmark results"]
            )

    def test_a_question_an_answered_one_follows_is_not_deleted(self):
        self._assess(self.requested_a, True)
        self._at(self.final)
        self._submit_final_answer()
        with self.assertRaises(ValidationError):
            answered_changes.check_question_delete(self.benchmark)

    def test_a_form_saved_before_its_question_showed_is_not_complete(self):
        self._at(self.final)
        completion = checklist_models.ChecklistCompletion.objects.create(
            checklist=self.final_form,
            scope=models.StepContribution.objects.create(
                proposal_step=self.proposal.workflow_step_instances.get(
                    call_step=self.final
                ),
                contributor=self.applicant,
            ),
        )
        completion.update_completion_status()
        self.assertTrue(completion.is_completed)
        self._assess(self.requested_a, True)
        data = self._form(self.applicant, self.final).data["completion"]
        self.assertIs(data["is_completed"], False)
        self.assertEqual(len(data["unanswered_required_questions"]), 1)

    def test_contributions_to_a_step_look_an_answer_up_once(self):
        self._assess(self.requested_a, True)
        instance = self._at(self.final)

        def count(number):
            while instance.contributions.count() < number:
                models.StepContribution.objects.create(
                    proposal_step=instance,
                    contributor=structure_factories.UserFactory(),
                )
            rows = list(
                instance.contributions.select_related(
                    "proposal_step__call_step__checklist"
                )
            )
            with CaptureQueriesContext(connection) as queries:
                contributions.prefetch_answers(rows)
                for row in rows:
                    self.assertEqual(contributions.unanswered_required_count(row), 1)
            return len(queries)

        self.assertEqual(count(1), count(4))

    def _submit_final_answer(self):
        self.client.force_authenticate(self.applicant)
        response = self.client.post(
            self._url("submit-step-checklist-answers")
            + f"?step_uuid={self.final.uuid.hex}",
            [{"question_uuid": self.results.uuid.hex, "answer_data": "Fast"}],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _submit_final(self):
        instance = self._at(self.final)
        slot = models.StepContribution.objects.create(
            proposal_step=instance, contributor=self.applicant
        )
        return contributions.submit(slot, self.applicant)

    def test_a_required_question_shown_must_be_answered(self):
        self._assess(self.requested_a, True)
        with self.assertRaisesMessage(
            contributions.ContributionError, "1 required question is unanswered."
        ):
            self._submit_final()

    def test_a_required_question_hidden_need_not_be(self):
        self._assess(self.requested_a, False)
        self._submit_final()

    def test_progress_and_blocking_questions_agree(self):
        instance = self._at(self.final)
        for value, expected in ((True, 1), (False, 0)):
            self._assess(self.requested_a, value)
            progress = my_tasks._progress_of(
                self.final_form,
                None,
                list(self.final_form.get_visibility_questions()),
                instance,
            )
            self.assertEqual(progress.required, expected)
            self.assertEqual(
                contributions.unanswered_required_questions(instance).count(), expected
            )

    def test_the_answers_saved_count_the_question(self):
        self._assess(self.requested_a, True)
        self._at(self.final)
        self.client.force_authenticate(self.applicant)
        response = self.client.post(
            self._url("submit-step-checklist-answers")
            + f"?step_uuid={self.final.uuid.hex}",
            [{"question_uuid": self.results.uuid.hex, "answer_data": "Fast"}],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        completion = checklist_models.ChecklistCompletion.objects.get(
            checklist=self.final_form
        )
        self.assertTrue(completion.is_completed)
        progress = completion.get_progress()
        self.assertEqual(progress.visible_question_ids, {self.results.id})

    def test_an_application_answer_is_read(self):
        application = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        wants = ask(application, "Do you ask for the PCD?")
        self.call.compliance_checklist = application
        self.call.save()
        note = ask(self.checklist, "Mind the PCD", Types.INSTRUCTIONS, required=False)
        show_when(note, wants)
        self.assertNotIn("Mind the PCD", self._shown(self.manager_a, self.call_step))
        completion, _ = checklist_models.ChecklistCompletion.objects.get_or_create(
            scope_content_type=contributions.ContentType.objects.get_for_model(
                self.proposal
            ),
            scope_object_id=self.proposal.pk,
            checklist=application,
        )
        checklist_models.Answer.objects.create(
            completion=completion, question=wants, user=self.applicant, answer_data=True
        )
        self.assertIn("Mind the PCD", self._shown(self.manager_a, self.call_step))

    def test_a_per_offering_form_reads_its_own_offering(self):
        second_form = make_form("Second assessment")
        detail = ask(second_form, "Which benchmark?", Types.TEXT_INPUT)
        show_when(detail, self.benchmark)
        self.report.checklist = second_form
        self.report.contributor_source = ContributorSources.REQUESTED_OFFERING_TEAM
        self.report.per_requested_offering = True
        self.report.outcome_set = OutcomeSets.PER_OFFERING
        self.report.save()
        self._assess(self.requested_a, True)
        self._assess(self.requested_b, False)
        instance = self._at(self.report)
        # Before its slots exist, the form is no offering's.
        self.assertEqual(self._shown(self.manager_b, self.report), [])
        contributions.create_contributions(instance)
        self.assertEqual(self._shown(self.manager_a, self.report), ["Which benchmark?"])
        self.assertEqual(self._shown(self.manager_b, self.report), [])

    def test_a_source_hidden_in_its_own_form_decides_nothing(self):
        gate = ask(self.checklist, "Gate", required=False)
        show_when(self.benchmark, gate)
        self._assess(self.requested_a, True)
        self._at(self.final)
        self.assertEqual(self._shown(self.applicant, self.final), [])


class PrefillTest(EarlierAnswersBase):
    def setUp(self):
        super().setUp()
        self.decided.prefill_from = self.score
        self.decided.save()
        self.decision.input_steps.set([self.report])
        for instance in self.proposal.workflow_step_instances.filter(
            call_step=self.decision
        ):
            instance.input_steps.set([self.report])

    def _prefill(self, user=None):
        data = self._form(user or self.call_manager, self.decision).data
        return data["questions"][0]["prefill"]

    def test_starts_from_the_input_steps_answer(self):
        self._report("5")
        self._at(self.decision)
        option = self.decided.question_options.get(label="5")
        self.assertEqual(
            self._prefill(),
            {"answer_data": [option.uuid.hex], "step_name": "Report"},
        )
        self.assertFalse(
            checklist_models.Answer.objects.filter(question=self.decided).exists()
        )

    def test_a_saved_answer_is_kept(self):
        self._report("5")
        self._at(self.decision)
        option = self.decided.question_options.get(label="4")
        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            self._url("submit-step-checklist-answers")
            + f"?step_uuid={self.decision.uuid.hex}",
            [
                {
                    "question_uuid": self.decided.uuid.hex,
                    "answer_data": [option.uuid.hex],
                }
            ],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self._prefill())
        self.assertEqual(
            checklist_models.Answer.objects.get(question=self.score).answer_data,
            [self.score.question_options.get(label="5").uuid.hex],
        )

    def _save(self, answer_data, user=None):
        self.client.force_authenticate(user or self.call_manager)
        response = self.client.post(
            self._url("submit-step-checklist-answers")
            + f"?step_uuid={self.decision.uuid.hex}",
            [{"question_uuid": self.decided.uuid.hex, "answer_data": answer_data}],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_not_offered_again_once_saved_blank(self):
        self._report("5")
        self._at(self.decision)
        self.assertIsNotNone(self._prefill())
        self._save(None)
        self.assertIsNone(self._prefill())
        self.assertFalse(
            checklist_models.Answer.objects.filter(question=self.decided).exists()
        )

    def test_an_answer_taken_over_then_deleted_stays_blank(self):
        self._report("5")
        self._at(self.decision)
        option = self.decided.question_options.get(label="5")
        self._save([option.uuid.hex])
        self._save(None)
        self.assertIsNone(self._prefill())

    def test_an_answer_given_after_a_blank_one_is_kept(self):
        self._report("5")
        self._at(self.decision)
        self._save(None)
        option = self.decided.question_options.get(label="4")
        self._save([option.uuid.hex])
        self.assertEqual(
            checklist_models.Answer.objects.get(question=self.decided).answer_data,
            [option.uuid.hex],
        )
        completion = checklist_models.ChecklistCompletion.objects.get(
            answers__question=self.decided
        )
        self.assertFalse(completion.left_blank.exists())

    def test_nothing_before_the_step_starts(self):
        self._report("5")
        self.assertIsNone(self._prefill())

    def test_nothing_before_the_report_is_submitted(self):
        self._report("5", submitted=False)
        self._at(self.decision)
        self.assertIsNone(self._prefill())

    def test_nothing_without_a_matching_option(self):
        self.decided.question_options.filter(label="5").delete()
        self._report("5")
        self._at(self.decision)
        self.assertIsNone(self._prefill())

    def test_nothing_from_a_step_that_is_no_input(self):
        self.proposal.workflow_step_instances.get(
            call_step=self.decision
        ).input_steps.clear()
        self._report("5")
        self._at(self.decision)
        self.assertIsNone(self._prefill())


class SourceRulesTest(EarlierAnswersBase):
    def _error(self, step, source, for_prefill=False):
        step.refresh_from_db()
        return earlier_answers.source_error(
            self.call,
            earlier_answers.enabled_steps(self.call),
            step,
            source,
            for_prefill,
        )

    def test_an_earlier_step_is_a_source(self):
        self.assertIsNone(self._error(self.final, self.benchmark))
        self.assertIsNone(self._error(self.decision, self.score))

    def test_a_later_step_is_not(self):
        self.assertIn("does not come before", self._error(self.report, self.results))

    def test_another_forms_question_is_not(self):
        other = ask(make_form("Elsewhere"), "Unrelated")
        self.assertIn("no enabled step", self._error(self.final, other))

    def test_a_step_several_people_answer_is_not(self):
        self.report.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        self.report.save()
        self.assertIn("Several people", self._error(self.decision, self.score))

    def test_a_consolidated_report_may_share_the_individual_ones_form(self):
        self._step(
            "individual",
            StepKinds.ASSESSMENT,
            self.report_form,
            completer=ResponsibleRoles.CALL_MANAGER,
            contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
            outcome_set=OutcomeSets.REVIEWED,
        )
        self.assertIsNone(self._error(self.decision, self.score))

    def test_two_steps_with_the_form_are_ambiguous(self):
        self._step(
            "again",
            StepKinds.ASSESSMENT,
            self.report_form,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        self.assertIn("more than one step", self._error(self.decision, self.score))

    def test_a_prefill_needs_an_input_with_one_answer(self):
        self.assertIn("not among", self._error(self.decision, self.score, True))
        self.decision.input_steps.set([self.report, self.call_step])
        self.assertIsNone(self._error(self.decision, self.score, True))
        self.assertIn(
            "once per requested offering",
            self._error(self.decision, self.benchmark, True),
        )

    def test_a_step_run_once_per_round_has_no_answer(self):
        self.report.round_scoped = True
        error = earlier_answers.source_error(
            self.call,
            [self.call_step, self.report, self.final, self.decision],
            self.decision,
            self.score,
        )
        assert error is not None
        self.assertIn("runs once per round", error)

    def test_the_applicant_starts_from_nothing_they_do_not_read(self):
        self.final.input_steps.set([self.report])
        self.assertIn(
            "applicant does not read", self._error(self.final, self.score, True)
        )

    def _codes(self):
        return {
            finding["code"]: finding["message"]
            for finding in workflow_checks.check_call(self.call)
        }

    def test_the_calls_checks_report_a_source_that_moved_later(self):
        show_when(self.decided, self.score)
        self.assertNotIn("form_reads_unreadable_answer", self._codes())
        self.report.is_enabled = False
        self.report.save()
        self.assertIn("no enabled step", self._codes()["form_reads_unreadable_answer"])

    def test_the_calls_checks_warn_of_what_the_applicant_learns(self):
        show_when(self.results, self.benchmark)
        self.assertIn("applicant_question_shows_evaluation", self._codes())


class CarriedAlongTest(EarlierAnswersBase):
    def setUp(self):
        super().setUp()
        show_when(
            self.decided,
            self.score,
            [self.score.question_options.get(label="5").uuid.hex],
            "in",
        )
        self.decided.prefill_from = self.score
        self.decided.save()
        self.decision.input_steps.set([self.report])

    def _assert_carried(self, call):
        decision = call.workflow_steps.get(key="allocation_decision")
        report = call.workflow_steps.get(key="report")
        self.assertNotEqual(decision.checklist_id, self.decision_form.pk)
        question = decision.checklist.questions.get()
        source = report.checklist.questions.get()
        self.assertNotEqual(source.pk, self.score.pk)
        self.assertEqual(question.prefill_from, source)
        dependency = question.dependencies.get()
        self.assertEqual(dependency.depends_on_question, source)
        self.assertEqual(
            dependency.required_answer_value,
            [source.question_options.get(label="5").uuid.hex],
        )

    def test_a_duplicate_reads_its_own_forms(self):
        self._assert_carried(
            utils.duplicate_call(
                self.call, "Copy", self.fixture.staff, {"copy_forms": True}
            )
        )

    def test_a_duplicate_sharing_the_forms_keeps_them(self):
        copy = utils.duplicate_call(self.call, "Copy", self.fixture.staff)
        self.assertEqual(
            copy.workflow_steps.get(key="allocation_decision").checklist_id,
            self.decision_form.pk,
        )
        self.decided.refresh_from_db()
        self.assertEqual(self.decided.prefill_from, self.score)

    def test_an_imported_call_reads_its_own_forms(self):
        document, _ = call_transfer.export_call(self.call)
        call, _, warnings = call_transfer.import_call(
            document, self.call.manager, self.fixture.staff, name="Imported"
        )
        self.assertFalse([w for w in warnings if "earlier" in w or "prefill" in w])
        self._assert_carried(call)

    def _own(self, *forms):
        for form in forms:
            models.CallOwnedForm.objects.create(call=self.call, checklist=form)

    def test_replacing_a_form_by_its_copy_keeps_what_reads_it(self):
        self.proposal.delete()
        self._own(self.report_form, self.decision_form)
        step = utils.start_step_form(
            self.report, self.report_form, "Again", self.report_form.pk
        )
        source = step.checklist.questions.get()
        self.decided.refresh_from_db()
        self.assertEqual(self.decided.prefill_from, source)
        dependency = self.decided.dependencies.get()
        self.assertEqual(dependency.depends_on_question, source)
        self.assertEqual(
            dependency.required_answer_value,
            [source.question_options.get(label="5").uuid.hex],
        )
        self.assertFalse(
            checklist_models.Checklist.objects.filter(pk=self.report_form.pk).exists()
        )

    def test_a_form_still_read_is_not_deleted_with_its_conditions(self):
        self.proposal.delete()
        self._own(self.report_form, self.decision_form)
        step = utils.start_step_form(
            self.report, None, self.report_form.name, self.report_form.pk
        )
        self.assertNotEqual(step.checklist.name, self.report_form.name)
        self.assertEqual(self.decided.dependencies.count(), 1)
        self.assertIn(
            "form_reads_unreadable_answer",
            {f["code"] for f in workflow_checks.check_call(self.call)},
        )

    def _import_reading_application_form(self, change):
        """Warnings of importing the call, whose decision reads its application
        form, after ``change`` to that form's question on the portal."""
        application = checklist_factories.ChecklistFactory(
            name="Application",
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE,
        )
        area = ask(application, "Area", Types.SINGLE_SELECT, ("Physics", "Law"))
        self.call.compliance_checklist = application
        self.call.save()
        show_when(
            self.decided, area, [area.question_options.get(label="Law").uuid.hex], "in"
        )
        document, _ = call_transfer.export_call(self.call)
        change(area)
        call, _, warnings = call_transfer.import_call(
            document, self.call.manager, self.fixture.staff, name="Imported"
        )
        decision = call.workflow_steps.get(key="allocation_decision")
        self.assertEqual(decision.checklist.questions.get().dependencies.count(), 1)
        return " ".join(warnings)

    def test_an_import_skips_a_condition_on_an_option_that_is_gone(self):
        warnings = self._import_reading_application_form(
            lambda area: area.question_options.filter(label="Law").delete()
        )
        self.assertIn("no option", warnings)

    def test_an_import_skips_a_condition_on_another_question(self):
        warnings = self._import_reading_application_form(
            lambda area: checklist_models.Question.objects.filter(pk=area.pk).update(
                description="Country"
            )
        )
        self.assertIn("asks something else", warnings)

    def test_a_question_moved_in_the_source_form_changes_no_reader(self):
        before, _ = call_transfer.export_call(self.call)
        self.report_form.questions.update(order=5)
        ask(self.report_form, "Added first", required=False, order=0)
        after, _ = call_transfer.export_call(self.call)

        def forms(document):
            return {
                form["name"]: workflow_diff._normalise_form(form)
                for form in document["checklists"]
            }

        self.assertEqual(forms(before)["Decision"], forms(after)["Decision"])
        self.assertNotEqual(
            before["checklists"], after["checklists"], "The positions did move."
        )

    def test_a_form_copied_into_another_call_drops_what_it_cannot_read(self):
        other = factories.CallFactory(manager=self.call.manager)
        step = other.workflow_steps.get(key="allocation_decision")
        step = utils.start_step_form(step, self.decision_form, "Mine", None)
        question = step.checklist.questions.get()
        self.assertIsNone(question.prefill_from)
        self.assertFalse(question.dependencies.exists())


class EditingTest(EarlierAnswersBase):
    """A call manager sets both on the call's own forms."""

    def setUp(self):
        super().setUp()
        for form in (
            self.checklist,
            self.report_form,
            self.final_form,
            self.decision_form,
        ):
            form.organization = self.call.manager.customer
            form.save()
            models.CallOwnedForm.objects.create(call=self.call, checklist=form)
        # Editors change unanswered forms only within limits of their own.
        self.client.force_authenticate(self.call_manager)

    def _condition(self, question, source, value=True):
        url = checklist_factories.QuestionFactory.get_admin_url
        return self.client.post(
            "/api/checklists-admin-question-dependencies/",
            {
                "question": url(question),
                "depends_on_question": url(source),
                "operator": "equals",
                "required_answer_value": value,
            },
            format="json",
        )

    def test_a_condition_on_an_earlier_step(self):
        response = self._condition(self.results, self.benchmark)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_not_on_a_later_one(self):
        response = self._condition(self.benchmark, self.decided, "5")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not come before", str(response.data))

    def _set_prefill(self, question, source):
        return self.client.patch(
            checklist_factories.QuestionFactory.get_admin_url(question),
            {"prefill_from": source and source.uuid.hex},
            format="json",
        )

    def test_a_prefill(self):
        self.decision.input_steps.set([self.report])
        response = self._set_prefill(self.decided, self.score)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.decided.refresh_from_db()
        self.assertEqual(self.decided.prefill_from, self.score)
        self.assertEqual(
            self._set_prefill(self.decided, None).status_code, status.HTTP_200_OK
        )

    def test_a_prefill_of_another_type_is_refused(self):
        response = self._set_prefill(self.decided, self.benchmark)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("same type", str(response.data))

    def test_a_prefill_from_an_answer_kept_from_the_applicant_is_refused(self):
        self.decision.input_steps.set([self.report])
        self.score.hidden_from_applicant = True
        self.score.save()
        response = self._set_prefill(self.decided, self.score)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("hidden from the applicant", str(response.data))


class StructureImportTest(EarlierAnswersBase):
    """The site export names the source by UUID, whichever form lists first."""

    def _question(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "structure.json")
            call_command("export_structure", output=path, stdout=io.StringIO())
            with open(path) as file:
                return json.load(file)

    def test_a_prefill_is_exported_and_imported(self):
        self.decided.prefill_from = self.score
        self.decided.save()
        rows = {row["uuid"]: row for row in self._question()["questions"]}
        row = rows[self.decided.uuid.hex]
        self.assertEqual(row["prefill_from_uuid"], self.score.uuid.hex)

        self.decided.prefill_from = None
        self.decided.save()
        command = import_structure.Command(stdout=io.StringIO())
        command._set_prefill_from([row])
        self.assertEqual(command.stdout.getvalue(), "")
        self.decided.refresh_from_db()
        self.assertEqual(self.decided.prefill_from, self.score)

    def test_a_prefill_of_another_type_is_left_out(self):
        command = import_structure.Command(stdout=io.StringIO())
        command.stats = {"questions": {"errors": 0}}
        command._set_prefill_from(
            [
                {
                    "uuid": self.decided.uuid.hex,
                    "prefill_from_uuid": self.benchmark.uuid.hex,
                }
            ]
        )
        self.decided.refresh_from_db()
        self.assertIsNone(self.decided.prefill_from)
        self.assertEqual(command.stats["questions"]["errors"], 1)
