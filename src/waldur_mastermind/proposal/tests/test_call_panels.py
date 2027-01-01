"""Call panels: routing a proposal to the panel covering its domain, and
staffing its evaluator roles from that panel's chair and members."""

import datetime

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.models import Notification
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    activity,
    call_transfer,
    contributions,
    models,
    proposal_roles,
    utils,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    EvaluationStart,
    ProposalRoleEligibility,
    ProposalStates,
    ResponsibleRoles,
    ResultsPublication,
    StepKinds,
    TransitionModes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_steps import CallStepsTestMixin
from waldur_mastermind.proposal.tests.test_proposal_roles import call_url


class PanelsTestMixin(CallStepsTestMixin):
    """Two panels, physics and chemistry, each with a chair and members; a
    chair assignment step after the administrative check, then the
    rapporteurs' assignment."""

    def setUp(self):
        super().setUp()
        self.manager = self.fixture.call_manager
        self.physics = structure_factories.ScienceDomainFactory(name="Physics")
        self.astro = structure_factories.ScienceSubDomainFactory(
            domain=self.physics, name="Astrophysics"
        )
        self.plasma = structure_factories.ScienceSubDomainFactory(
            domain=self.physics, name="Plasma"
        )
        self.chemistry = structure_factories.ScienceDomainFactory(name="Chemistry")
        self.materials = structure_factories.ScienceSubDomainFactory(
            domain=self.chemistry, name="Materials"
        )
        self.p_chair, self.p_1, self.p_2 = (self.panel_member() for _ in range(3))
        self.c_chair, self.c_1, self.c_2 = (self.panel_member() for _ in range(3))
        self.physics_panel = self.make_panel(
            "Physics", self.p_chair, [self.p_1, self.p_2], domains=[self.physics]
        )
        self.chemistry_panel = self.make_panel(
            "Chemistry",
            self.c_chair,
            [self.c_1, self.c_2],
            domains=[self.chemistry],
            sub_domains=[self.plasma],
        )
        self.chair_role = models.CallProposalRole.objects.create(
            call=self.call,
            key="domain_panel_chair",
            name="Domain Panel Chair",
            eligible_from=ProposalRoleEligibility.PANEL_CHAIR,
            min_holders=1,
            max_holders=1,
        )
        self.rapporteur = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.PANEL_MEMBER,
            min_holders=2,
            max_holders=2,
            allows_lead=True,
        )
        self.chair_step = self.add_step(
            "chair-assignment",
            StepKinds.ASSIGNMENT,
            "Domain Panel Chair assignment",
            1,
            requires_coi_confirmation=True,
        )
        self.chair_step.assigns_roles.set([self.chair_role])
        self.rapporteur_step = self.add_step(
            "rapporteur-assignment",
            StepKinds.ASSIGNMENT,
            "Rapporteur assignment",
            2,
            completer=ResponsibleRoles.PROPOSAL_ROLE,
            completer_proposal_role=self.chair_role,
        )
        self.rapporteur_step.assigns_roles.set([self.rapporteur])
        factories.set_science_fields(self.proposal, (self.astro, 100))

    def panel_member(self):
        user = structure_factories.UserFactory()
        self.call.add_user(user, CallRole.PANEL_MEMBER)
        return user

    def make_panel(self, name, chair, members, domains=(), sub_domains=()):
        panel = models.CallPanel.objects.create(call=self.call, name=name, chair=chair)
        panel.members.set([chair, *members])
        panel.science_domains.set(domains)
        panel.science_sub_domains.set(sub_domains)
        return panel

    def panels_url(self, panel=None):
        url = call_url(self.call, "panels")
        return url if panel is None else f"{url}{panel.uuid.hex}/"

    def reach_chair_step(self):
        self.submit()
        response = self.complete("eligible")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.workflow_step, "chair-assignment")

    def set_panel(self, panel, user=None):
        self.client.force_authenticate(user or self.manager)
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="set_panel"),
            {"panel": panel.uuid.hex if panel else None},
            format="json",
        )

    def assign(self, user, role, by=None):
        self.client.force_authenticate(by or self.manager)
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="role_assignments"),
            {"role_uuid": role.uuid.hex, "user_uuid": user.uuid.hex},
        )

    def chair_assignment(self):
        return proposal_roles.active_assignments(self.proposal, self.chair_role).first()


class PanelConfigurationTest(PanelsTestMixin, test.APITestCase):
    def test_call_manager_defines_a_panel(self):
        member = self.panel_member()
        earth = structure_factories.ScienceDomainFactory(name="Earth")
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.panels_url(),
            {
                "name": "Earth System Sciences",
                "members": [member.uuid.hex],
                "chair": member.uuid.hex,
                "science_domains": [earth.uuid.hex],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["key"], "earth-system-sciences")
        self.assertEqual(response.data["chair"], member.uuid.hex)
        self.assertEqual(response.data["members"], [member.uuid.hex])
        panel = models.CallPanel.objects.get(uuid=response.data["uuid"])
        self.assertEqual(list(panel.science_domains.all()), [earth])

    def test_members_must_be_panel_members_of_the_call(self):
        outsider = structure_factories.UserFactory()
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.panels_url(),
            {"name": "Other", "members": [outsider.uuid.hex]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("members", response.data)

    def test_chair_must_be_a_member(self):
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            self.panels_url(self.physics_panel),
            {"name": "Physics", "chair": self.c_1.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("chair", response.data)

    def test_a_domain_goes_to_one_panel_only(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.panels_url(),
            {"name": "Again", "science_domains": [self.physics.uuid.hex]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("science_domains", response.data)

        response = self.client.patch(
            self.panels_url(self.physics_panel),
            {"name": "Physics", "science_sub_domains": [self.plasma.uuid.hex]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("science_sub_domains", response.data)

    def test_panel_members_read_and_reviewers_do_not(self):
        self.client.force_authenticate(self.p_1)
        response = self.client.get(self.panels_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        response = self.client.post(self.panels_url(), {"name": "Mine"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        self.client.force_authenticate(reviewer)
        self.assertIn(
            self.client.get(self.panels_url()).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertIn(
            self.client.get(self.panels_url(self.physics_panel)).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_a_panel_with_proposals_cannot_be_deleted(self):
        self.reach_chair_step()
        self.client.force_authenticate(self.manager)
        response = self.client.delete(self.panels_url(self.physics_panel))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.delete(self.panels_url(self.chemistry_panel))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_revoking_the_panel_member_role_takes_the_user_off_panels(self):
        self.call.remove_user(self.p_chair)
        self.physics_panel.refresh_from_db()
        self.assertIsNone(self.physics_panel.chair)
        self.assertNotIn(self.p_chair, self.physics_panel.members.all())

    def test_a_chair_role_has_at_most_one_holder(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            call_url(self.call, "proposal_roles"),
            {
                "name": "Chairs",
                "eligible_from": ProposalRoleEligibility.PANEL_CHAIR,
                "min_holders": 2,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("min_holders", response.data)

    def test_staffing_counts_the_smallest_panel(self):
        self.assertEqual(proposal_roles.eligible_count(self.rapporteur), 3)
        self.assertIsNone(proposal_roles.holders_shortfall(self.rapporteur))
        self.chemistry_panel.members.set([self.c_chair])
        self.assertEqual(proposal_roles.eligible_count(self.rapporteur), 1)
        self.assertIn("Chemistry", proposal_roles.holders_shortfall(self.rapporteur))
        self.chemistry_panel.chair = None
        self.chemistry_panel.save()
        self.assertEqual(proposal_roles.eligible_count(self.chair_role), 0)
        self.assertIn("no chair", proposal_roles.holders_shortfall(self.chair_role))


class RoutingTest(PanelsTestMixin, test.APITestCase):
    def test_routed_by_domain_when_evaluation_starts(self):
        self.submit()
        self.assertEqual(self.proposal.panel, self.physics_panel)
        self.assertTrue(
            Event.objects.filter(event_type="proposal_panel_changed").exists()
        )

    def test_a_sub_domain_mapping_wins_over_its_domain(self):
        factories.set_science_fields(self.proposal, (self.plasma, 100))
        self.submit()
        self.assertEqual(self.proposal.panel, self.chemistry_panel)

    def test_the_largest_share_routes(self):
        factories.set_science_fields(
            self.proposal, (self.astro, 30), (self.materials, 70)
        )
        self.submit()
        self.assertEqual(self.proposal.panel, self.chemistry_panel)

    def test_a_tie_goes_to_the_field_listed_first(self):
        factories.set_science_fields(
            self.proposal, (self.materials, 50), (self.astro, 50)
        )
        self.submit()
        self.assertEqual(self.proposal.panel, self.chemistry_panel)

    def test_a_tie_listed_the_other_way_round(self):
        factories.set_science_fields(
            self.proposal, (self.astro, 50), (self.materials, 50)
        )
        self.submit()
        self.assertEqual(self.proposal.panel, self.physics_panel)

    def test_the_fields_last_saved_in_draft_route(self):
        self.client.force_authenticate(self.fixture.proposal_creator)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="update_project_details"
            ),
            {
                "name": self.proposal.name,
                "science_fields": [
                    {"sub_domain": self.astro.uuid.hex, "share": 40},
                    {"sub_domain": self.materials.uuid.hex, "share": 60},
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.submit()
        self.assertEqual(self.proposal.panel, self.chemistry_panel)

    def test_unmapped_proposal_has_no_panel(self):
        factories.set_science_fields(
            self.proposal, (structure_factories.ScienceSubDomainFactory(), 100)
        )
        self.submit()
        self.assertIsNone(self.proposal.panel)

    def test_the_applicant_never_sees_the_panel(self):
        self.submit()
        self.client.force_authenticate(self.fixture.proposal_creator)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["panel_uuid"])
        self.assertIsNone(response.data["panel_name"])
        # Nor does a filter on the panel tell it.
        response = self.client.get(
            factories.ProposalFactory.get_list_url(),
            {"panel_uuid": self.physics_panel.uuid.hex},
        )
        self.assertEqual(response.data, [])

        self.client.force_authenticate(self.manager)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(response.data["panel_name"], "Physics")
        response = self.client.get(
            factories.ProposalFactory.get_list_url(),
            {"panel_uuid": self.physics_panel.uuid.hex},
        )
        self.assertEqual(len(response.data), 1)


class NoPanelTest(PanelsTestMixin, test.APITestCase):
    """A proposal whose evaluation starts on a call with panels, none of them
    covering it: the call team is told, and its managers choose the panel."""

    def setUp(self):
        super().setUp()
        self.earth = structure_factories.ScienceSubDomainFactory(name="Oceanography")

    def submit_uncovered(self):
        factories.set_science_fields(self.proposal, (self.earth, 100))
        self.submit()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.assertIsNone(self.proposal.panel)

    def events(self):
        return Event.objects.filter(event_type="proposal_panel_changed")

    def panel_tasks(self, user):
        self.client.force_authenticate(user)
        response = self.client.get("/api/proposal-my-tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [row for row in response.data if row["needed"] == "set_panel"]

    def test_the_event_names_the_sub_domain(self):
        self.submit_uncovered()
        message = self.events().get().message
        self.assertIn("was not routed to any panel", message)
        self.assertIn("none covers Oceanography", message)

    def test_the_event_uses_the_calls_label_of_a_panel(self):
        models.CallProposalFieldConfig.objects.update_or_create(
            call=self.call, defaults={"labels": {"panel": "Domain Panel"}}
        )
        self.submit_uncovered()
        self.assertIn("to any Domain Panel:", self.events().get().message)

    def test_the_event_is_for_the_call_team_only(self):
        self.submit_uncovered()
        applicant = self.fixture.proposal_creator
        rows = activity.proposal_event_rows(applicant, self.proposal)
        self.assertFalse(self.events().filter(rows).exists())
        self.assertIsNone(activity.proposal_event_rows(self.manager, self.proposal))

    def test_a_manager_chooses_the_panel(self):
        self.submit_uncovered()
        task = self.panel_tasks(self.manager)[0]
        self.assertEqual(task["proposal_uuid"], self.proposal.uuid.hex)
        self.assertEqual(task["target"], "proposal")
        self.assertEqual(task["target_section"], "step-project")
        self.assertEqual(task["view"], "call_team")

        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.panel_tasks(self.manager), [])

    def test_the_task_is_due_with_the_current_step(self):
        self.submit_uncovered()
        step = self.proposal.current_step
        step.deadline = timezone.now() - datetime.timedelta(days=1)
        step.save(update_fields=["deadline"])
        self.client.force_authenticate(self.manager)
        rows = self.client.get("/api/proposal-my-tasks/").data
        self.assertEqual([row["needed"] for row in rows], ["set_panel", "decide"])
        panel_task, step_task = rows
        self.assertTrue(panel_task["is_overdue"])
        for field in ("due_at", "step_uuid", "step_name"):
            self.assertEqual(panel_task[field], step_task[field])

    def test_the_task_is_due_with_the_first_due_of_parallel_steps(self):
        models.CallWorkflowStep.make_room(self.call.pk, 1)
        self.add_step(
            "side-assessment",
            StepKinds.ASSESSMENT,
            "Side assessment",
            1,
            contributor_source="call_role:panel_member",
        )
        models.CallWorkflowStep.objects.filter(pk=self.chair_step.pk).update(
            parallel_with_previous=True
        )
        self.submit_uncovered()
        self.complete("eligible")
        self.assertEqual(self.proposal.workflow_step, "side-assessment")
        side, chair = self.proposal.workflow_step_instances.filter(
            status="active"
        ).order_by("order", "id")
        self.assertEqual(chair.step, "chair-assignment")
        late = timezone.now() - datetime.timedelta(days=1)
        later = timezone.now() + datetime.timedelta(days=5)
        for side_due, chair_due, first in (
            (None, late, chair),
            (later, late, chair),
            (late, later, side),
            (late, None, side),
            (None, None, side),
        ):
            for step, due in ((side, side_due), (chair, chair_due)):
                step.deadline = due
                step.save(update_fields=["deadline"])
            with self.subTest(side=side_due, chair=chair_due):
                task = self.panel_tasks(self.manager)[0]
                self.assertEqual(task["step_uuid"], first.uuid.hex)
                self.assertEqual(task["is_overdue"], late in (side_due, chair_due))
                self.assertEqual(task["due_at"] is None, first.deadline is None)

    def test_the_task_is_not_late_while_the_workflow_waits_to_be_moved_on(self):
        self.submit_uncovered()
        step = self.proposal.current_step
        models.CallWorkflowStep.objects.filter(pk=step.call_step_id).update(
            transition_mode=TransitionModes.MANUAL
        )
        self.complete("eligible")
        self.assertEqual(self.proposal.current_step, step)
        models.ProposalWorkflowStepInstance.objects.filter(pk=step.pk).update(
            deadline=timezone.now() - datetime.timedelta(days=1)
        )
        self.assertIsNone(self.panel_tasks(self.manager)[0]["due_at"])

    def test_every_manager_of_the_call_has_the_task_and_nobody_else(self):
        second = structure_factories.UserFactory()
        self.call.add_user(second, CallRole.MANAGER)
        self.submit_uncovered()
        for user in (self.manager, second, self.fixture.call_organizer_user):
            self.assertEqual(len(self.panel_tasks(user)), 1)
        for user in (self.p_1, self.p_chair, self.fixture.proposal_creator):
            self.assertEqual(self.panel_tasks(user), [])

    def test_not_for_a_manager_on_the_applicant_team(self):
        self.submit_uncovered()
        self.proposal.add_user(self.manager, ProposalRole.MEMBER)
        self.assertEqual(self.panel_tasks(self.manager), [])

    def test_a_proposal_without_science_fields(self):
        self.proposal.science_fields.all().delete()
        self.submit()
        self.assertIn("it has no science field", self.events().get().message)
        self.assertEqual(len(self.panel_tasks(self.manager)), 1)

    def test_a_call_without_panels(self):
        self.call.panels.all().delete()
        self.submit_uncovered()
        self.assertFalse(self.events().exists())
        self.assertEqual(self.panel_tasks(self.manager), [])

    def test_a_routed_proposal(self):
        self.submit()
        self.assertEqual(self.proposal.panel, self.physics_panel)
        self.assertIn("was routed to", self.events().get().message)
        self.assertEqual(self.panel_tasks(self.manager), [])

    def test_a_proposal_waiting_for_the_cut_off(self):
        """Not routed yet, so nothing says a panel is missing."""
        self.call.evaluation_start = EvaluationStart.AT_CUTOFF
        self.call.save(update_fields=["evaluation_start"])
        factories.set_science_fields(self.proposal, (self.earth, 100))
        self.submit()
        self.assertEqual(self.proposal.state, ProposalStates.SUBMITTED)
        self.assertFalse(self.events().exists())
        self.assertEqual(self.panel_tasks(self.manager), [])

        workflow_service.activate_first_step(self.proposal)
        self.assertEqual(self.events().count(), 1)
        self.assertEqual(len(self.panel_tasks(self.manager)), 1)

    def approve_with_an_award_to_answer(self):
        """Approve the proposal, on a call whose applicants then answer the
        award, without the steps staffed from a panel."""
        models.CallWorkflowStep.objects.filter(
            pk__in=(self.chair_step.pk, self.rapporteur_step.pk)
        ).update(is_enabled=False)
        factories.CallWorkflowStepFactory(
            call=self.call, key="award_response", is_enabled=True
        )
        self.submit_uncovered()
        self.complete("eligible")
        self.assertEqual(self.proposal.workflow_step, "allocation_decision")
        self.assertEqual(len(self.panel_tasks(self.manager)), 1)
        response = self.complete("approved")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def assert_waits_on_the_applicant_without_the_task(self):
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.assertEqual(self.proposal.workflow_step, "award_response")
        self.assertEqual(self.panel_tasks(self.manager), [])

    def test_an_approved_proposal_needs_no_panel(self):
        self.approve_with_an_award_to_answer()
        self.assert_waits_on_the_applicant_without_the_task()

    def test_a_held_decision_needs_no_panel_once_published_either(self):
        self.call.publish_results = ResultsPublication.WITH_ROUND
        self.call.save(update_fields=["publish_results"])
        self.approve_with_an_award_to_answer()
        self.assertTrue(self.proposal.decision_held)
        self.assertEqual(self.panel_tasks(self.manager), [])

        workflow_service.release_held_decision(self.proposal)
        self.proposal.refresh_from_db()
        self.assert_waits_on_the_applicant_without_the_task()

    def test_a_proposal_of_an_archived_call_needs_no_panel(self):
        self.submit_uncovered()
        self.assertEqual(len(self.panel_tasks(self.manager)), 1)
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.ARCHIVED)
        self.assertEqual(self.panel_tasks(self.manager), [])


class ChairAssignmentTest(PanelsTestMixin, test.APITestCase):
    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_the_panel_chair_is_assigned_and_confirms_no_conflict(self):
        Notification.objects.update_or_create(
            key="proposal.proposal_role_assigned", defaults={"enabled": True}
        )
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            self.reach_chair_step()
        assignment = self.chair_assignment()
        self.assertEqual(assignment.user, self.p_chair)
        self.assertTrue(assignment.coi_confirmation_required)
        self.assertIsNone(assignment.coi_confirmed_at)
        # No access until confirmed.
        self.assertFalse(
            proposal_roles.holds_role(self.p_chair, self.proposal, self.chair_role)
        )
        self.assertIn([self.p_chair.email], [m.to for m in mail.outbox])
        # The applicant is not told who chairs the evaluation.
        self.assertNotIn(
            [self.fixture.proposal_creator.email], [m.to for m in mail.outbox]
        )

    def test_a_conflicted_chair_is_not_assigned_and_the_step_says_why(self):
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.p_chair),
            proposal=self.proposal,
            call=self.call,
        )
        self.reach_chair_step()
        self.assertIsNone(self.chair_assignment())
        reason = contributions.why_step_waits(self.proposal.current_step)
        assert reason is not None
        self.assertIn("cannot take this proposal", reason)

    def test_a_chair_on_the_applicant_team_is_not_assigned(self):
        self.proposal.add_user(self.p_chair, ProposalRole.MEMBER)
        self.reach_chair_step()
        self.assertIsNone(self.chair_assignment())

    def test_an_unrouted_proposal_waits_for_its_panel(self):
        factories.set_science_fields(self.proposal)
        self.reach_chair_step()
        self.assertIsNone(self.chair_assignment())
        reason = contributions.why_step_waits(self.proposal.current_step)
        assert reason is not None
        self.assertIn("set its panel", reason)

        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.chair_assignment().user, self.c_chair)


class RapporteurEligibilityTest(PanelsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.reach_chair_step()
        proposal_roles.confirm_no_conflict(self.chair_assignment())
        self.assertEqual(self.complete("done").status_code, status.HTTP_200_OK)
        self.assertEqual(self.proposal.workflow_step, "rapporteur-assignment")

    def test_candidates_are_members_of_the_proposals_panel(self):
        self.client.force_authenticate(self.p_chair)
        response = self.client.get(
            factories.ProposalFactory.get_url(
                self.proposal, action="role_assignment_candidates"
            ),
            {"role_uuid": self.rapporteur.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertCountEqual(
            [c["uuid"] for c in response.data],
            [u.uuid.hex for u in (self.p_chair, self.p_1, self.p_2)],
        )

    def test_a_peer_is_not_told_who_has_a_recorded_conflict(self):
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.p_1),
            proposal=self.proposal,
            call=self.call,
        )
        conflicted = self.assign(self.p_1, self.rapporteur, by=self.p_chair)
        ineligible = self.assign(self.c_1, self.rapporteur, by=self.p_chair)
        self.assertEqual(conflicted.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(conflicted.data, ineligible.data)
        self.assertNotIn("conflict", str(conflicted.data))
        # Those overseeing the call are told why.
        response = self.assign(self.p_1, self.rapporteur)
        self.assertIn("conflict of interest", str(response.data))

    def test_assigning_a_member_of_another_panel_is_refused(self):
        response = self.assign(self.c_1, self.rapporteur, by=self.p_chair)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.assign(self.p_1, self.rapporteur, by=self.p_chair)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class SetPanelTest(PanelsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.reach_chair_step()

    def test_the_chair_is_told_of_the_move_in_the_calls_words(self):
        models.CallProposalFieldConfig.objects.filter(call=self.call).update(
            labels={"panel": "Domain Panel"}
        )
        old = self.chair_assignment()

        response = self.set_panel(self.chemistry_panel)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        old.refresh_from_db()
        self.assertEqual(old.revoked_reason, "Moved to Domain Panel Chemistry.")

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_the_workflows_chair_goes_with_the_move(self):
        for key in (
            "proposal.proposal_role_assigned",
            "proposal.proposal_role_revoked",
        ):
            Notification.objects.update_or_create(key=key, defaults={"enabled": True})
        old = self.chair_assignment()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        old.refresh_from_db()
        self.assertIsNotNone(old.revoked_at)
        self.assertEqual(old.revoked_reason, "Moved to panel Chemistry.")
        new = self.chair_assignment()
        self.assertEqual(new.user, self.c_chair)
        self.assertTrue(new.coi_confirmation_required)
        self.assertIsNone(new.assigned_by)
        recipients = [m.to for m in mail.outbox]
        self.assertIn([self.p_chair.email], recipients)
        self.assertIn([self.c_chair.email], recipients)
        self.assertTrue(
            Event.objects.filter(event_type="proposal_evaluator_revoked").exists()
        )

    def test_a_conflicted_new_chair_is_not_assigned(self):
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.c_chair),
            proposal=self.proposal,
            call=self.call,
        )
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self.chair_assignment())

    def test_refused_once_the_chair_has_worked_on_it(self):
        proposal_roles.confirm_no_conflict(self.chair_assignment())
        self.assertEqual(self.complete("done").status_code, status.HTTP_200_OK)
        response = self.assign(self.p_1, self.rapporteur, by=self.p_chair)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # The rapporteur alone: assigned by hand.
        chair = self.chair_assignment()
        chair.revoked_at = chair.created
        chair.save(update_fields=["revoked_at"])
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("by hand", str(response.data))
        chair.revoked_at = None
        chair.save(update_fields=["revoked_at"])
        # The chair alone: they completed a step and assigned someone.
        proposal_roles.revoke(
            proposal_roles.active_assignments(self.proposal, self.rapporteur).get(),
            self.manager,
        )
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already worked on this proposal", str(response.data))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.panel, self.physics_panel)
        self.assertIsNone(self.chair_assignment().revoked_at)

    def test_refused_while_a_chair_assigned_by_hand_holds_it(self):
        proposal_roles.revoke(self.chair_assignment(), self.manager)
        response = self.assign(self.p_chair, self.chair_role)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("by hand", str(response.data))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.panel, self.physics_panel)

    def test_moved_once_the_holders_are_revoked(self):
        proposal_roles.revoke(self.chair_assignment(), self.manager)
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["panel_name"], "Chemistry")
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.panel, self.chemistry_panel)
        # The running assignment step takes the new panel's chair.
        self.assertEqual(self.chair_assignment().user, self.c_chair)
        self.assertTrue(
            Event.objects.filter(
                event_type="proposal_panel_changed",
                message__contains="from Physics to Chemistry",
            ).exists()
        )

    def test_the_steps_completer_moves_it(self):
        self.chair_step.completer = ResponsibleRoles.PANEL_CHAIR
        self.chair_step.save(update_fields=["completer"])
        arc_chair = self.panel_member()
        self.call.panel_chair = arc_chair
        self.call.save(update_fields=["panel_chair"])
        proposal_roles.revoke(self.chair_assignment(), self.manager)
        response = self.set_panel(self.chemistry_panel, user=arc_chair)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_others_cannot_move_it(self):
        proposal_roles.revoke(self.chair_assignment(), self.manager)
        for user in (self.p_1, self.fixture.proposal_creator):
            response = self.set_panel(self.chemistry_panel, user=user)
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )

    def test_a_panel_of_another_call_is_refused(self):
        proposal_roles.revoke(self.chair_assignment(), self.manager)
        other = models.CallPanel.objects.create(
            call=factories.CallFactory(manager=self.call.manager), name="Other"
        )
        response = self.set_panel(other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("panel", response.data)

    def test_not_moved_once_decided(self):
        self.proposal.state = ProposalStates.ACCEPTED
        self.proposal.save()
        response = self.set_panel(self.chemistry_panel)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class PanelTransferTest(PanelsTestMixin, test.APITestCase):
    def test_panels_travel_by_domain_codes_without_people(self):
        data, warnings = call_transfer.export_call(self.call)
        self.assertEqual(warnings, [])
        exported = {p["key"]: p for p in data["panels"]}
        self.assertEqual(
            exported["chemistry"]["science_domains"],
            [{"code": self.chemistry.code, "name": self.chemistry.name}],
        )
        self.assertEqual(
            exported["chemistry"]["science_sub_domains"],
            [{"code": self.plasma.code, "name": self.plasma.name}],
        )
        self.assertNotIn("chair", exported["physics"])
        self.assertNotIn("members", exported["physics"])

        data["panels"].append(
            {"key": "unknown", "name": "Unknown", "science_domains": ["no-such"]}
        )
        call, _, warnings = call_transfer.import_call(
            data, self.call.manager, self.fixture.staff
        )
        self.assertEqual(
            sorted(call.panels.values_list("key", flat=True)),
            ["chemistry", "physics", "unknown"],
        )
        imported = call.panels.get(key="chemistry")
        self.assertEqual(list(imported.science_sub_domains.all()), [self.plasma])
        self.assertIsNone(imported.chair)
        self.assertFalse(imported.members.exists())
        self.assertTrue(any("no-such" in w for w in warnings))

    def import_physics_panel(self, entry):
        data, _ = call_transfer.export_call(self.call)
        data["panels"] = [
            {"key": "physics", "name": "Physics", "science_domains": [entry]}
        ]
        call, _, warnings = call_transfer.import_call(
            data, self.call.manager, self.fixture.staff
        )
        return call.panels.get(key="physics"), warnings

    def test_a_domain_is_matched_by_code_and_name(self):
        panel, warnings = self.import_physics_panel(
            {"code": self.physics.code, "name": self.physics.name}
        )
        self.assertEqual(list(panel.science_domains.all()), [self.physics])
        self.assertEqual(warnings, [])

    def test_a_code_this_portal_gives_another_name_is_not_mapped(self):
        panel, warnings = self.import_physics_panel(
            {"code": self.physics.code, "name": "Mathematics, computer science"}
        )
        self.assertFalse(panel.science_domains.exists())
        self.assertEqual(
            warnings,
            [
                f"Science domain '{self.physics.code}' is '{self.physics.name}' "
                "here, the imported call expects 'Mathematics, computer "
                "science', skipped."
            ],
        )

    def test_a_bare_code_of_an_older_document_is_matched_by_code(self):
        panel, warnings = self.import_physics_panel(self.physics.code)
        self.assertEqual(list(panel.science_domains.all()), [self.physics])
        self.assertEqual(len(warnings), 1)
        self.assertIn("by code only", warnings[0])

    def test_duplicated_call_keeps_its_panels_without_people(self):
        new_call = utils.duplicate_call(self.call, "Copy", self.fixture.staff)
        panel = new_call.panels.get(key="physics")
        self.assertEqual(list(panel.science_domains.all()), [self.physics])
        self.assertFalse(panel.members.exists())
