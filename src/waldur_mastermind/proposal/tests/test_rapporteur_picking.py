"""Picking rapporteurs from a round's available experts: the experts'
availability per round, their workload in the picker, the call managers'
approval of a chair's picks, and the round's assignment summary per panel."""

import csv
import io
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, proposal_roles, views
from waldur_mastermind.proposal.enums import (
    ExpertAvailabilityAnswers,
    ExpertiseProficiencyLevels,
    PickApprovalStates,
    ProposalStates,
    ReviewerStandings,
    RoundLifecycleStates,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_panels import PanelsTestMixin
from waldur_mastermind.proposal.tests.test_proposal_roles import call_url

AVAILABILITY_URL = "http://testserver/api/proposal-expert-availability/"


class RapporteurStepMixin(PanelsTestMixin):
    """The physics proposal waits at the rapporteur assignment, picked by
    the physics panel's chair."""

    def setUp(self):
        super().setUp()
        self.round = self.proposal.round
        self.reach_chair_step()
        proposal_roles.confirm_no_conflict(self.chair_assignment())
        self.complete("done")
        self.assertEqual(self.proposal.workflow_step, "rapporteur-assignment")

    def set_call(self, **values):
        models.Call.objects.filter(pk=self.call.pk).update(**values)
        self.call.refresh_from_db()

    def candidates(self, by=None):
        self.client.force_authenticate(by or self.p_chair)
        response = self.client.get(
            factories.ProposalFactory.get_url(
                self.proposal, action="role_assignment_candidates"
            ),
            {"role_uuid": self.rapporteur.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["uuid"]: row for row in response.data}

    def pick(self, user, by=None, is_lead=False):
        self.client.force_authenticate(by or self.p_chair)
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="role_assignments"),
            {
                "role_uuid": self.rapporteur.uuid.hex,
                "user_uuid": user.uuid.hex,
                "is_lead": is_lead,
            },
        )

    def answer(self, user, available, call_round=None):
        self.client.force_authenticate(user)
        return self.client.post(
            f"{AVAILABILITY_URL}answer/",
            {"round_uuid": (call_round or self.round).uuid.hex, "available": available},
        )

    def decide(self, user, decision, by=None):
        self.client.force_authenticate(by or self.manager)
        return self.client.post(
            call_url(self.call, "set-expert-availability"),
            {
                "round_uuid": self.round.uuid.hex,
                "user_uuid": user.uuid.hex,
                "decision": decision,
                "note": "Checked with the expert",
            },
            format="json",
        )


class ExpertAnswerTest(RapporteurStepMixin, test.APITestCase):
    def test_an_expert_lists_the_rounds_they_sit_for_and_answers(self):
        self.client.force_authenticate(self.p_1)
        response = self.client.get(AVAILABILITY_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [row] = response.data
        self.assertEqual(row["round_uuid"], self.round.uuid.hex)
        self.assertIsNone(row["expert_answer"])
        self.assertFalse(row["is_available"])
        self.assertEqual(
            [panel["name"] for panel in row["panels"]], [self.physics_panel.name]
        )

        response = self.answer(self.p_1, True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["expert_answer"], "available")
        self.assertTrue(response.data["is_available"])

        response = self.answer(self.p_1, False)
        self.assertEqual(response.data["expert_answer"], "unavailable")
        self.assertFalse(response.data["is_available"])

    def test_someone_off_the_panel_cannot_answer(self):
        outsider = structure_factories.UserFactory()
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(AVAILABILITY_URL).data, [])
        response = self.answer(outsider, True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_no_answer_once_the_round_results_are_out(self):
        models.Round.objects.filter(pk=self.round.pk).update(
            lifecycle_state=RoundLifecycleStates.RESULTS_PUBLISHED
        )
        response = self.answer(self.p_1, True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OfficeDecisionTest(RapporteurStepMixin, test.APITestCase):
    def test_the_office_decision_counts_over_the_expert_answer(self):
        self.answer(self.p_1, True)
        response = self.decide(self.p_1, ExpertAvailabilityAnswers.UNAVAILABLE)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["expert_answer"], "available")
        self.assertEqual(response.data["office_decision"], "unavailable")
        self.assertEqual(
            response.data["office_decided_by_full_name"], self.manager.full_name
        )
        self.assertFalse(response.data["is_available"])

        # Cleared, the expert's own answer counts again.
        response = self.decide(self.p_1, None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["office_decision"])
        self.assertTrue(response.data["is_available"])

    def test_the_office_marks_available_an_expert_who_did_not_answer(self):
        response = self.decide(self.p_2, ExpertAvailabilityAnswers.AVAILABLE)
        self.assertTrue(response.data["is_available"])
        self.assertIsNone(response.data["expert_answer"])

    def test_only_a_panel_member_of_the_round_gets_a_decision(self):
        outsider = structure_factories.UserFactory()
        response = self.decide(outsider, ExpertAvailabilityAnswers.AVAILABLE)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_chair_or_an_expert_cannot_decide(self):
        for user in (self.p_chair, self.p_1):
            response = self.decide(self.p_2, ExpertAvailabilityAnswers.AVAILABLE, user)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_who_reads_a_round_availability(self):
        self.answer(self.p_1, True)
        url = call_url(self.call, "expert-availability")
        own = {
            "round_uuid": self.round.uuid.hex,
            "panel_uuid": self.physics_panel.uuid.hex,
        }

        self.client.force_authenticate(self.manager)
        response = self.client.get(url, {"round_uuid": self.round.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertCountEqual(
            [row["user_uuid"] for row in response.data],
            [
                u.uuid.hex
                for u in (
                    self.p_chair,
                    self.p_1,
                    self.p_2,
                    self.c_chair,
                    self.c_1,
                    self.c_2,
                )
            ],
        )

        # The chair, for their own panel only.
        self.client.force_authenticate(self.p_chair)
        response = self.client.get(url, own)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertCountEqual(
            [row["user_uuid"] for row in response.data],
            [u.uuid.hex for u in (self.p_chair, self.p_1, self.p_2)],
        )
        available = {row["user_uuid"]: row["is_available"] for row in response.data}
        self.assertTrue(available[self.p_1.uuid.hex])
        response = self.client.get(
            url,
            {
                "round_uuid": self.round.uuid.hex,
                "panel_uuid": self.chemistry_panel.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # A member, not the chair, does not read it.
        self.client.force_authenticate(self.p_1)
        self.assertEqual(
            self.client.get(url, own).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_a_chair_without_a_signed_contract_does_not_read_it(self):
        self.set_call(requires_expert_contract=True)
        self.client.force_authenticate(self.p_chair)
        response = self.client.get(
            call_url(self.call, "expert-availability"),
            {
                "round_uuid": self.round.uuid.hex,
                "panel_uuid": self.physics_panel.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class CandidateAvailabilityTest(RapporteurStepMixin, test.APITestCase):
    def test_without_the_setting_every_member_is_a_candidate_with_their_answer(self):
        self.answer(self.p_1, True)
        self.answer(self.p_2, False)
        candidates = self.candidates()
        self.assertCountEqual(
            candidates, [u.uuid.hex for u in (self.p_chair, self.p_1, self.p_2)]
        )
        self.assertEqual(candidates[self.p_1.uuid.hex]["availability"], "available")
        self.assertEqual(candidates[self.p_2.uuid.hex]["availability"], "unavailable")
        self.assertIsNone(candidates[self.p_chair.uuid.hex]["availability"])
        response = self.pick(self.p_2)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_with_the_setting_only_available_members_are_candidates(self):
        self.set_call(evaluators_need_availability=True)
        self.answer(self.p_1, True)
        self.answer(self.p_2, True)
        # The office overrides the expert's answer.
        self.decide(self.p_2, ExpertAvailabilityAnswers.UNAVAILABLE)
        candidates = self.candidates()
        self.assertEqual(list(candidates), [self.p_1.uuid.hex])
        self.assertFalse(candidates[self.p_1.uuid.hex]["availability_set_by_office"])

        refused = self.pick(self.p_2)
        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not available", str(refused.data))
        # The call manager too: they mark the expert available first.
        refused = self.pick(self.p_2, by=self.manager)
        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST)
        self.decide(self.p_2, ExpertAvailabilityAnswers.AVAILABLE)
        response = self.pick(self.p_2)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_the_step_says_too_few_members_are_available(self):
        self.set_call(evaluators_need_availability=True)
        self.answer(self.p_1, True)
        reason = proposal_roles.missing_holders(self.proposal, self.rapporteur_step)
        self.assertIn("available for the round", reason)


class WorkloadTest(RapporteurStepMixin, test.APITestCase):
    def hold_elsewhere(self, user, is_lead):
        other = factories.ProposalFactory(
            round=self.round,
            state=ProposalStates.IN_REVIEW,
            panel=self.physics_panel,
        )
        return models.ProposalRoleAssignment.objects.create(
            proposal=other, role=self.rapporteur, user=user, is_lead=is_lead
        )

    def test_each_candidate_shows_their_rounds_workload(self):
        self.hold_elsewhere(self.p_1, is_lead=True)
        self.hold_elsewhere(self.p_1, is_lead=False)
        self.hold_elsewhere(self.p_1, is_lead=False)
        revoked = self.hold_elsewhere(self.p_2, is_lead=True)
        proposal_roles.revoke(revoked, None)
        # Another round's holdings are not this round's workload.
        models.ProposalRoleAssignment.objects.create(
            proposal=factories.ProposalFactory(
                round=factories.RoundFactory(call=self.call),
                state=ProposalStates.IN_REVIEW,
            ),
            role=self.rapporteur,
            user=self.p_2,
        )
        candidates = self.candidates()
        p_1 = candidates[self.p_1.uuid.hex]
        self.assertEqual(
            (p_1["round_count"], p_1["round_lead_count"], p_1["round_second_count"]),
            (3, 1, 2),
        )
        self.assertIsNone(p_1["workload_limit"])
        self.assertFalse(p_1["workload_warning"])
        self.assertEqual(candidates[self.p_2.uuid.hex]["round_count"], 0)

    def test_a_candidate_at_the_call_limit_is_flagged(self):
        self.set_call(evaluator_workload_limit=2)
        self.hold_elsewhere(self.p_1, is_lead=True)
        self.hold_elsewhere(self.p_1, is_lead=False)
        self.hold_elsewhere(self.p_2, is_lead=False)
        candidates = self.candidates()
        self.assertTrue(candidates[self.p_1.uuid.hex]["workload_warning"])
        self.assertFalse(candidates[self.p_2.uuid.hex]["workload_warning"])
        self.assertEqual(candidates[self.p_1.uuid.hex]["workload_limit"], 2)
        # A warning, not a refusal.
        response = self.pick(self.p_1)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class ExpertiseMatchTest(RapporteurStepMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            name="Quantum lattice simulations",
            project_summary="Simulating quantum spin lattices on supercomputers.",
            description="",
        )
        self.proposal.refresh_from_db()

    def profile(self, user, *keywords, biography=""):
        profile = factories.ReviewerProfileFactory(user=user, biography=biography)
        for keyword in keywords:
            factories.ReviewerExpertiseFactory(
                reviewer_profile=profile,
                expertise_keyword=keyword,
                proficiency_level=ExpertiseProficiencyLevels.EXPERT,
            )
        return profile

    def test_candidates_are_listed_best_match_first(self):
        self.profile(self.p_1, "botany")
        self.profile(self.p_2, "quantum", "lattice")
        response_order = list(self.candidates())
        self.assertEqual(
            response_order,
            [self.p_2.uuid.hex, self.p_1.uuid.hex, self.p_chair.uuid.hex],
        )
        candidates = self.candidates()
        self.assertGreater(candidates[self.p_2.uuid.hex]["expertise_match"], 0)
        self.assertEqual(candidates[self.p_1.uuid.hex]["expertise_match"], 0)
        # Without a reviewer profile there is nothing to match: last, no score.
        self.assertIsNone(candidates[self.p_chair.uuid.hex]["expertise_match"])

    def test_equal_matches_are_listed_by_name(self):
        for user, name in ((self.p_chair, "Zed"), (self.p_1, "Bea"), (self.p_2, "Al")):
            user.first_name = name
            user.save(update_fields=["first_name"])
            self.profile(user, "botany")
        self.assertEqual(
            list(self.candidates()),
            [self.p_2.uuid.hex, self.p_1.uuid.hex, self.p_chair.uuid.hex],
        )

    def test_the_best_matches_are_kept_under_the_limit(self):
        self.profile(self.p_1, "botany")
        self.profile(self.p_2, "quantum")
        with mock.patch.object(views.ProposalViewSet, "CANDIDATES_LIMIT", 1):
            candidates = self.candidates()
        self.assertEqual(list(candidates), [self.p_2.uuid.hex])

    def test_the_chair_sees_only_the_score(self):
        self.profile(self.p_2, "quantum", biography="Spin systems.")
        row = self.candidates()[self.p_2.uuid.hex]
        self.assertNotIn("matched_keywords", row)
        self.assertNotIn("biography", row)
        self.assertIsInstance(row["expertise_match"], float)

    def test_one_shared_generic_word_is_not_a_high_match(self):
        # Alone on the panel with a profile: the corpus is their profile and
        # the proposal, which a plain IDF would score 1.0 on one shared word.
        self.profile(
            self.p_1,
            biography="Teaching, management and outreach on supercomputers.",
        )
        match = self.candidates()[self.p_1.uuid.hex]["expertise_match"]
        self.assertLess(match, 0.3)

    def test_a_specialist_outranks_a_generalist_on_a_two_expert_panel(self):
        self.profile(
            self.p_1,
            biography="Teaching, management and outreach on supercomputers.",
        )
        self.profile(self.p_2, biography="Quantum spin lattices and their simulations.")
        candidates = self.candidates()
        self.assertEqual(list(candidates)[:2], [self.p_2.uuid.hex, self.p_1.uuid.hex])
        self.assertGreater(
            candidates[self.p_2.uuid.hex]["expertise_match"],
            2 * candidates[self.p_1.uuid.hex]["expertise_match"],
        )

    def test_a_profile_out_of_good_standing_is_not_scored(self):
        self.profile(self.p_1, "quantum")
        profile = self.profile(self.p_2, "quantum")
        profile.standing = ReviewerStandings.SUSPENDED
        profile.save(update_fields=["standing"])
        candidates = self.candidates()
        self.assertGreater(candidates[self.p_1.uuid.hex]["expertise_match"], 0)
        self.assertIsNone(candidates[self.p_2.uuid.hex]["expertise_match"])
        self.assertEqual(list(candidates)[0], self.p_1.uuid.hex)

    @override_config(REVIEWER_PROFILES_ENABLED=False)
    def test_nothing_is_scored_while_reviewer_profiles_are_off(self):
        self.profile(self.p_1, "quantum")
        candidates = self.candidates()
        self.assertTrue(
            all(row["expertise_match"] is None for row in candidates.values())
        )

    def count_candidate_queries(self):
        self.client.force_authenticate(self.p_chair)
        url = factories.ProposalFactory.get_url(
            self.proposal, action="role_assignment_candidates"
        )
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, {"role_uuid": self.rapporteur.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return len(queries)

    def test_queries_do_not_grow_with_the_candidates(self):
        self.profile(self.p_1, "quantum")
        factories.ReviewerPublicationFactory(
            reviewer_profile=self.p_1.reviewer_profile, publication_year=2026
        )
        before = self.count_candidate_queries()
        for _ in range(4):
            user = self.panel_member()
            self.physics_panel.members.add(user)
            profile = self.profile(user, "lattice", "spin")
            factories.ReviewerPublicationFactory(
                reviewer_profile=profile, publication_year=2026
            )
        self.assertEqual(len(self.candidates()), 7)
        self.assertEqual(self.count_candidate_queries(), before)


class PickApprovalTest(RapporteurStepMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.set_call(evaluator_picks_need_approval=True)

    def decide_pick(self, action, assignment_uuid, by=None, **data):
        self.client.force_authenticate(by or self.manager)
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action=action),
            {"assignment_uuid": assignment_uuid, **data},
        )

    def test_without_the_setting_a_chair_pick_takes_effect_at_once(self):
        self.set_call(evaluator_picks_need_approval=False)
        response = self.pick(self.p_1, is_lead=True)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["approval_state"], "")
        self.assertTrue(
            proposal_roles.holds_role(self.p_1, self.proposal, self.rapporteur)
        )

    def test_a_chair_pick_waits_for_approval_and_then_takes_effect(self):
        response = self.pick(self.p_1, is_lead=True)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["approval_state"], PickApprovalStates.PROPOSED)
        pick_uuid = response.data["uuid"]
        self.assertFalse(
            proposal_roles.holds_role(self.p_1, self.proposal, self.rapporteur)
        )
        # The expert does not see it among their roles yet.
        self.client.force_authenticate(self.p_1)
        mine = self.client.get("http://testserver/api/proposal-role-assignments/")
        self.assertEqual(mine.data, [])
        # Counted against the holders, and the step waits for the approval.
        self.pick(self.p_2)
        reason = proposal_roles.missing_holders(self.proposal, self.rapporteur_step)
        self.assertIn("await a call manager's approval", reason)

        # The office lists what waits.
        self.client.force_authenticate(self.manager)
        waiting = self.client.get(
            "http://testserver/api/proposal-role-assignments/",
            {"approval_state": "proposed", "round_uuid": self.round.uuid.hex},
        )
        self.assertEqual(len(waiting.data), 2)

        response = self.decide_pick("approve_role_assignment", pick_uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["approval_state"], PickApprovalStates.APPROVED)
        self.assertTrue(
            proposal_roles.holds_role(self.p_1, self.proposal, self.rapporteur)
        )

    def test_a_rejected_pick_goes_back_to_the_chair_with_the_reason(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        response = self.decide_pick(
            "reject_role_assignment", pick_uuid, reason="Co-author of the PI."
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["approval_state"], PickApprovalStates.REJECTED)
        self.assertFalse(response.data["is_active"])

        self.client.force_authenticate(self.p_chair)
        history = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="role_assignments"),
            {"include_revoked": "true"},
        )
        [rejected] = [row for row in history.data if row["uuid"] == pick_uuid]
        self.assertEqual(rejected["approval_reason"], "Co-author of the PI.")
        self.assertEqual(rejected["approval_state"], PickApprovalStates.REJECTED)
        # The chair picks again, the same expert included.
        response = self.pick(self.p_2)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_reject_needs_a_reason(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        response = self.decide_pick("reject_role_assignment", pick_uuid)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_chair_withdraws_their_own_proposed_pick(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        self.client.force_authenticate(self.p_chair)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="revoke_role_assignment"
            ),
            {"assignment_uuid": pick_uuid},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["is_active"])

    def test_a_call_manager_pick_needs_no_approval(self):
        response = self.pick(self.p_1, by=self.manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["approval_state"], "")

    def test_only_the_call_managers_decide_a_pick(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        for user in (self.p_chair, self.p_1, self.fixture.proposal_creator):
            response = self.decide_pick("approve_role_assignment", pick_uuid, by=user)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, user)
            response = self.decide_pick(
                "reject_role_assignment", pick_uuid, by=user, reason="No"
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, user)

    def test_an_approved_pick_cannot_be_decided_again(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        self.decide_pick("approve_role_assignment", pick_uuid)
        response = self.decide_pick("approve_role_assignment", pick_uuid)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_conflict_recorded_meanwhile_blocks_the_approval(self):
        pick_uuid = self.pick(self.p_1).data["uuid"]
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.p_1),
            proposal=self.proposal,
            call=self.call,
        )
        response = self.decide_pick("approve_role_assignment", pick_uuid)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("conflict of interest", str(response.data))


class AssignmentSummaryTest(RapporteurStepMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.set_call(evaluator_workload_limit=1)
        self.pick(self.p_1, is_lead=True, by=self.manager)
        # A second physics proposal with no rapporteur yet.
        self.bare = factories.ProposalFactory(
            round=self.round, state=ProposalStates.IN_REVIEW, panel=self.physics_panel
        )
        # A chemistry proposal, which the physics chair never sees.
        self.chemistry = factories.ProposalFactory(
            round=self.round,
            state=ProposalStates.IN_REVIEW,
            panel=self.chemistry_panel,
        )
        models.ProposalRoleAssignment.objects.create(
            proposal=self.chemistry, role=self.rapporteur, user=self.c_1
        )
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.p_2),
            proposal=self.proposal,
            call=self.call,
        )

    def summary(self, user, panel=None, action="assignment-summary", **extra):
        self.client.force_authenticate(user)
        params = {"round_uuid": self.round.uuid.hex, **extra}
        if panel is not None:
            params["panel_uuid"] = panel.uuid.hex
        return self.client.get(call_url(self.call, action), params)

    def test_the_call_manager_reads_every_panel(self):
        response = self.summary(self.manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        experts = {
            (row["panel_name"], row["full_name"]): row
            for row in response.data["experts"]
        }
        p_1 = experts[("Physics", self.p_1.full_name)]
        self.assertEqual(p_1["round_lead_count"], 1)
        self.assertTrue(p_1["workload_warning"])
        self.assertEqual(
            [h["proposal_uuid"] for h in p_1["holdings"]], [self.proposal.uuid.hex]
        )
        self.assertTrue(p_1["holdings"][0]["is_lead"])
        self.assertTrue(experts[("Physics", self.p_chair.full_name)]["is_chair"])
        self.assertEqual(len(experts[("Chemistry", self.c_1.full_name)]["holdings"]), 1)

        gaps = {
            (gap["proposal_uuid"], gap["missing_holders"], gap["missing_lead"])
            for gap in response.data["gaps"]
        }
        self.assertIn((self.proposal.uuid.hex, 1, False), gaps)
        self.assertIn((self.bare.uuid.hex, 2, True), gaps)
        self.assertIn((self.chemistry.uuid.hex, 1, True), gaps)

        [conflict] = response.data["pending_conflicts"]
        self.assertEqual(conflict["user_uuid"], self.p_2.uuid.hex)
        self.assertEqual(conflict["proposal_uuid"], self.proposal.uuid.hex)

    def test_the_chair_reads_their_own_panel_without_conflicts(self):
        response = self.summary(self.p_chair, self.physics_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {row["panel_name"] for row in response.data["experts"]}, {"Physics"}
        )
        self.assertNotIn(
            self.chemistry.uuid.hex,
            {gap["proposal_uuid"] for gap in response.data["gaps"]},
        )
        self.assertIsNone(response.data["pending_conflicts"])

    def test_the_chair_names_their_panel(self):
        response = self.summary(self.p_chair)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.summary(self.p_chair, self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_members_applicants_and_outsiders_do_not_read_it(self):
        for user in (
            self.p_1,
            self.fixture.proposal_creator,
            structure_factories.UserFactory(),
        ):
            response = self.summary(user, self.physics_panel)
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                user,
            )

    def test_a_round_is_required(self):
        self.client.force_authenticate(self.manager)
        response = self.client.get(call_url(self.call, "assignment-summary"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_summary_exports_as_csv_and_xlsx(self):
        response = self.summary(
            self.manager, self.physics_panel, action="export-assignment-summary"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = list(
            csv.reader(io.StringIO(b"".join(response.streaming_content).decode()))
        )
        self.assertEqual(rows[0][0], "Section")
        self.assertEqual(len({len(row) for row in rows}), 1)
        sections = {row[0] for row in rows[1:]}
        self.assertEqual(sections, {"Expert", "Gap", "Pending conflict"})
        lead = [
            row for row in rows if row[0] == "Expert" and row[2] == self.p_1.full_name
        ]
        self.assertEqual(lead[0][12], "lead")

        response = self.summary(
            self.p_chair,
            self.physics_panel,
            action="export-assignment-summary",
            file_format="xlsx",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("spreadsheetml", response["Content-Type"])

    def test_the_chairs_export_has_no_conflicts(self):
        response = self.summary(
            self.p_chair, self.physics_panel, action="export-assignment-summary"
        )
        rows = list(
            csv.reader(io.StringIO(b"".join(response.streaming_content).decode()))
        )
        self.assertNotIn("Pending conflict", {row[0] for row in rows})

    def test_a_proposed_pick_shows_as_a_gap_waiting_for_approval(self):
        self.set_call(evaluator_picks_need_approval=True)
        # A third member: the other one has a conflict.
        p_3 = self.panel_member()
        self.physics_panel.members.add(p_3)
        response = self.pick(p_3)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.summary(self.manager, self.physics_panel)
        [gap] = [
            gap
            for gap in response.data["gaps"]
            if gap["proposal_uuid"] == self.proposal.uuid.hex
        ]
        self.assertEqual((gap["proposed"], gap["missing_holders"]), (1, 0))


class CallSettingsTest(PanelsTestMixin, test.APITestCase):
    def test_the_call_manager_sets_the_picking_settings(self):
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            f"http://testserver/api/proposal-protected-calls/{self.call.uuid.hex}/",
            {
                "evaluators_need_availability": True,
                "evaluator_picks_need_approval": True,
                "evaluator_workload_limit": 6,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertTrue(self.call.evaluators_need_availability)
        self.assertTrue(self.call.evaluator_picks_need_approval)
        self.assertEqual(self.call.evaluator_workload_limit, 6)

    def test_the_settings_are_off_by_default(self):
        call = factories.CallFactory()
        self.assertFalse(call.evaluators_need_availability)
        self.assertFalse(call.evaluator_picks_need_approval)
        self.assertIsNone(call.evaluator_workload_limit)


class RoundTeamAvailabilityTest(PanelsTestMixin, test.APITestCase):
    def test_an_expert_answers_only_for_the_rounds_they_sit_for(self):
        call_round = self.proposal.round
        other = factories.RoundFactory(call=self.call)
        member = structure_factories.UserFactory()
        other.add_user(member, CallRole.PANEL_MEMBER)
        self.client.force_authenticate(member)
        rounds = [row["round_uuid"] for row in self.client.get(AVAILABILITY_URL).data]
        self.assertEqual(rounds, [other.uuid.hex])
        response = self.client.post(
            f"{AVAILABILITY_URL}answer/",
            {"round_uuid": call_round.uuid.hex, "available": True},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
