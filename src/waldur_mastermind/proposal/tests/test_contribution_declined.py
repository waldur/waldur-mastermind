"""The ``contribution_declined`` notification rule: one mail per contribution
its contributor declines, never naming who; a withdrawal by the call's
managers, or a slot its delegate hands back, is not announced."""

from django.core import mail
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_templates,
    contributions,
    notification_rules,
    workflow_description,
)
from waldur_mastermind.proposal.enums import (
    ContributorSources,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.models import CallWorkflowStep
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_notification_rules import (
    NotificationRuleDeliveryTestBase,
)

DECLINED = NotificationRuleTriggers.CONTRIBUTION_DECLINED


class ContributionDeclinedDeliveryTest(NotificationRuleDeliveryTestBase):
    def setUp(self):
        super().setUp()
        self.review_step = self.call.workflow_steps.get(key="expert_review")
        self.instance.status = WorkflowStepInstanceStatuses.COMPLETED
        self.instance.save()
        self.review_instance = self.proposal.workflow_step_instances.get(
            step="expert_review"
        )
        self.review_instance.status = WorkflowStepInstanceStatuses.ACTIVE
        self.review_instance.save()
        self._rule(
            DECLINED, NotificationRuleRecipients.CALL_MANAGERS, step=self.review_step
        )
        self.contributor = structure_factories.UserFactory()

    def _slot(self, contributor=None, **kwargs):
        return factories.StepContributionFactory(
            proposal_step=self.review_instance,
            contributor=contributor or self.contributor,
            status=StepContributionStatuses.PENDING,
            **kwargs,
        )

    def _decline(self, contribution, user):
        with self.captureOnCommitCallbacks(execute=True):
            contributions.decline(contribution, user, "No time")

    def test_the_contributor_declining_is_announced_without_their_name(self):
        slot = self._slot()
        self._decline(slot, self.contributor)
        self.assertEqual(slot.status, StepContributionStatuses.DECLINED)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.manager.email])
        self.assertIn("was declined", message.subject)
        self.assertIn("has been declined by its contributor", message.body)
        for name in (
            self.contributor.full_name,
            self.contributor.email,
            "No time",
        ):
            self.assertNotIn(name, message.body)

    def test_each_decline_is_announced_once(self):
        self._decline(self._slot(), self.contributor)
        other = structure_factories.UserFactory()
        self._decline(self._slot(other), other)
        self.assertEqual(len(mail.outbox), 2)
        # The same decline dispatched again sends nothing more.
        slot = self.review_instance.contributions.get(contributor=other)
        with self.captureOnCommitCallbacks(execute=True):
            notification_rules.dispatch_contribution_declined(slot)
        self.assertEqual(len(mail.outbox), 2)

    def test_a_withdrawal_by_the_call_managers_is_not_announced(self):
        slot = self._slot()
        self._decline(slot, self.manager)
        self.assertEqual(slot.status, StepContributionStatuses.WITHDRAWN)
        self.assertEqual(mail.outbox, [])

    def test_a_delegate_handing_the_slot_back_is_not_announced(self):
        delegate = structure_factories.UserFactory()
        slot = self._slot(delegate=delegate, delegated_by=self.contributor)
        self._decline(slot, delegate)
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)
        self.assertEqual(mail.outbox, [])

    def test_without_a_rule_nothing_is_sent(self):
        self.review_step.notification_rules.filter(trigger=DECLINED).delete()
        self._decline(self._slot(), self.contributor)
        self.assertEqual(mail.outbox, [])

    def test_the_applicant_hears_nothing_of_a_decline(self):
        # The step is internal: a rule addressing the applicant reaches nobody.
        self.review_step.notification_rules.create(
            trigger=DECLINED, recipient=NotificationRuleRecipients.APPLICANT
        )
        self._decline(self._slot(), self.contributor)
        applicant = self.proposal.created_by.email
        self.assertFalse(
            [m for m in mail.outbox if applicant in m.to or applicant in m.cc]
        )


class ContributionDeclinedDefaultRuleTest(test.APITestCase):
    def setUp(self):
        self.call = fixtures.ProposalFixture().call

    def _declined_recipients(self, step):
        return {
            recipient
            for trigger, recipient, _ in notification_rules.default_rules(step)
            if trigger == DECLINED
        }

    def test_a_step_of_named_contributors_tells_the_call_managers(self):
        steps = self.call.workflow_steps.filter(
            notification_rules__trigger=DECLINED
        ).values_list("key", "notification_rules__recipient")
        self.assertEqual(
            set(steps),
            {("technical_assessment", NotificationRuleRecipients.CALL_MANAGERS)},
        )

    def test_a_step_of_assigned_reviewers_gets_no_rule(self):
        # A reviewer sends back the review, which review_rejected announces.
        expert_review = self.call.workflow_steps.get(key="expert_review")
        self.assertEqual(
            expert_review.contributor_source, ContributorSources.ASSIGNED_REVIEWERS
        )
        self.assertEqual(self._declined_recipients(expert_review), set())

    def test_per_offering_slots_cannot_be_declined(self):
        step = CallWorkflowStep(
            call=self.call,
            key="offering_assessment",
            kind=StepKinds.ASSESSMENT,
            completer=ResponsibleRoles.OFFERING_MANAGER,
            contributor_source=ContributorSources.REQUESTED_OFFERING_TEAM,
            per_requested_offering=True,
        )
        self.assertEqual(self._declined_recipients(step), set())

    def test_a_panel_step_also_tells_the_panel_chair(self):
        step = CallWorkflowStep(
            call=self.call,
            key="rapporteur_reports",
            kind=StepKinds.ASSESSMENT,
            completer=ResponsibleRoles.PANEL_MEMBER,
            contributor_source=f"{ContributorSources.CALL_ROLE}:panel_member",
        )
        self.assertEqual(
            self._declined_recipients(step),
            {
                NotificationRuleRecipients.CALL_MANAGERS,
                NotificationRuleRecipients.PANEL_CHAIR,
            },
        )
        # A panel decision step has no contributions to decline.
        panel_review = self.call.workflow_steps.get(key="panel_review")
        self.assertEqual(self._declined_recipients(panel_review), set())

    def test_a_rule_on_a_step_without_contributors_is_flagged(self):
        decision = self.call.workflow_steps.get(key="allocation_decision")
        decision.notification_rules.create(
            trigger=DECLINED, recipient=NotificationRuleRecipients.CALL_MANAGERS
        )
        description = workflow_description.describe_call(self.call)
        flags = [(f["code"], f["step"]) for f in description["notifications"]["flags"]]
        self.assertIn(
            ("contribution_rule_without_contributions", "allocation_decision"), flags
        )


class ContributionDeclinedTemplateTest(test.APITestCase):
    def _steps(self, name):
        return {
            step["key"]: step for step in call_templates.load(name)["workflow_steps"]
        }

    @staticmethod
    def _declined(step):
        return {
            (rule["recipient"], rule["proposal_role"])
            for rule in step["notification_rules"]
            if rule["trigger"] == DECLINED
        }

    def test_every_step_of_named_contributors_tells_the_call_managers(self):
        for name in call_templates.names():
            for key, step in self._steps(name).items():
                source = (step.get("contributor_source") or "none").split(":")[0]
                declinable = source not in (
                    ContributorSources.NONE,
                    ContributorSources.ASSIGNED_REVIEWERS,
                ) and not step.get("per_requested_offering")
                with self.subTest(template=name, step=key):
                    if declinable:
                        self.assertIn(
                            (NotificationRuleRecipients.CALL_MANAGERS, None),
                            self._declined(step),
                        )
                    else:
                        self.assertEqual(self._declined(step), set())

    def test_eurohpc_templates_tell_whoever_assigns_the_contributor(self):
        regular = self._steps("regular_access")
        # The Domain Panel Chair assigns the rapporteurs, the lead of whom
        # writes the consolidated report.
        for key in ("individual_reports", "consolidated_report"):
            self.assertIn(
                (NotificationRuleRecipients.PROPOSAL_ROLE, "domain_panel_chair"),
                self._declined(regular[key]),
                key,
            )
        extreme = self._steps("extreme_scale")
        for key in ("rapporteur_questions", "individual_reports", "final_feedback"):
            self.assertIn(
                (NotificationRuleRecipients.PANEL_CHAIR, None),
                self._declined(extreme[key]),
                key,
            )
