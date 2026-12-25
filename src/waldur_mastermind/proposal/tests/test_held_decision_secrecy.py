"""A decision held for the round's publication shows neither in My tasks, nor
in its step's discussion, nor in the round's counts to those who may not
learn that it is made."""

from unittest import mock

from rest_framework import status

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, step_discussions, workflow_service
from waldur_mastermind.proposal.enums import (
    ProposalStates,
    ResponsibleRoles,
    ResultsPublication,
    StepContributionStatuses,
    TransitionModes,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_my_tasks import URL as TASKS_URL
from waldur_mastermind.proposal.tests.test_round_lifecycle import (
    DECISION_EMAIL,
    STEP_EVENT,
    LifecycleTestBase,
)
from waldur_mastermind.proposal.tests.test_step_discussions import (
    CREATE_ROOM,
    LIST_URL,
    MATRIX,
    OPEN_URL,
    SYNC_ROOM,
    startable,
)


class HeldDecisionBase(LifecycleTestBase):
    """The panel's chair and vice-chair complete the decision; the call
    manager may make it in their place."""

    def setUp(self):
        super().setUp()
        for name in (DECISION_EMAIL, STEP_EVENT, CREATE_ROOM, SYNC_ROOM):
            patcher = mock.patch(name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.chair = self.panel_member()
        self.vice_chair = self.panel_member()
        self.member = self.panel_member()
        self.call.panel_chair = self.chair
        self.call.panel_vice_chair = self.vice_chair
        self.call.save(update_fields=["panel_chair", "panel_vice_chair"])
        self.proposal = self.make_decidable()
        self.decision_step = models.CallWorkflowStep.objects.get(
            call=self.call, is_allocation_decision=True
        )
        self.set_step(completer=ResponsibleRoles.PANEL_CHAIR)
        self.instance = self.allocation_instance(self.proposal)

    def panel_member(self):
        user = structure_factories.UserFactory()
        self.call.add_user(user, CallRole.PANEL_MEMBER)
        return user

    def set_step(self, **values):
        models.CallWorkflowStep.objects.filter(pk=self.decision_step.pk).update(
            **values
        )


class MyTasksTestBase(HeldDecisionBase):
    def tasks(self, user):
        """The list and the summary, as ``user`` reads them."""
        self.client.force_authenticate(user)
        listed = self.client.get(TASKS_URL)
        summary = self.client.get(TASKS_URL + "summary/")
        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.data)
        self.assertEqual(summary.status_code, status.HTTP_200_OK, summary.data)
        return [dict(row) for row in listed.data], dict(summary.data)

    def assert_no_task(self, user):
        listed, summary = self.tasks(user)
        self.assertEqual(listed, [])
        self.assertEqual(summary["total"], 0)


class HeldDecisionTaskTest(MyTasksTestBase):
    def test_the_task_stays_until_the_results_are_published(self):
        before = {user: self.tasks(user) for user in (self.chair, self.vice_chair)}
        for listed, summary in before.values():
            self.assertEqual([row["needed"] for row in listed], ["decide"])
            self.assertEqual(summary["total"], 1)

        self.decide(self.proposal)
        self.assertTrue(self.proposal.decision_held)
        for user, tasks in before.items():
            self.assertEqual(self.tasks(user), tasks)

        self.assertEqual(self.publish().status_code, status.HTTP_200_OK)
        for user in before:
            self.assert_no_task(user)

    def test_a_lapsed_decision_leaves_the_task_as_well(self):
        before = self.tasks(self.chair)
        workflow_service.expire_step(self.instance)
        self.proposal.refresh_from_db()
        self.assertTrue(self.proposal.decision_held)
        self.assertEqual(self.tasks(self.chair), before)

    def test_a_form_the_chair_began_stays_theirs(self):
        factories.StepContributionFactory(
            proposal_step=self.instance,
            contributor=self.chair,
            status=StepContributionStatuses.ACCEPTED,
        )
        before = self.tasks(self.chair)
        self.assertEqual([row["needed"] for row in before[0]], ["contribute"])
        self.decide(self.proposal)
        self.assertEqual(self.tasks(self.chair), before)

    def test_whoever_decided_is_done_with_it(self):
        self.decide(self.proposal, user=self.chair)
        self.assertTrue(self.proposal.decision_held)
        self.assert_no_task(self.chair)
        self.assertEqual(len(self.tasks(self.vice_chair)[0]), 1)

    def test_who_may_see_held_decisions_gets_no_task(self):
        """Even as the step's completer."""
        manager = self.panel_member()
        self.call.add_user(manager, CallRole.MANAGER)
        support = structure_factories.UserFactory(is_support=True)
        self.call.add_user(support, CallRole.PANEL_MEMBER)
        for user in (manager, support, self.staff):
            if user is self.staff:
                self.call.add_user(user, CallRole.PANEL_MEMBER)
            models.Call.objects.filter(pk=self.call.pk).update(panel_chair=user)
            with self.subTest(user=user):
                self.assertEqual(len(self.tasks(user)[0]), 1)
                self.decide(self.proposal)
                self.assert_no_task(user)
                self.reopen(self.proposal)

    def test_nobody_is_given_a_task_by_it(self):
        for user in (self.member, self.proposal.created_by):
            self.assert_no_task(user)
            self.decide(self.proposal)
            self.assert_no_task(user)
            self.reopen(self.proposal)


class HeldDecisionRoundCountsTest(HeldDecisionBase):
    """How many proposals of the round stand at and before each step."""

    def counts(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action="rounds")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [row] = response.data
        return {
            step["step_key"]: (
                step["proposals_before_step"],
                step["proposals_at_step"],
                step["proposals_awaiting_advance"],
            )
            for step in row["round_steps"]
        }

    def check(self):
        key = self.decision_step.key
        for user in (self.chair, self.member):
            self.assertEqual(self.counts(user)[key], (0, 1, 0))
        before = {user: self.counts(user) for user in (self.chair, self.member)}
        self.decide(self.proposal)
        self.assertTrue(self.proposal.decision_held)
        for user, counts in before.items():
            self.assertEqual(self.counts(user), counts)
        for user in (self.call_manager, self.staff):
            self.assertEqual(self.counts(user)[key], (0, 0, 0))
        self.publish()
        self.assertEqual(self.counts(self.member)[key], (0, 0, 0))

    def test_the_counts_stay_until_the_results_are_published(self):
        self.check()

    def test_on_a_step_moved_on_by_hand_as_well(self):
        self.set_step(transition_mode=TransitionModes.MANUAL)
        self.check()

    def test_the_proposals_still_to_reach_a_later_step_are_counted_alike(self):
        self.proposal.workflow_step_instances.filter(step="award_response").update(
            status=WorkflowStepInstanceStatuses.PENDING
        )
        models.CallWorkflowStep.objects.filter(
            call=self.call, key="award_response"
        ).update(is_enabled=True)
        before = self.counts(self.member)
        self.assertEqual(before["award_response"], (1, 0, 0))
        self.decide(self.proposal)
        self.assertEqual(self.counts(self.member), before)


class DecisionAnnouncedAtOnceTaskTest(MyTasksTestBase):
    publish_results = ResultsPublication.IMMEDIATELY

    def test_the_task_goes_with_the_decision(self):
        self.assertEqual(len(self.tasks(self.chair)[0]), 1)
        self.decide(self.proposal)
        self.assert_no_task(self.chair)


class DiscussionTestBase(HeldDecisionBase):
    def setUp(self):
        super().setUp()
        self.set_step(has_discussion=True)

    def open(self, user):
        self.client.force_authenticate(user)
        return self.client.post(
            OPEN_URL, {"proposal_step_uuid": self.instance.uuid.hex}, format="json"
        )

    def read(self, user):
        """All that tells ``user`` of the step's discussion."""
        self.client.force_authenticate(user)
        states = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        )
        self.assertEqual(states.status_code, status.HTTP_200_OK, states.data)
        [row] = [row for row in states.data if row["is_allocation_decision"]]
        listed = self.client.get(LIST_URL)
        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.data)
        return (
            row["discussion"],
            [(item["uuid"], item["closed_at"]) for item in listed.data],
            [item["proposal_step_uuid"] for item in startable(self.client, user)],
        )


@override_config(**MATRIX)
class HeldDecisionDiscussionTest(DiscussionTestBase):
    def test_it_stays_open_until_the_results_are_published(self):
        self.assertEqual(self.open(self.chair).status_code, status.HTTP_201_CREATED)
        discussion = models.StepDiscussion.objects.get()
        before = {user: self.read(user) for user in (self.chair, self.vice_chair)}
        self.assertEqual(before[self.chair][0]["state"], "open")

        self.decide(self.proposal)
        self.assertTrue(self.proposal.decision_held)
        for user, seen in before.items():
            self.assertEqual(self.read(user), seen)
        # Nor does the nightly sweep close it.
        self.assertEqual(step_discussions.close_stale(), 0)
        self.assertEqual(self.open(self.vice_chair).status_code, status.HTTP_200_OK)

        self.assertEqual(self.publish().status_code, status.HTTP_200_OK)
        discussion.refresh_from_db()
        self.assertIsNotNone(discussion.closed_at)
        state, _, startables = self.read(self.chair)
        self.assertEqual(state["state"], "closed")
        self.assertFalse(state["can_open"])
        self.assertEqual(startables, [])

    def test_a_negative_decision_closes_it_at_publication_too(self):
        self.open(self.chair)
        self.decide(self.proposal, outcome="declined")
        discussion = models.StepDiscussion.objects.get()
        self.assertIsNone(discussion.closed_at)
        self.publish()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.REJECTED)
        discussion.refresh_from_db()
        self.assertIsNotNone(discussion.closed_at)

    def test_one_not_started_can_still_be(self):
        before = self.read(self.chair)
        self.assertEqual(before[0]["state"], "not_opened")
        self.assertEqual(before[2], [self.instance.uuid.hex])
        self.decide(self.proposal)
        self.assertEqual(self.read(self.chair), before)
        self.assertEqual(self.open(self.chair).status_code, status.HTTP_201_CREATED)

    def test_a_decision_taken_back_keeps_it(self):
        self.open(self.chair)
        before = self.read(self.chair)
        self.decide(self.proposal)
        self.reopen(self.proposal)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.status, WorkflowStepInstanceStatuses.ACTIVE)
        self.assertEqual(self.read(self.chair), before)

    def test_a_proposal_withdrawn_closes_it(self):
        self.open(self.chair)
        self.decide(self.proposal)
        self.proposal.state = ProposalStates.CANCELED
        self.proposal.save(update_fields=["state"])
        self.assertIsNotNone(models.StepDiscussion.objects.get().closed_at)


@override_config(**MATRIX)
class DecisionAnnouncedAtOnceDiscussionTest(DiscussionTestBase):
    publish_results = ResultsPublication.IMMEDIATELY

    def test_it_closes_with_the_decision(self):
        self.open(self.chair)
        self.decide(self.proposal)
        self.assertIsNotNone(models.StepDiscussion.objects.get().closed_at)
