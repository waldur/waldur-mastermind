"""The evaluation tracks a decision step gives proposals, the steps that run
on some of them only, and moving a proposal to another track."""

from typing import TYPE_CHECKING
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import exceptions, test

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    activity,
    call_transfer,
    contributions,
    evaluation_tracks,
    models,
    proposal_roles,
    round_steps,
    utils,
    workflow_checks,
    workflow_diff,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    AssignmentItemStatuses,
    CallStates,
    ContributorSources,
    OutcomeSets,
    ProposalRoleEligibility,
    ProposalStates,
    ResponsibleRoles,
    ReviewRejectionCauses,
    StepContributionStatuses,
    StepKinds,
    TransitionModes,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_steps import CallStepsTestMixin

ACTIVE = WorkflowStepInstanceStatuses.ACTIVE
COMPLETED = WorkflowStepInstanceStatuses.COMPLETED
PENDING = WorkflowStepInstanceStatuses.PENDING
SKIPPED = WorkflowStepInstanceStatuses.SKIPPED
States = models.Review.States

STANDARD, RESUBMISSION, PRIORITY = "standard", "resubmission", "eu_priority"
TRACKS = [
    {"key": STANDARD, "name": "Standard", "is_default": True},
    {"key": RESUBMISSION, "name": "Resubmission", "is_default": False},
    {"key": PRIORITY, "name": "EU funding priority", "is_default": False},
]

if TYPE_CHECKING:
    ApiTestCase = test.APITestCase
else:
    ApiTestCase = object


def on(*tracks):
    return {"step": "administrative_check", "tracks": list(tracks)}


class TracksMixin(CallStepsTestMixin, ApiTestCase):
    """The office picks the track; a technical check runs on every proposal
    beside the experts' evaluation of the standard ones; a report follows on
    two of the tracks, then the allocation decision."""

    def setUp(self):
        super().setUp()
        self.manager = self.fixture.call_manager
        self.check = self.call.workflow_steps.get(key="administrative_check")
        self.check.evaluation_tracks = TRACKS
        self.check.save()
        self.technical = self.add_step(
            "technical-check",
            StepKinds.DECISION,
            "Technical check",
            1,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.APPROVAL,
        )
        self.evaluation = self.add_step(
            "expert-evaluation",
            StepKinds.ASSESSMENT,
            "Expert evaluation",
            2,
            contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.REVIEWED,
            parallel_with_previous=True,
            run_condition=on(STANDARD),
        )
        self.role = models.CallProposalRole.objects.create(
            call=self.call,
            key="lead",
            name="Lead expert",
            eligible_from=ProposalRoleEligibility.PROPOSAL_REVIEWERS,
            max_holders=1,
        )
        self.report = self.add_step(
            "report",
            StepKinds.ASSESSMENT,
            "Report",
            3,
            contributor_source=f"proposal_role:{self.role.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
            run_condition=on(STANDARD, RESUBMISSION),
        )
        self.decision = self.call.workflow_steps.get(is_allocation_decision=True)
        self.expert = structure_factories.UserFactory()
        self.call.add_user(self.expert, CallRole.REVIEWER)

    def post(self, action, user, **data):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.ProposalFactory.get_url(self.proposal, action),
                data,
                format="json",
            )
        self.proposal.refresh_from_db()
        return response

    def finish(self, step, outcome, **extra):
        return self.post(
            "complete_workflow_step",
            extra.pop("user", self.manager),
            step_uuid=self.instance(step).uuid.hex,
            outcome=outcome,
            **extra,
        )

    def check_in(self, track=None, **extra):
        self.submit()
        if track is not None:
            extra["evaluation_track"] = track
        response = self.finish(self.check, "eligible", **extra)
        self.assertEqual(response.status_code, 200, response.data)

    def move(self, track, user=None, reason="The office misread the form."):
        return self.post(
            "set_evaluation_track", user or self.manager, track=track, reason=reason
        )

    def instance(self, call_step):
        return self.proposal.workflow_step_instances.get(call_step=call_step)

    def status(self, call_step):
        return self.instance(call_step).status

    def review(self, state=States.IN_REVIEW, **extra):
        return factories.ReviewFactory(
            proposal=self.proposal, reviewer=self.expert, state=state, **extra
        )

    def shown(self, user):
        self.client.force_authenticate(user)
        return self.client.get(factories.ProposalFactory.get_url(self.proposal)).data

    def steps_shown(self, user):
        self.client.force_authenticate(user)
        url = factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        return {row["step"]: row for row in self.client.get(url).data}

    def filtered(self, user, track):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_list_url(), {"evaluation_track": track}
        )
        self.assertEqual(response.status_code, 200, response.data)
        return [row["uuid"] for row in response.data]


class AssignTrackTest(TracksMixin, test.APITestCase):
    def test_without_a_pick_the_default_track_applies(self):
        self.check_in()
        self.assertEqual(self.proposal.evaluation_track, STANDARD)
        self.assertEqual(self.status(self.technical), ACTIVE)
        self.assertEqual(self.status(self.evaluation), ACTIVE)

    def test_a_priority_proposal_goes_from_the_technical_check_to_the_decision(self):
        self.check_in(PRIORITY)
        self.assertEqual(self.proposal.evaluation_track, PRIORITY)
        self.assertEqual(self.status(self.evaluation), SKIPPED)
        response = self.finish(self.technical, "approved")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.status(self.report), SKIPPED)
        self.assertEqual(self.proposal.workflow_step, "allocation_decision")

    def test_a_resubmission_goes_to_the_report_of_any_expert_of_the_round(self):
        self.check_in(RESUBMISSION)
        self.finish(self.technical, "approved")
        self.assertEqual(self.status(self.evaluation), SKIPPED)
        self.assertEqual(self.status(self.report), ACTIVE)
        # Nobody reviewed it, so the lead comes from the round's experts.
        eligible = proposal_roles.eligible_users(self.role, self.proposal)
        self.assertIn(self.expert, eligible)

    def test_on_the_standard_track_only_its_reviewers_may_lead(self):
        self.check_in()
        eligible = proposal_roles.eligible_users(self.role, self.proposal)
        self.assertNotIn(self.expert, eligible)

    def test_an_unknown_track_is_refused(self):
        self.submit()
        response = self.finish(self.check, "eligible", evaluation_track="fast")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(self.check), ACTIVE)
        self.assertEqual(self.proposal.evaluation_track, "")

    def test_a_step_without_tracks_takes_none(self):
        self.check_in()
        response = self.finish(self.technical, "approved", evaluation_track=STANDARD)
        self.assertEqual(response.status_code, 400)

    def test_an_ineligible_proposal_takes_no_track(self):
        self.submit()
        response = self.finish(self.check, "ineligible")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.proposal.state, ProposalStates.REJECTED)
        self.assertEqual(self.proposal.evaluation_track, "")

    def test_a_lapsed_check_leaves_the_default_track(self):
        self.submit()
        source = self.instance(self.check)
        for status in (SKIPPED, WorkflowStepInstanceStatuses.EXPIRED):
            source.status = status
            source.save()
            evaluation, report = (
                self.instance(self.evaluation),
                self.instance(self.report),
            )
            self.assertTrue(contributions.run_condition_holds(evaluation))
            evaluation.run_condition = on(PRIORITY)
            self.assertEqual(
                contributions.run_conditions_hold([evaluation, report]),
                {evaluation.pk: False, report.pk: True},
            )

    def test_it_is_logged_for_the_call_team(self):
        self.check_in(PRIORITY)
        event = Event.objects.get(
            event_type=EventType.PROPOSAL_EVALUATION_TRACK_CHANGED
        )
        self.assertIn("EU funding priority", event.message)

    def test_many_proposals_take_one_track_at_once(self):
        self.submit()
        self.client.force_authenticate(self.manager)
        url = factories.CallFactory.get_protected_url(
            self.call, action="decide_workflow_steps"
        )
        steps = self.client.post(
            factories.CallFactory.get_protected_url(
                self.call, action="decidable_workflow_steps"
            ),
            {"proposal_uuids": [self.proposal.uuid.hex]},
            format="json",
        )
        self.assertEqual(steps.data[0]["evaluation_tracks"], TRACKS)
        payload = {
            "call_step_uuid": self.check.uuid.hex,
            "outcome": "eligible",
            "proposal_uuids": [self.proposal.uuid.hex],
            "evaluation_track": "fast",
        }
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 400)
        payload["evaluation_track"] = PRIORITY
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["decided_count"], 1, response.data)
        self.assertEqual(response.data["evaluation_track"], PRIORITY)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.evaluation_track, PRIORITY)


class ScoreThresholdTest(TracksMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.decision.min_score_threshold = 3
        self.decision.save()
        self.decision.input_steps.set([self.evaluation])

    def reach_decision(self, track):
        self.check_in(track)
        self.finish(self.technical, "approved")

    def gate(self):
        return self.steps_shown(self.manager)["allocation_decision"]["score_gate"]

    def test_a_track_nobody_scores_needs_no_score(self):
        self.reach_decision(PRIORITY)
        self.assertEqual((self.gate()["passes"], self.gate()["waived"]), (True, True))
        workflow_service.enforce_completion_gates(
            self.proposal, self.instance(self.decision), "approved"
        )

    def test_a_scored_track_still_does(self):
        self.reach_decision(STANDARD)
        self.review(States.SUBMITTED, summary_score=1)
        self.finish(self.evaluation, "reviewed")
        instance = self.instance(self.decision)
        self.assertFalse(contributions.unscored_by_track(instance))
        with self.assertRaises(workflow_service.ScoreBelowThreshold):
            workflow_service.enforce_completion_gates(
                self.proposal, instance, "approved"
            )

    def test_a_track_with_a_report_still_does(self):
        self.reach_decision(RESUBMISSION)
        self.assertFalse(contributions.unscored_by_track(self.instance(self.decision)))


class ChangeTrackTest(TracksMixin, test.APITestCase):
    def test_a_step_the_new_track_leaves_out_is_dropped(self):
        self.check_in()
        review = self.review()
        response = self.move(PRIORITY)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["evaluation_track"], PRIORITY)
        self.assertEqual(self.status(self.evaluation), SKIPPED)
        self.assertEqual(self.status(self.technical), ACTIVE)
        self.assertEqual(self.proposal.workflow_step, "technical-check")
        review.refresh_from_db()
        self.assertEqual(review.state, States.REJECTED)
        self.assertEqual(review.rejection_cause, ReviewRejectionCauses.STEP_COMPLETED)
        event = Event.objects.filter(
            event_type=EventType.PROPOSAL_EVALUATION_TRACK_CHANGED
        ).latest("created")
        self.assertIn("from evaluation track Standard", event.message)
        self.assertIn("The office misread the form.", event.message)

    def test_a_step_the_new_track_adds_starts(self):
        self.check_in(PRIORITY)
        response = self.move(STANDARD)
        self.assertEqual(response.status_code, 200, response.data)
        instance = self.instance(self.evaluation)
        self.assertEqual(instance.status, ACTIVE)
        self.assertIsNone(instance.completed_at)
        self.assertIsNotNone(instance.started_at)
        # And there and back again.
        self.assertEqual(self.move(PRIORITY).status_code, 200)
        self.assertEqual(self.move(STANDARD).status_code, 200)
        self.assertEqual(self.status(self.evaluation), ACTIVE)
        self.finish(self.technical, "approved")
        self.review(States.SUBMITTED)
        self.finish(self.evaluation, "reviewed")
        self.assertEqual(self.proposal.workflow_step, "report")

    def test_the_proposal_goes_on_when_nothing_of_the_stage_is_left(self):
        self.check_in()
        self.finish(self.technical, "approved")
        self.assertEqual(self.move(PRIORITY).status_code, 200)
        self.assertEqual(self.status(self.report), SKIPPED)
        self.assertEqual(self.proposal.workflow_step, "allocation_decision")

    def test_it_waits_for_the_managers_where_the_step_does(self):
        self.technical.transition_mode = TransitionModes.MANUAL
        self.technical.save()
        self.check_in()
        self.finish(self.technical, "approved")
        self.assertEqual(self.move(RESUBMISSION).status_code, 200)
        self.assertEqual(self.proposal.workflow_step, "technical-check")
        self.assertTrue(workflow_service.is_awaiting_manual_advance(self.proposal))
        # The stage is over now.
        self.assertEqual(self.move(STANDARD).status_code, 400)

    def test_refused_once_an_evaluation_is_submitted(self):
        self.check_in()
        self.review(States.SUBMITTED)
        response = self.move(PRIORITY)
        self.assertEqual(response.status_code, 400)
        self.assertIn("submitted", str(response.data))
        self.assertEqual(self.proposal.evaluation_track, STANDARD)
        self.assertEqual(self.status(self.evaluation), ACTIVE)

    def test_refused_once_the_first_stage_is_over(self):
        self.check_in(RESUBMISSION)
        self.finish(self.technical, "approved")
        for track in (STANDARD, PRIORITY):
            self.assertEqual(self.move(track).status_code, 400)
        self.assertEqual(self.proposal.evaluation_track, RESUBMISSION)
        self.assertFalse(
            self.steps_shown(self.manager)["administrative_check"][
                "evaluation_track_changeable"
            ]
        )

    def test_refused_before_the_check(self):
        self.submit()
        self.assertEqual(self.move(PRIORITY).status_code, 400)

    def test_refused_for_the_same_or_an_unknown_track_or_without_a_reason(self):
        self.check_in()
        self.assertEqual(self.move(STANDARD).status_code, 400)
        self.assertEqual(self.move("fast").status_code, 400)
        self.assertEqual(self.move(PRIORITY, reason=" ").status_code, 400)

    def test_while_the_proposal_waits_after_the_check(self):
        self.check.transition_mode = TransitionModes.MANUAL
        self.check.save()
        self.check_in()
        self.assertEqual(self.move(PRIORITY).status_code, 200)
        self.assertEqual(self.status(self.evaluation), PENDING)
        self.post("advance_workflow_step", self.manager)
        self.assertEqual(self.status(self.evaluation), SKIPPED)

    def test_only_the_calls_managers_change_it(self):
        self.check_in()
        self.review()
        for user in (
            self.expert,
            self.fixture.proposal_creator,
            structure_factories.UserFactory(),
        ):
            self.assertIn(self.move(PRIORITY, user).status_code, (403, 404))
        self.assertEqual(self.proposal.evaluation_track, STANDARD)

    def test_work_of_a_roles_holders_comes_back_with_the_step(self):
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="writer",
            name="Writer",
            eligible_from=ProposalRoleEligibility.ANY_USER,
        )
        self.evaluation.contributor_source = f"proposal_role:{role.pk}"
        self.evaluation.save()
        self.submit()
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal,
            role=role,
            user=self.expert,
            coi_confirmation_required=False,
        )
        self.finish(self.check, "eligible")
        slot = self.instance(self.evaluation).contributions.get()
        self.move(PRIORITY)
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.EXPIRED)
        self.move(STANDARD)
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)


class VisibilityTest(TracksMixin, test.APITestCase):
    def test_the_applicant_is_told_nothing_of_it(self):
        self.evaluation.applicant_visible = True
        self.evaluation.save()
        self.check_in(PRIORITY)
        applicant = self.fixture.proposal_creator
        shown = self.shown(applicant)
        self.assertIsNone(shown["evaluation_track"])
        self.assertIsNone(shown["evaluation_track_name"])
        for row in self.steps_shown(applicant).values():
            self.assertEqual(row["evaluation_tracks"], [])
            self.assertEqual(row["run_condition"], {})
            self.assertFalse(row["evaluation_track_changeable"])
            # As a step the call does not run, not one just left out.
            if row["status"] == SKIPPED:
                self.assertIsNone(row["completed_at"])
        self.assertEqual(self.filtered(applicant, PRIORITY), [])
        rows = activity.proposal_event_rows(applicant, self.proposal)
        read = Event.objects.filter(rows).values_list("event_type", flat=True)
        self.assertNotIn(EventType.PROPOSAL_EVALUATION_TRACK_CHANGED, read)

    def test_the_call_team_reads_it(self):
        self.check_in(PRIORITY)
        shown = self.shown(self.manager)
        self.assertEqual(shown["evaluation_track"], PRIORITY)
        self.assertEqual(shown["evaluation_track_name"], "EU funding priority")
        row = self.steps_shown(self.manager)["administrative_check"]
        self.assertEqual(row["evaluation_tracks"], TRACKS)
        self.assertTrue(row["evaluation_track_changeable"])
        self.assertEqual(
            self.filtered(self.manager, PRIORITY), [self.proposal.uuid.hex]
        )
        self.assertEqual(self.filtered(self.manager, STANDARD), [])

    def test_an_evaluator_reads_it(self):
        self.check_in()
        self.review()
        self.assertEqual(self.shown(self.expert)["evaluation_track"], STANDARD)

    def test_the_names_of_a_page_are_read_at_once(self):
        self.check_in(PRIORITY)
        self.client.force_authenticate(self.manager)
        url = factories.ProposalFactory.get_list_url()

        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self.client.get(url).status_code, 200)
            return [q for q in captured if '"evaluation_tracks" = ' in q["sql"]]

        factories.ProposalFactory(
            round=self.fixture.round,
            state=ProposalStates.IN_REVIEW,
            evaluation_track=STANDARD,
        )
        self.assertLessEqual(len(queries()), 1)


class ConfigureTracksTest(TracksMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.call.state = CallStates.DRAFT
        self.call.save()

    def patch(self, step, **payload):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.patch(
            factories.CallWorkflowStepFactory.get_url(self.call, step),
            payload,
            format="json",
        )

    def test_a_key_and_a_default_are_filled_in(self):
        response = self.patch(
            self.check,
            evaluation_tracks=[
                *TRACKS[:2],
                {"name": "EU funding priority", "key": PRIORITY},
                {"name": "Fast lane"},
            ],
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["evaluation_tracks"][-1],
            {
                "key": "fast_lane",
                "name": "Fast lane",
                "is_default": False,
                "for_resubmissions": False,
            },
        )

    def test_malformed_tracks_are_refused(self):
        for tracks in (
            "standard",
            ["standard"],
            [{"key": "a"}],
            [{"name": "A", "key": "Not a key"}],
            [{"name": "A", "color": "red"}],
            [{"name": "A"}, {"name": "a"}],
            [{"name": "A", "is_default": True}, {"name": "B", "is_default": True}],
            [{"name": f"Track {i}"} for i in range(evaluation_tracks.MAX_TRACKS + 1)],
        ):
            response = self.patch(self.check, evaluation_tracks=tracks)
            self.assertEqual(response.status_code, 400, tracks)

    def test_a_track_takes_a_priority(self):
        plain = [{**track, "for_resubmissions": False} for track in TRACKS]
        tracks = [*plain[:2], {**plain[2], "priority": 1}]
        response = self.patch(self.check, evaluation_tracks=tracks)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["evaluation_tracks"], tracks)

        cleared = [*tracks[:2], {**tracks[2], "priority": None}]
        response = self.patch(self.check, evaluation_tracks=cleared)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["evaluation_tracks"], plain)

    def test_a_priority_is_a_positive_whole_number(self):
        for priority in (0, -1, 1.5, "1", True, evaluation_tracks.MAX_PRIORITY + 1):
            tracks = [*TRACKS[:2], {**TRACKS[2], "priority": priority}]
            response = self.patch(self.check, evaluation_tracks=tracks)
            self.assertEqual(response.status_code, 400, priority)
            self.assertIn("evaluation_tracks", response.data)

    def test_copies_and_transfers_keep_the_priority(self):
        self.check.evaluation_tracks = [*TRACKS[:2], {**TRACKS[2], "priority": 2}]
        self.check.save()
        copy = utils.duplicate_call(self.call, "Copy", self.fixture.owner)
        document, _ = call_transfer.export_call(self.call)
        imported, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.owner, name="Imported"
        )
        for call in (copy, imported):
            check = call.workflow_steps.get(key="administrative_check")
            self.assertEqual(check.evaluation_tracks[2]["priority"], 2)

    def test_an_imported_track_without_a_key_gets_one(self):
        document, _ = call_transfer.export_call(self.call)
        for step in document["workflow_steps"]:
            if step["key"] == "administrative_check":
                step["evaluation_tracks"].append({"name": "Fast lane", "priority": 1})
        call, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.owner, name="Imported"
        )
        check = call.workflow_steps.get(key="administrative_check")
        self.assertEqual(check.evaluation_tracks[-1]["key"], "fast_lane")

    def test_only_a_decision_of_the_evaluation_assigns_tracks(self):
        for step in (self.evaluation, self.decision, self.technical):
            # The technical check could, but the call has such a step already.
            response = self.patch(step, evaluation_tracks=[{"name": "Other"}])
            self.assertEqual(response.status_code, 400, step)

    def test_a_condition_names_tracks_the_step_assigns(self):
        response = self.patch(self.report, run_condition=on(RESUBMISSION))
        self.assertEqual(response.status_code, 200, response.data)
        for condition in (
            on("fast"),
            on(),
            {"step": "technical-check", "tracks": [STANDARD]},
            {**on(STANDARD), "outcomes": ["eligible"]},
            {"step": "administrative_check", "tracks": [1]},
        ):
            response = self.patch(self.report, run_condition=condition)
            self.assertEqual(response.status_code, 400, condition)

    def test_a_track_a_condition_names_cannot_go(self):
        response = self.patch(self.check, evaluation_tracks=[TRACKS[0], TRACKS[2]])
        self.assertEqual(response.status_code, 400)

    def test_a_track_a_proposal_takes_cannot_go(self):
        self.patch(self.report, run_condition=None)
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            evaluation_track=RESUBMISSION
        )
        response = self.patch(self.check, evaluation_tracks=[TRACKS[0]])
        self.assertEqual(response.status_code, 400)
        self.assertIn("Resubmission", str(response.data))
        renamed = [TRACKS[0], {**TRACKS[1], "name": "Second try"}]
        response = self.patch(self.check, evaluation_tracks=renamed)
        self.assertEqual(response.status_code, 200, response.data)

    def test_copies_and_transfers_keep_the_tracks(self):
        copy = utils.duplicate_call(self.call, "Copy", self.fixture.owner)
        document, _ = call_transfer.export_call(self.call)
        imported, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.owner, name="Imported"
        )
        for call in (copy, imported):
            check = call.workflow_steps.get(key="administrative_check")
            self.assertEqual(check.evaluation_tracks, TRACKS)
            report = call.workflow_steps.get(key="report")
            self.assertEqual(report.run_condition, on(STANDARD, RESUBMISSION))

    def test_a_document_with_malformed_tracks_is_refused(self):
        document, _ = call_transfer.export_call(self.call)
        step = next(
            s for s in document["workflow_steps"] if s["key"] == "administrative_check"
        )
        for tracks in ("x", [1], [{"key": ["a"], "name": "A"}]):
            step["evaluation_tracks"] = tracks
            with self.assertRaises(call_transfer.serializers.ValidationError):
                call_transfer.import_call(
                    document, self.call.manager, self.fixture.owner, name="Imported"
                )

    def test_a_reviewer_does_not_read_the_settings(self):
        self.call.state = CallStates.ACTIVE
        self.call.save()
        self.client.force_authenticate(self.expert)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action="workflow_steps")
        )
        self.assertEqual(response.status_code, 200, response.data)
        for step in response.data:
            self.assertEqual(step["evaluation_tracks"], [])

    def test_the_checks_name_tracks_that_change_nothing(self):
        def codes():
            return {f["code"] for f in workflow_checks.check_call(self.call)}

        self.assertNotIn("evaluation_track_unused", codes())
        self.call.workflow_steps.filter(
            pk__in=(self.evaluation.pk, self.report.pk)
        ).update(run_condition={})
        self.assertIn("evaluation_track_unused", codes())

        def prioritise(*priorities):
            self.check.evaluation_tracks = [
                {**track, **({"priority": p} if p else {})}
                for track, p in zip(TRACKS, priorities, strict=True)
            ]
            self.check.save()

        # The same priority on every track orders nothing.
        prioritise(*[1] * len(TRACKS))
        self.assertIn("evaluation_track_unused", codes())
        prioritise(1, *[None] * (len(TRACKS) - 1))
        self.assertNotIn("evaluation_track_unused", codes())

    def test_the_diff_tells_a_changed_condition(self):
        before, _ = call_transfer.export_call(self.call)
        self.report.run_condition = on(RESUBMISSION)
        self.report.save()
        after, _ = call_transfer.export_call(self.call)
        self.assertIn("run_condition", str(workflow_diff.diff(before, after)))


class TracksAreFixedWithThePathTest(TracksMixin, test.APITestCase):
    """What the call's settings say after a proposal was submitted does not
    move it."""

    def test_a_track_added_later_is_not_given_to_it(self):
        self.submit()
        self.check.evaluation_tracks = [*TRACKS, {"key": "fast", "name": "Fast"}]
        self.check.save()
        response = self.finish(self.check, "eligible", evaluation_track="fast")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(self.check), ACTIVE)

    def test_a_later_default_does_not_apply_to_it(self):
        self.submit()
        self.check.evaluation_tracks = [
            {**track, "is_default": track["key"] == PRIORITY} for track in TRACKS
        ]
        self.check.save()
        self.finish(self.check, "eligible")
        self.assertEqual(self.proposal.evaluation_track, STANDARD)

    def test_a_track_it_may_still_be_given_cannot_be_removed(self):
        self.submit()
        self.report.run_condition = on(STANDARD)
        self.report.save()
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(
                self.call, action=f"workflow_steps/{self.check.uuid.hex}"
            ),
            {"evaluation_tracks": [TRACKS[0], TRACKS[2]]},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("evaluation_tracks", response.data)

    def test_the_default_is_recorded_when_the_check_lapses(self):
        self.submit()
        workflow_service.expire_step(self.instance(self.check))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.evaluation_track, STANDARD)
        self.assertEqual(self.status(self.evaluation), ACTIVE)
        self.assertEqual(self.move(PRIORITY).status_code, 200)


class DroppedWorkTest(TracksMixin, test.APITestCase):
    def test_an_evaluation_reopened_after_it_was_given_still_counts(self):
        self.check_in()
        review = self.review()
        review.summary_score = 4
        review.state = States.SUBMITTED
        review.save()
        slot = review.contribution
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.SUBMITTED)
        workflow_service.reopen_contribution(
            self.proposal,
            self.instance(self.evaluation),
            slot,
            self.manager,
            "Say more.",
        )
        review.refresh_from_db()
        self.assertEqual(review.state, States.IN_REVIEW)
        self.assertEqual(self.move(PRIORITY).status_code, 400)
        self.assertEqual(self.proposal.evaluation_track, STANDARD)

    def test_an_offer_of_a_review_lapses_with_the_step(self):
        batch = factories.AssignmentBatchFactory(
            call=self.call, call_step=self.evaluation
        )
        self.submit()
        item = factories.AssignmentItemFactory(batch=batch, proposal=self.proposal)
        self.finish(self.check, "eligible", evaluation_track=PRIORITY)
        item.refresh_from_db()
        self.assertEqual(item.status, AssignmentItemStatuses.EXPIRED)
        item.status = AssignmentItemStatuses.PENDING
        item.save()
        with self.assertRaises(exceptions.ValidationError):
            item.accept()

    def test_a_review_taken_on_early_closes_when_the_step_is_skipped(self):
        self.submit()
        review = self.review()
        self.finish(self.check, "eligible", evaluation_track=PRIORITY)
        review.refresh_from_db()
        self.assertEqual(review.state, States.REJECTED)

    def test_a_step_that_comes_back_is_announced_again(self):
        self.check_in()
        self.instance(self.evaluation)
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance(self.evaluation).pk
        ).update(sent_notifications=["overdue", "deadline_approaching:1"])
        self.assertEqual(self.move(PRIORITY).status_code, 200)
        self.assertEqual(self.move(STANDARD).status_code, 200)
        sent = self.instance(self.evaluation).sent_notifications
        self.assertNotIn("overdue", sent)
        self.assertNotIn("deadline_approaching:1", sent)

    def test_the_applicant_hears_of_a_decision_the_change_leads_to(self):
        self.check_in()
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal=self.proposal, call_step__in=[self.technical, self.report]
        ).update(status=SKIPPED)
        self.instance(self.decision).delete()
        with mock.patch(
            "waldur_mastermind.proposal.tasks.notify_proposal_decision"
        ) as notify:
            response = self.move(PRIORITY)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)
        notify.assert_called_once()


class ParallelCheckTest(TracksMixin, test.APITestCase):
    def test_the_track_changes_while_a_step_beside_the_check_runs(self):
        self.check_in()
        first = self.instance(self.check)
        later = self.instance(self.technical)
        # The technical check stands beside the office's, before it.
        models.ProposalWorkflowStepInstance.objects.filter(pk=later.pk).update(
            stage=first.stage, order=first.order - 1 if first.order else 0
        )
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance(self.evaluation).pk
        ).update(status=PENDING)
        self.assertIsNone(
            workflow_service.track_change_refusal(
                self.proposal, workflow_service.track_step_instance(self.proposal)
            )
        )


class ScoreWaiverLimitsTest(TracksMixin, test.APITestCase):
    def test_a_disabled_step_waives_nothing(self):
        self.check_in(PRIORITY)
        self.finish(self.technical, "approved")
        decision = self.instance(self.decision)
        self.assertTrue(contributions.unscored_by_track(decision))
        self.proposal.workflow_step_instances.filter(status=SKIPPED).update(
            completed_at=None
        )
        self.assertFalse(contributions.unscored_by_track(decision))


class RoundStepsTest(TracksMixin, test.APITestCase):
    def test_a_proposal_whose_track_leaves_a_step_out_is_not_before_it(self):
        self.check_in(PRIORITY)
        report = self.instance(self.report)
        self.assertEqual(report.status, PENDING)
        self.assertEqual(contributions.ruled_out_by_track([report]), {report.pk})
        standing = round_steps.standing(self.proposal.round, self.report)
        self.assertEqual(standing["before"], [])

    def test_one_not_checked_yet_is(self):
        self.submit()
        standing = round_steps.standing(self.proposal.round, self.report)
        self.assertEqual(standing["before"], [self.proposal.pk])


class TrackKeysTest(test.APISimpleTestCase):
    def test_a_name_without_latin_letters_gets_a_key(self):
        tracks = evaluation_tracks.clean([{"name": "Приоритет"}, {"name": "!!"}])
        self.assertEqual([t["key"] for t in tracks], ["track_1", "track_2"])

    def test_a_long_name_gets_a_valid_key(self):
        name = "a" * 63 + " and more"
        (track,) = evaluation_tracks.clean([{"name": name}])
        self.assertEqual(track["key"], "a" * 63)

    def test_control_characters_are_refused(self):
        with self.assertRaises(ValidationError):
            evaluation_tracks.clean([{"name": "a\x00b"}])

    def test_a_step_completed_again_keeps_the_track(self):
        self.assertEqual(
            evaluation_tracks.suggested_key(TRACKS, PRIORITY),
            PRIORITY,
        )
        self.assertEqual(evaluation_tracks.choose(TRACKS), STANDARD)
