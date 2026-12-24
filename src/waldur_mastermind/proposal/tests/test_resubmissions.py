"""Linking a proposal to the earlier one it resubmits, and starting its report
from the earlier report."""

from datetime import timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.utils import timezone
from rest_framework import test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.permissions.models import Role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    contributions,
    earlier_answers,
    models,
    proposal_roles,
    resubmissions,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    COIDetectionMethods,
    COISeverityLevels,
    COIStatuses,
    COITypes,
    ProposalStates,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_earlier_answers import ask, make_form
from waldur_mastermind.proposal.tests.test_evaluation_tracks import (
    PRIORITY,
    RESUBMISSION,
    STANDARD,
    TRACKS,
    TracksMixin,
)

Types = checklist_enums.QuestionTypes
ACTIVE = WorkflowStepInstanceStatuses.ACTIVE
EARLIER_NAME = "The first attempt"


class ResubmissionMixin(TracksMixin):
    """The report starts from the one on the proposal resubmitted; the
    earlier proposal was rejected with a report in."""

    def setUp(self):
        super().setUp()
        self.check.evaluation_tracks = [
            {**track, "for_resubmissions": track["key"] == RESUBMISSION}
            for track in TRACKS
        ]
        self.check.save()
        self.form = make_form("Consensus")
        self.strengths = ask(
            self.form, "Strengths", Types.TEXT_AREA, required=False, order=1
        )
        self.report.checklist = self.form
        self.report.max_contributions = 1
        self.report.starts_from_resubmission = True
        self.report.save()
        self.call.refresh_from_db()
        self.applicant = self.fixture.proposal_creator
        self.author = structure_factories.UserFactory(full_name="Earlier Expert")
        self.earlier = self.make_earlier()

    def make_earlier(self, report=None, text="Sound method", **values):
        report = report or self.report
        values.setdefault("state", ProposalStates.REJECTED)
        values.setdefault("created_by", self.applicant)
        values.setdefault("name", EARLIER_NAME)
        values.setdefault("round", self.fixture.round)
        earlier = factories.ProposalFactory(
            submitted_at=timezone.now() - timedelta(days=90), **values
        )
        earlier.add_user(self.applicant, ProposalRole.MANAGER)
        call = earlier.round.call
        for step in (report, call.workflow_steps.get(is_allocation_decision=True)):
            models.ProposalWorkflowStepInstance.objects.create(
                proposal=earlier,
                call_step=step,
                step=step.key,
                is_allocation_decision=step.is_allocation_decision,
                status=WorkflowStepInstanceStatuses.COMPLETED,
                outcome="declined" if step.is_allocation_decision else "done",
                outcome_reason=(
                    "Too few details." if step.is_allocation_decision else ""
                ),
                completed_at=timezone.now(),
            )
        self.answer(
            earlier.workflow_step_instances.get(call_step=report),
            report.checklist.questions.get(description="Strengths"),
            text,
        )
        return earlier

    def answer(self, instance, question, text):
        slot = models.StepContribution.objects.create(
            proposal_step=instance,
            contributor=self.author,
            status=StepContributionStatuses.SUBMITTED,
            submitted_at=timezone.now(),
        )
        completion = slot.ensure_checklist_completion(question.checklist)
        completion.answers.create(question=question, user=self.author, answer_data=text)
        return slot

    def draft(self):
        self.proposal.state = ProposalStates.DRAFT
        self.proposal.save()

    def name(self, earlier, user=None):
        return self.post(
            "set_resubmission",
            user or self.applicant,
            resubmission_of=earlier and earlier.uuid.hex,
        )

    def judge(self, confirmed=True, user=None, reason=""):
        return self.post(
            "review_resubmission",
            user or self.manager,
            confirmed=confirmed,
            reason=reason,
        )

    def offered(self, user=None):
        self.client.force_authenticate(user or self.applicant)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "resubmission_candidates")
        )
        self.assertEqual(response.status_code, 200, response.data)
        return [row["uuid"] for row in response.data]

    def link(self, earlier=None):
        self.draft()
        response = self.name(earlier or self.earlier)
        self.assertEqual(response.status_code, 200, response.data)

    def start_report(self, confirm=True, earlier=None, track=RESUBMISSION):
        """The report's holder works on a proposal linked to the earlier one."""
        self.link(earlier)
        self.submit()
        if confirm:
            self.assertEqual(self.judge().status_code, 200)
        self.finish(self.check, "eligible", evaluation_track=track)
        self.finish(self.technical, "approved")
        self.lead = self.expert
        proposal_roles.assign(
            self.proposal, self.role, self.lead, assigned_by=self.manager
        )

    def earlier_reports(self, user, step=None):
        self.client.force_authenticate(user)
        return self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "earlier_reports"),
            {"step_uuid": (step or self.report).uuid.hex},
        )

    def prefill(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "step-checklist"),
            {"step_uuid": self.report.uuid.hex},
        )
        self.assertEqual(response.status_code, 200, response.data)
        (question,) = response.data["questions"]
        return question["prefill"]


class CandidatesTest(ResubmissionMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.draft()

    def test_a_rejected_proposal_of_the_same_call_is_offered(self):
        self.assertEqual(self.offered(), [self.earlier.uuid.hex])

    def test_a_held_decision_is_not_revealed(self):
        self.earlier.decision_held = True
        self.earlier.save()
        self.assertEqual(self.offered(), [])
        self.assertEqual(self.name(self.earlier).status_code, 400)

    def test_other_states_are_not_offered(self):
        for state in (
            ProposalStates.DRAFT,
            ProposalStates.IN_REVIEW,
            ProposalStates.ACCEPTED,
            ProposalStates.CANCELED,
        ):
            with self.subTest(state=state):
                self.earlier.state = state
                self.earlier.save()
                self.assertEqual(self.offered(), [])

    def test_somebody_elses_proposal_is_refused_as_an_unknown_one(self):
        foreign = factories.ProposalFactory(
            round=self.fixture.round, state=ProposalStates.REJECTED
        )
        self.assertNotIn(foreign.uuid.hex, self.offered())
        refused = self.name(foreign)
        unknown = self.post(
            "set_resubmission", self.applicant, resubmission_of="0" * 32
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.data, unknown.data)

    def test_one_of_another_call_needs_it_to_be_a_predecessor(self):
        other_round = factories.RoundFactory()
        earlier = factories.ProposalFactory(
            round=other_round, state=ProposalStates.REJECTED
        )
        earlier.add_user(self.applicant, ProposalRole.MANAGER)
        self.assertEqual(self.offered(), [self.earlier.uuid.hex])
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        self.assertNotIn(earlier.uuid.hex, self.offered())
        self.call.predecessor_calls.add(other_round.call)
        self.assertIn(earlier.uuid.hex, self.offered())

    def test_a_member_who_cannot_edit_it_is_not_offered_it(self):
        self.earlier.created_by = None
        self.earlier.save()
        self.assertEqual(self.offered(), [])

    def test_nothing_is_offered_where_no_step_starts_from_it(self):
        self.report.starts_from_resubmission = False
        self.report.save()
        self.assertEqual(self.offered(), [])

    def test_the_call_team_cannot_name_one(self):
        self.assertIn(self.name(self.earlier, self.manager).status_code, (403, 404))


class LinkTest(ResubmissionMixin, test.APITestCase):
    def test_it_is_named_and_cleared_while_drafting(self):
        self.link()
        self.assertEqual(self.proposal.resubmission_of, self.earlier)
        self.assertIsNone(self.proposal.resubmission_confirmed_at)
        self.assertEqual(
            self.shown(self.applicant)["resubmission_of"]["name"], EARLIER_NAME
        )
        self.name(None)
        self.assertIsNone(self.proposal.resubmission_of)

    def test_not_after_submission(self):
        self.submit()
        self.assertGreaterEqual(self.name(self.earlier).status_code, 400)
        self.assertIsNone(self.proposal.resubmission_of)

    def test_a_manager_confirms_it(self):
        self.link()
        self.submit()
        self.assertTrue(self.shown(self.manager)["resubmission_reviewable"])
        response = self.judge(reason="Same project")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.proposal.resubmission_confirmed_by, self.manager)
        event = Event.objects.get(event_type=EventType.PROPOSAL_RESUBMISSION_REVIEWED)
        self.assertIn("Same project", str(event.context) + event.message)

    def test_a_manager_clears_it(self):
        self.link()
        self.submit()
        self.assertEqual(self.judge(confirmed=False).status_code, 200)
        self.assertIsNone(self.proposal.resubmission_of)
        self.assertEqual(self.judge().status_code, 400)

    def test_nobody_else_does(self):
        self.link()
        self.submit()
        self.review()
        for user in (
            self.applicant,
            self.expert,
            structure_factories.UserFactory(),
            structure_factories.UserFactory(is_support=True),
        ):
            self.assertIn(self.judge(user=user).status_code, (403, 404))
        self.assertIsNone(self.proposal.resubmission_confirmed_at)

    def test_a_manager_on_the_applicant_team_does_not(self):
        self.link()
        self.submit()
        self.proposal.add_user(self.manager, ProposalRole.MEMBER)
        self.assertEqual(self.judge().status_code, 403)

    def test_evaluators_do_not_learn_which_proposal_it_is(self):
        self.link()
        self.submit()
        self.judge()
        self.finish(self.check, "eligible", evaluation_track=STANDARD)
        self.review()
        shown = self.shown(self.expert)
        self.assertIsNone(shown["resubmission_of"])
        self.assertIsNone(shown["resubmission_confirmed_at"])
        self.assertFalse(shown["resubmission_reviewable"])
        self.assertNotIn(EARLIER_NAME, str(shown))

    def test_a_confirmed_one_takes_the_resubmission_track(self):
        self.link()
        self.submit()
        self.judge()
        self.finish(self.check, "eligible")
        self.assertEqual(self.proposal.evaluation_track, RESUBMISSION)

    def test_an_unconfirmed_one_takes_the_default_track(self):
        self.link()
        self.submit()
        self.finish(self.check, "eligible")
        self.assertEqual(self.proposal.evaluation_track, STANDARD)

    def suggested(self, user=None):
        return self.steps_shown(user or self.manager)["administrative_check"][
            "suggested_evaluation_track"
        ]

    def test_the_track_is_suggested_to_whoever_completes_the_check(self):
        self.link()
        self.submit()
        self.assertEqual(self.suggested(), STANDARD)
        self.judge()
        self.assertEqual(self.suggested(), RESUBMISSION)

    def test_without_an_earlier_report_it_is_evaluated_as_any_other(self):
        self.earlier.workflow_step_instances.filter(call_step=self.report).delete()
        self.link()
        self.submit()
        self.judge()
        self.assertEqual(self.suggested(), STANDARD)
        self.finish(self.check, "eligible")
        self.assertEqual(self.proposal.evaluation_track, STANDARD)

    def test_the_link_is_not_cleared_on_the_track_for_resubmissions(self):
        """The proposal skipped the evaluation the earlier report stands for."""
        self.link()
        self.submit()
        self.judge()
        self.finish(self.check, "eligible")
        self.assertEqual(self.judge(confirmed=False).status_code, 400)
        response = self.post(
            "set_evaluation_track",
            self.manager,
            track=STANDARD,
            reason="Not a resubmission",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.status(self.evaluation), ACTIVE)
        self.assertEqual(self.judge(confirmed=False).status_code, 200)

    def test_staff_on_the_applicant_team_do_not_confirm(self):
        staff = self.fixture.staff
        self.proposal.add_user(staff, ProposalRole.MEMBER)
        self.link()
        self.submit()
        self.assertEqual(self.judge(user=staff).status_code, 403)

    def test_a_call_taken_off_the_predecessors_ends_the_link(self):
        other = factories.CallFactory()
        self.call.predecessor_calls.add(other)
        self.earlier.round = factories.RoundFactory(call=other)
        self.earlier.save()
        self.link()
        self.submit()
        self.call.predecessor_calls.remove(other)
        self.assertEqual(self.judge().status_code, 400)
        self.call.predecessor_calls.add(other)
        self.assertEqual(self.judge().status_code, 200)
        self.assertIsNotNone(resubmissions.confirmed_earlier(self.proposal))
        self.call.predecessor_calls.remove(other)
        self.assertIsNone(resubmissions.confirmed_earlier(self.proposal))

    def test_the_track_picked_wins(self):
        self.link()
        self.submit()
        self.judge()
        self.finish(self.check, "eligible", evaluation_track=PRIORITY)
        self.assertEqual(self.proposal.evaluation_track, PRIORITY)


class EarlierReportTest(ResubmissionMixin, test.APITestCase):
    def test_the_form_starts_from_the_earlier_answers(self):
        self.start_report()
        prefill = self.prefill(self.lead)
        self.assertEqual(prefill["answer_data"], "Sound method")
        self.assertEqual(prefill["step_name"], "Report of the earlier proposal")
        # Nothing is stored before the expert saves.
        self.assertFalse(
            contributions.contribution_completions(self.instance(self.report))
            .filter(answers__isnull=False)
            .exists()
        )

    def test_the_report_is_read_beside_it_without_names(self):
        self.start_report()
        response = self.earlier_reports(self.lead)
        self.assertEqual(response.status_code, 200, response.data)
        (report,) = response.data
        self.assertEqual(report["answers"][0]["answer_display"], "Sound method")
        self.assertEqual(report["decision_outcome"], "declined")
        self.assertEqual(report["decision_feedback"], "Too few details.")
        for hidden in (EARLIER_NAME, self.earlier.uuid.hex, self.author.full_name):
            self.assertNotIn(hidden, str(response.data))

    def test_withheld_feedback_stays_withheld(self):
        self.earlier.workflow_step_instances.filter(is_allocation_decision=True).update(
            feedback_withheld=True
        )
        self.start_report()
        (report,) = self.earlier_reports(self.lead).data
        self.assertEqual(report["decision_feedback"], "")

    def test_nothing_is_read_before_the_link_is_confirmed(self):
        self.start_report(confirm=False)
        self.assertEqual(self.earlier_reports(self.lead).data, [])
        self.assertIsNone(self.prefill(self.lead))
        self.assertFalse(
            self.steps_shown(self.lead)["report"]["starts_from_resubmission"]
        )

    def test_clearing_the_link_stops_it(self):
        self.report.run_condition = {}
        self.report.save()
        self.start_report(track=PRIORITY)
        self.assertTrue(
            self.steps_shown(self.lead)["report"]["starts_from_resubmission"]
        )
        self.assertEqual(self.judge(confirmed=False).status_code, 200)
        self.assertEqual(self.earlier_reports(self.lead).data, [])
        self.assertIsNone(self.prefill(self.lead))

    def test_a_decision_reopened_since_stops_it(self):
        self.start_report()
        self.earlier.state = ProposalStates.IN_REVIEW
        self.earlier.save()
        self.assertEqual(self.earlier_reports(self.lead).data, [])

    def test_the_link_stays_once_the_report_is_in(self):
        self.start_report()
        models.StepContribution.objects.create(
            proposal_step=self.instance(self.report),
            contributor=self.lead,
            status=StepContributionStatuses.SUBMITTED,
            submitted_at=timezone.now(),
        )
        self.assertEqual(self.judge(confirmed=False).status_code, 400)
        self.assertFalse(self.shown(self.manager)["resubmission_reviewable"])

    def test_nor_once_it_was_handed_back(self):
        self.start_report()
        slot = models.StepContribution.objects.create(
            proposal_step=self.instance(self.report),
            contributor=self.lead,
            status=StepContributionStatuses.SUBMITTED,
            submitted_at=timezone.now(),
        )
        workflow_service.reopen_contribution(
            self.proposal, slot.proposal_step, slot, self.manager, "Please revise"
        )
        slot.refresh_from_db()
        self.assertNotEqual(slot.status, StepContributionStatuses.SUBMITTED)
        self.assertIn(
            "already submitted", str(resubmissions.review_refusal(self.proposal))
        )

    def test_one_of_several_reports_is_not_the_report(self):
        self.start_report()
        models.CallWorkflowStep.objects.filter(pk=self.report.pk).update(
            max_contributions=3
        )
        self.assertEqual(self.earlier_reports(self.lead).data, [])
        self.assertIsNone(self.prefill(self.lead))
        self.assertFalse(resubmissions.has_earlier_report(self.proposal))

    def test_not_someone_with_a_conflict_on_the_earlier_proposal(self):
        self.start_report()
        models.ConflictOfInterest.objects.create(
            user=self.lead,
            proposal=self.earlier,
            call=self.call,
            coi_type=COITypes.INST_SAME,
            severity=COISeverityLevels.REAL,
            detection_method=COIDetectionMethods.SELF_DISCLOSED,
            status=COIStatuses.PENDING,
        )
        self.assertEqual(self.earlier_reports(self.lead).data, [])
        self.assertIsNone(self.prefill(self.lead))

    def test_not_its_author_after_leaving_the_team(self):
        self.start_report()
        self.earlier.created_by = self.lead
        self.earlier.save()
        self.assertEqual(self.earlier_reports(self.lead).data, [])

    def test_a_hidden_answer_does_not_fill_one_the_applicant_reads(self):
        self.start_report(earlier=self.earlier_of_another_call(hidden=True))
        self.assertIsNone(self.prefill(self.lead))

    def test_a_file_is_left_out(self):
        file = ask(self.form, "Annex", Types.FILE, required=False, order=9)
        slot = models.StepContribution.objects.get(proposal_step__proposal=self.earlier)
        completion = slot.ensure_checklist_completion(self.form)
        # Past save(), which stores an upload.
        checklist_models.Answer.objects.bulk_create(
            [
                checklist_models.Answer(
                    completion=completion,
                    question=file,
                    user=self.author,
                    answer_data=[{"name": "Jane Doe.pdf"}],
                )
            ]
        )
        self.start_report()
        (report,) = self.earlier_reports(self.lead).data
        self.assertEqual(
            [answer["question_description"] for answer in report["answers"]],
            ["Strengths"],
        )
        self.assertNotIn("Jane Doe", str(report))

    def test_a_score_on_another_scale_starts_empty(self):
        for highest, expected in ((10, None), (5, 4)):
            with self.subTest(highest=highest):
                own = ask(self.form, f"Impact {highest}", Types.RATING, order=highest)
                own.min_value, own.max_value = 0, highest
                own.save()
                form = make_form("Last year")
                source = ask(form, f"Impact {highest}", Types.RATING, order=1)
                source.min_value, source.max_value = 0, 5
                source.save()
                answers = earlier_answers.EarlierAnswers(
                    models.ProposalWorkflowStepInstance(call_step=self.report)
                )
                answers._resubmitted = (
                    [source],
                    {source.pk: mock.Mock(answer_data=4)},
                    "Report",
                    self.call,
                )
                prefill = answers._prefill_from_resubmitted(own, None)
                self.assertEqual(prefill and prefill["answer_data"], expected)

    def test_only_who_reads_the_inputs_learns_it_resubmits_one(self):
        self.start_report()
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        factories.ReviewFactory(proposal=self.proposal, reviewer=reviewer)
        shown = self.steps_shown(reviewer)["report"]["starts_from_resubmission"]
        self.assertFalse(shown)

    def test_who_may_read_it(self):
        self.start_report()
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        factories.ReviewFactory(proposal=self.proposal, reviewer=reviewer)
        self.assertEqual(len(self.earlier_reports(self.manager).data), 1)
        for user in (self.applicant, reviewer, structure_factories.UserFactory()):
            self.assertIn(self.earlier_reports(user).status_code, (403, 404))

    def test_not_someone_on_the_earlier_team(self):
        self.start_report()
        self.earlier.add_user(self.lead, ProposalRole.MEMBER)
        self.assertEqual(self.earlier_reports(self.lead).data, [])
        self.assertIsNone(self.prefill(self.lead))

    def test_a_step_that_does_not_start_from_it_reads_nothing(self):
        self.start_report()
        self.assertEqual(self.earlier_reports(self.manager, self.technical).data, [])

    def earlier_of_another_call(self, hidden=False):
        other = factories.CallFactory()
        form = make_form("Last year's consensus")
        ask(form, " strengths ", Types.TEXT_INPUT, required=False, order=1)
        question = ask(form, "Strengths", Types.TEXT_AREA, required=False, order=2)
        question.hidden_from_applicant = hidden
        question.save()
        report = self.report
        copy = models.CallWorkflowStep.objects.create(
            call=other,
            key=report.key,
            name="Report",
            kind=report.kind,
            outcome_set=report.outcome_set,
            max_contributions=1,
            order=50,
            checklist=form,
        )
        earlier = self.make_earlier(
            report=copy,
            text="Good last year",
            round=factories.RoundFactory(call=other),
        )
        self.call.predecessor_calls.add(other)
        return earlier

    def test_a_predecessor_calls_form_matches_by_text_and_type(self):
        self.start_report(earlier=self.earlier_of_another_call())
        self.assertEqual(self.prefill(self.lead)["answer_data"], "Good last year")

    def test_an_ambiguous_question_starts_empty(self):
        question = ask(self.form, "Strengths", Types.TEXT_AREA, order=3)
        sources = [self.strengths, question]
        copy = ask(make_form("Copy"), "Strengths", Types.TEXT_AREA)
        self.assertIsNone(resubmissions.matching_question(copy, sources))
        self.assertEqual(resubmissions.matching_question(question, sources), question)
        # Two questions of the new form do not share one earlier answer.
        self.assertEqual(
            resubmissions.matching_question(copy, [question], [copy]), question
        )
        self.assertIsNone(
            resubmissions.matching_question(copy, [question], [copy, self.strengths])
        )


class SettingsTest(ResubmissionMixin, test.APITestCase):
    def patch_call(self, user, *calls):
        self.client.force_authenticate(user)
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call),
            {"predecessor_calls": [call.uuid.hex for call in calls]},
            format="json",
        )

    def test_only_calls_the_manager_configures_are_named(self):
        other = factories.CallFactory()
        response = self.patch_call(self.manager, other)
        self.assertEqual(response.status_code, 400)
        unknown = self.patch_call(self.manager, factories.CallFactory.build())
        self.assertEqual(unknown.data, response.data)
        other.add_user(self.manager, CallRole.MANAGER)
        response = self.patch_call(self.manager, other)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["predecessor_call_names"], [other.name])

    def test_evaluators_are_not_told_the_earlier_calls(self):
        other = factories.CallFactory()
        self.call.predecessor_calls.add(other)
        self.client.force_authenticate(self.expert)
        response = self.client.get(factories.CallFactory.get_protected_url(self.call))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["predecessor_calls"], [])
        self.assertEqual(response.data["predecessor_call_names"], [])

    def test_a_list_tells_the_earlier_calls_of_managed_calls_only(self):
        """Without a query for each call: the N+1 guard fails the test."""
        # Three organisations: each role shows the calls of its own only.
        managed = factories.CallFactory()
        evaluated = factories.CallFactory()
        calls = [managed, self.call, evaluated]
        earlier = {}
        for call in calls:
            earlier[call.uuid.hex] = factories.CallFactory()
            call.predecessor_calls.add(earlier[call.uuid.hex])
        viewer = structure_factories.UserFactory()
        managed.add_user(viewer, CallRole.MANAGER)
        organiser = Role.objects.get_system_role(
            "CUSTOMER.CALL_ORGANIZER",
            content_type=ContentType.objects.get_for_model(
                models.CallManagingOrganisation
            ),
        )
        organiser.add_permission(PermissionEnum.UPDATE_CALL)
        self.call.manager.add_user(viewer, organiser)
        evaluated.add_user(viewer, CallRole.REVIEWER)
        self.client.force_authenticate(viewer)
        response = self.client.get(factories.CallFactory.get_protected_list_url())
        self.assertEqual(response.status_code, 200, response.data)
        names = {
            row["uuid"]: row["predecessor_call_names"]
            for row in response.data
            if row["uuid"] in earlier
        }
        self.assertEqual(
            names,
            {
                uuid: [] if uuid == evaluated.uuid.hex else [call.name]
                for uuid, call in earlier.items()
            },
        )

    def test_a_call_is_not_its_own_predecessor(self):
        self.assertEqual(self.patch_call(self.manager, self.call).status_code, 400)

    def test_only_a_single_report_starts_from_one(self):
        self.report.max_contributions = 2
        with self.assertRaises(ValidationError):
            self.report.clean()

    def test_one_track_is_for_resubmissions(self):
        self.check.evaluation_tracks = [
            {**track, "for_resubmissions": True} for track in TRACKS
        ]
        with self.assertRaises(ValidationError):
            self.check.clean()
