"""Call-level workflow notification rules: config API, seeding, and delivery."""

from datetime import UTC, datetime, timedelta
from unittest import mock

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.permissions.fixtures import CallRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.proposal import (
    handlers,
    notification_rules,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ProposalStates,
    RequestedOfferingStates,
    ResponsibleRoles,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.models import (
    CallWorkflowStep,
    CallWorkflowStepNotificationRule,
    ProposalWorkflowStepInstance,
    StepContribution,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_step_contributions import (
    ExtendedContributionMixin,
)

LIST_URL = "/api/call-workflow-step-notification-rules/"


def rule_url(rule):
    return f"{LIST_URL}{rule.uuid.hex}/"


class NotificationRuleSeedTest(test.APITestCase):
    def test_new_call_gets_wal_9502_defaults(self):
        call = fixtures.ProposalFixture().call
        admin_step = call.workflow_steps.get(key="administrative_check")
        rules = {
            (r.trigger, r.recipient, r.days_before)
            for r in admin_step.notification_rules.all()
        }
        self.assertEqual(
            rules,
            {
                ("deadline_approaching", "responsible_role", 1),
                ("deadline_approaching", "call_managers", 1),
                ("step_expired", "responsible_role", None),
                ("step_expired", "call_managers", None),
            },
        )
        # Applicants are not told that evaluation is progressing unless a
        # manager opts in; the seed never addresses them on the decision step.
        decision_step = call.workflow_steps.get(key="allocation_decision")
        self.assertFalse(
            decision_step.notification_rules.filter(recipient="applicant").exists()
        )
        panel_step = call.workflow_steps.get(key="panel_review")
        self.assertEqual(
            set(
                panel_step.notification_rules.filter(
                    recipient="panel_chair"
                ).values_list("trigger", flat=True)
            ),
            {"deadline_approaching", "step_expired"},
        )
        # Internal steps never address the applicant.
        self.assertFalse(
            CallWorkflowStepNotificationRule.objects.filter(
                workflow_step__call=call,
                workflow_step__key__in=["administrative_check", "expert_review"],
                recipient="applicant",
            ).exists()
        )

    def test_seed_is_idempotent(self):
        call = fixtures.ProposalFixture().call
        step = call.workflow_steps.get(key="administrative_check")
        before = step.notification_rules.count()
        handlers.seed_notification_rules(step)
        self.assertEqual(step.notification_rules.count(), before)


class NotificationRuleApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.manager = self.fixture.call_manager
        self.step = self.call.workflow_steps.get(key="allocation_decision")
        self.internal_step = self.call.workflow_steps.get(key="expert_review")

    def _create(self, user, **overrides):
        self.client.force_authenticate(user)
        payload = {
            "workflow_step": self.step.uuid.hex,
            "trigger": NotificationRuleTriggers.STEP_COMPLETED,
            "recipient": NotificationRuleRecipients.CALL_MANAGERS,
        }
        payload.update(overrides)
        return self.client.post(LIST_URL, payload)

    def test_call_manager_can_create_rule(self):
        response = self._create(self.manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["step"], "allocation_decision")
        self.assertEqual(response.data["call_uuid"], self.call.uuid.hex)

    def test_call_organizer_can_create_rule(self):
        # The serializer gate resolves UPDATE_CALL against the call; the
        # organizer holds it on the managing organisation.
        response = self._create(self.fixture.call_organizer_user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_reviewer_cannot_create_rule(self):
        response = self._create(self.fixture.reviewer_1)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unrelated_user_cannot_list_rules(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(LIST_URL, {"call_uuid": self.call.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_reviewer_can_list_rules(self):
        self.client.force_authenticate(self.fixture.reviewer_1)
        response = self.client.get(LIST_URL, {"call_uuid": self.call.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data), 0)

    def test_deadline_approaching_requires_days_before(self):
        # assigned_reviewers is not among the seeded defaults, so the only
        # objection can be the missing lead time.
        response = self._create(
            self.manager,
            trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
            recipient=NotificationRuleRecipients.ASSIGNED_REVIEWERS,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("days_before", response.data)

    def test_days_before_rejected_on_other_triggers(self):
        response = self._create(self.manager, days_before=3)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("days_before", response.data)

    def test_applicant_rule_rejected_on_internal_step(self):
        response = self._create(
            self.manager,
            workflow_step=self.internal_step.uuid.hex,
            recipient=NotificationRuleRecipients.APPLICANT,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("recipient", response.data)

    def test_duplicate_rule_rejected(self):
        self.assertEqual(self._create(self.manager).status_code, 201)
        response = self._create(self.manager)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_manager_can_toggle_and_delete(self):
        rule = self.step.notification_rules.first()
        self.client.force_authenticate(self.manager)
        response = self.client.patch(rule_url(rule), {"is_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rule.refresh_from_db()
        self.assertFalse(rule.is_enabled)
        response = self.client.delete(rule_url(rule))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_archived_call_is_read_only(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save()
        rule = self.step.notification_rules.first()
        self.client.force_authenticate(self.manager)
        self.assertEqual(
            self.client.patch(rule_url(rule), {"is_enabled": False}).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(self._create(self.manager).status_code, 400)

    def test_rules_embedded_in_workflow_step(self):
        self.client.force_authenticate(self.manager)
        url = f"/api/proposal-protected-calls/{self.call.uuid.hex}/workflow_steps/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        decision = next(s for s in response.data if s["step"] == "allocation_decision")
        self.assertTrue(
            any(r["trigger"] == "step_expired" for r in decision["notification_rules"])
        )


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class NotificationRuleDeliveryTestBase(test.APITestCase):
    """Rules fire from the workflow engine. Dispatch is deferred to
    ``transaction.on_commit``, so every trigger runs under
    ``captureOnCommitCallbacks(execute=True)``."""

    def setUp(self):
        Notification.objects.update_or_create(
            key="proposal.workflow_step_event", defaults={"enabled": True}
        )
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.manager = self.fixture.call_manager
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.IN_REVIEW
        factories.point_at_step(self.proposal, "administrative_check")
        self.proposal.save()
        CallWorkflowStep.objects.filter(call=self.call).update(is_enabled=True)
        self.admin_step = self.call.workflow_steps.get(key="administrative_check")
        self.admin_step.duration_in_days = 5
        self.admin_step.save()
        # Only the rules under test should be live.
        CallWorkflowStepNotificationRule.objects.filter(
            workflow_step__call=self.call
        ).delete()
        self.instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step="administrative_check",
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
            deadline=timezone.now() + timedelta(days=5),
        )
        for step in (
            "technical_assessment",
            "expert_review",
            "panel_review",
            "allocation_decision",
        ):
            factories.ProposalWorkflowStepInstanceFactory(
                proposal=self.proposal,
                step=step,
                status=WorkflowStepInstanceStatuses.PENDING,
            )
        mail.outbox = []

    def _rule(self, trigger, recipient, step=None, **kwargs):
        return CallWorkflowStepNotificationRule.objects.create(
            workflow_step=step or self.admin_step,
            trigger=trigger,
            recipient=recipient,
            **kwargs,
        )

    def _complete(self):
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.complete_step(
                self.proposal,
                self.instance,
                WorkflowStepOutcomes.ELIGIBLE,
                "",
                self.manager,
            )


class NotificationRuleDeliveryTest(NotificationRuleDeliveryTestBase):
    def test_no_rule_no_mail(self):
        self._complete()
        self.assertEqual(len(mail.outbox), 0)

    def test_disabled_rule_no_mail(self):
        self._rule("step_completed", "call_managers", is_enabled=False)
        self._complete()
        self.assertEqual(len(mail.outbox), 0)

    def test_step_completed_mails_call_managers(self):
        self._rule("step_completed", "call_managers")
        self._complete()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.manager.email])
        self.assertIn("Administrative check", mail.outbox[0].subject)
        self.assertIn("eligible", mail.outbox[0].body)

    def test_step_started_fires_for_next_step(self):
        tech = self.call.workflow_steps.get(key="technical_assessment")
        self._rule("step_started", "call_managers", step=tech)
        self._complete()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Technical assessment", mail.outbox[0].subject)
        self.assertIn("has started", mail.outbox[0].subject)

    def test_applicant_mail_is_status_only(self):
        fixtures.author_as_manager(self.proposal)
        decision = self.call.workflow_steps.get(key="allocation_decision")
        self._rule("step_rejected", "applicant", step=decision)
        # Move the workflow to the decision step.
        self.instance.status = WorkflowStepInstanceStatuses.COMPLETED
        self.instance.save()
        decision_instance = self.proposal.workflow_step_instances.get(
            step="allocation_decision"
        )
        decision_instance.status = WorkflowStepInstanceStatuses.ACTIVE
        decision_instance.save()
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.reject_at_step(
                self.proposal,
                decision_instance,
                "Budget exhausted",
                self.manager,
                internal_notes="do not fund",
            )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.proposal.created_by.email])
        self.assertIn("Dear applicant", mail.outbox[0].body)
        self.assertNotIn("Budget exhausted", mail.outbox[0].body)
        self.assertNotIn("do not fund", mail.outbox[0].body)
        self.assertIn("/proposals/", mail.outbox[0].body)
        self.assertNotIn("call-management", mail.outbox[0].body)

    def test_manager_and_responsible_role_get_one_copy_each(self):
        self._rule("step_expired", "call_managers")
        self._rule("step_expired", "responsible_role")  # admin check → call manager
        self.instance.deadline = timezone.now() - timedelta(hours=1)
        self.instance.save()
        with self.captureOnCommitCallbacks(execute=True):
            tasks.mark_expired_workflow_steps()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("has expired", mail.outbox[0].subject)

    def test_unsubscribed_user_not_mailed(self):
        self._rule("step_completed", "call_managers")
        self.manager.notifications_enabled = False
        self.manager.save()
        self._complete()
        self.assertEqual(len(mail.outbox), 0)

    def test_deadline_reminder_fires_once_on_lead_day(self):
        self._rule("deadline_approaching", "call_managers", days_before=2)
        # Whole days: the task counts calendar days, so an extra hour lands on
        # the third day whenever the test runs in the last hour of a UTC day.
        self.instance.deadline = timezone.now() + timedelta(days=2)
        self.instance.save()
        tasks.send_workflow_step_deadline_reminders()
        tasks.send_workflow_step_deadline_reminders()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("due in 2 days", mail.outbox[0].subject)
        self.instance.refresh_from_db()
        self.assertIn("deadline_approaching:2", self.instance.sent_notifications)

    def test_deadline_reminder_skips_an_archived_call(self):
        self._rule("deadline_approaching", "call_managers", days_before=2)
        self.instance.deadline = timezone.now() + timedelta(days=2)
        self.instance.save()
        self.call.state = CallStates.ARCHIVED
        self.call.save(update_fields=["state"])
        self.assertEqual(tasks.send_workflow_step_deadline_reminders(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.sent_notifications, [])

    def test_deadline_reminder_counts_days_in_the_organisations_zone(self):
        # Due at the end of Tuesday in New York, which is 04:59:59 on
        # Wednesday in UTC: on Monday it is one day away there, not two.
        self.call.manager.calendar_timezone = "America/New_York"
        self.call.manager.save(update_fields=["calendar_timezone"])
        self._rule("deadline_approaching", "call_managers", days_before=1)
        self.instance.deadline = datetime(2027, 1, 13, 4, 59, 59, tzinfo=UTC)
        self.instance.save()
        with freeze_time("2027-01-11 15:00:00"):
            tasks.send_workflow_step_deadline_reminders()
        self.assertEqual(len(mail.outbox), 1)
        self.instance.refresh_from_db()
        self.assertIn("deadline_approaching:1", self.instance.sent_notifications)

    def test_deadline_reminder_skips_other_days(self):
        self._rule("deadline_approaching", "call_managers", days_before=1)
        self.instance.deadline = timezone.now() + timedelta(days=4)
        self.instance.save()
        tasks.send_workflow_step_deadline_reminders()
        self.assertEqual(len(mail.outbox), 0)

    def test_assigned_reviewers_recipient(self):
        expert = self.call.workflow_steps.get(key="expert_review")
        self._rule("step_started", "assigned_reviewers", step=expert)
        from waldur_mastermind.proposal.tests import factories

        factories.ReviewFactory(
            proposal=self.proposal, reviewer=self.fixture.reviewer_1
        )
        # Skip straight to expert review.
        self.proposal.workflow_step_instances.filter(
            step="technical_assessment"
        ).update(status=WorkflowStepInstanceStatuses.SKIPPED)
        self._complete()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.fixture.reviewer_1.email])

    @mock.patch("waldur_mastermind.proposal.tasks.notify_workflow_step_event.delay")
    def test_dispatch_is_deferred_to_commit(self, delay):
        self._rule("step_completed", "call_managers")
        self._complete()
        delay.assert_called_once_with(self.instance.uuid.hex, "step_completed")

    def test_panel_chair_recipient(self):
        panel = self.call.workflow_steps.get(key="panel_review")
        self._rule("step_started", "panel_chair", step=panel)
        chair = self.fixture.panel_member
        self.call.panel_chair = chair
        self.call.save()
        self.proposal.workflow_step_instances.filter(
            step__in=["technical_assessment", "expert_review"]
        ).update(status=WorkflowStepInstanceStatuses.SKIPPED)
        self._complete()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [chair.email])

    def test_panel_chair_unset_is_inert(self):
        panel = self.call.workflow_steps.get(key="panel_review")
        self._rule("step_started", "panel_chair", step=panel)
        self.proposal.workflow_step_instances.filter(
            step__in=["technical_assessment", "expert_review"]
        ).update(status=WorkflowStepInstanceStatuses.SKIPPED)
        self._complete()
        self.assertEqual(len(mail.outbox), 0)

    def test_negative_outcome_fires_step_rejected(self):
        self._rule("step_rejected", "call_managers")
        self._rule("step_completed", "assigned_reviewers")
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.complete_step(
                self.proposal,
                self.instance,
                WorkflowStepOutcomes.INELIGIBLE,
                "Out of scope",
                self.manager,
            )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("was rejected", mail.outbox[0].subject)
        self.assertIn("Out of scope", mail.outbox[0].body)


class StepMailVocabularyTest(NotificationRuleDeliveryTestBase):
    """A marketplace-only deployment never shows its applicants a call, so
    their step mail names the access request alone. The call team's mail
    keeps the call and round in every mode."""

    def _rejection_mail(self, recipient):
        fixtures.author_as_manager(self.proposal)
        decision = self.call.workflow_steps.get(key="allocation_decision")
        self._rule("step_rejected", recipient, step=decision)
        # Move the workflow to the decision step.
        self.instance.status = WorkflowStepInstanceStatuses.COMPLETED
        self.instance.save()
        decision_instance = self.proposal.workflow_step_instances.get(
            step="allocation_decision"
        )
        decision_instance.status = WorkflowStepInstanceStatuses.ACTIVE
        decision_instance.save()
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.reject_at_step(
                self.proposal, decision_instance, "Budget exhausted", self.manager
            )
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def assert_names_call(self, message):
        for text in (message.body, message.alternatives[0][0]):
            self.assertIn(self.call.name, text)
            self.assertIn(self.proposal.round.name, text)

    def assert_names_no_call(self, message):
        for text in (message.subject, message.body, message.alternatives[0][0]):
            self.assertNotIn(self.call.name, text)
            self.assertNotIn(self.proposal.round.name, text)
            # The link's path and the applicant's own name for it aside.
            wording = text.replace("/proposals/", "").replace(self.proposal.name, "")
            self.assertNotIn("proposal", wording.lower())
        self.assertIn(f'Access request "{self.proposal.name}"', message.body)

    @override_config(SERVICE_ACCESS_MODE="marketplace")
    def test_applicant_mail_names_no_call_in_marketplace_mode(self):
        self.assert_names_no_call(self._rejection_mail("applicant"))

    @override_config(SERVICE_ACCESS_MODE="both")
    def test_applicant_mail_names_the_call_in_other_modes(self):
        self.assert_names_call(self._rejection_mail("applicant"))

    @override_config(SERVICE_ACCESS_MODE="marketplace")
    def test_call_team_mail_names_the_call_in_marketplace_mode(self):
        self.assert_names_call(self._rejection_mail("call_managers"))


class OfferingManagerRecipientTest(NotificationRuleDeliveryTestBase):
    """The offering-manager role is scoped to the offerings the proposal
    requested, as read access is; other providers in the call are not told
    the proposal exists."""

    def setUp(self):
        super().setUp()
        self.tech_step = self.call.workflow_steps.get(key="technical_assessment")
        self.tech_step.responsible_role = ResponsibleRoles.OFFERING_MANAGER
        self.tech_step.save()

        # Offering A is accepted and requested by the proposal.
        self.manager_a = structure_factories.UserFactory()
        self.fixture.offering.add_user(self.manager_a, OfferingRole.MANAGER)
        factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.fixture.requested_offering_accepted,
        )

        # Offering B, from another provider, is accepted into the same call
        # but the proposal did not request it.
        self.offering_b = marketplace_fixtures.MarketplaceFixture().offering
        factories.RequestedOfferingFactory(
            call=self.call,
            offering=self.offering_b,
            state=RequestedOfferingStates.ACCEPTED,
            created_by=self.fixture.owner,
        )
        self.manager_b = structure_factories.UserFactory()
        self.offering_b.add_user(self.manager_b, OfferingRole.MANAGER)

    def _recipients(self):
        return sorted(email for m in mail.outbox for email in m.to)

    def test_only_managers_of_requested_offerings_are_mailed(self):
        self._rule("step_started", "responsible_role", step=self.tech_step)
        self._complete()
        self.assertEqual(self._recipients(), [self.manager_a.email])

    def test_offering_requested_but_not_accepted_is_not_mailed(self):
        pending = factories.RequestedOfferingFactory(
            call=self.call,
            offering=marketplace_fixtures.MarketplaceFixture().offering,
            state=RequestedOfferingStates.REQUESTED,
            created_by=self.fixture.owner,
        )
        pending_manager = structure_factories.UserFactory()
        pending.offering.add_user(pending_manager, OfferingRole.MANAGER)
        factories.RequestedResourceFactory(
            proposal=self.proposal, requested_offering=pending
        )
        self._rule("step_started", "responsible_role", step=self.tech_step)
        self._complete()
        self.assertEqual(self._recipients(), [self.manager_a.email])

    def test_resolves_to_nobody_without_a_proposal(self):
        self.assertFalse(
            notification_rules._responsible_role_users(self.tech_step).exists()
        )


class ExtendedContributionReminderTest(ExtendedContributionMixin, test.APITestCase):
    """While one contribution of a step was given more time, each open
    contribution is reminded of its own date, to those who hold it; the
    step's other audiences of the step's later date."""

    def setUp(self):
        super().setUp()
        Notification.objects.update_or_create(
            key="proposal.workflow_step_event", defaults={"enabled": True}
        )
        CallWorkflowStepNotificationRule.objects.filter(
            workflow_step=self.assessment
        ).delete()
        for recipient, values in (
            (
                NotificationRuleRecipients.PROPOSAL_ROLE,
                {"proposal_role": self.external},
            ),
            (NotificationRuleRecipients.CALL_MANAGERS, {}),
        ):
            CallWorkflowStepNotificationRule.objects.create(
                workflow_step=self.assessment,
                trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
                recipient=recipient,
                days_before=3,
                **values,
            )
        self.extend(self.slot_of(self.first))
        mail.outbox = []

    def due(self, step_in, first_in):
        """The step due in ``step_in``, the first evaluator in ``first_in``."""
        now = timezone.now()
        ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            deadline=now + step_in
        )
        StepContribution.objects.filter(pk=self.slot_of(self.second).pk).update(
            due_at=now + step_in
        )
        StepContribution.objects.filter(pk=self.slot_of(self.first).pk).update(
            due_at=now + first_in
        )

    def recipients(self):
        return sorted(email for message in mail.outbox for email in message.to)

    def mails(self):
        """The mails a reminder run builds, without sending them."""
        with mock.patch.object(tasks, "deliver_all") as deliver_all:
            tasks.send_workflow_step_deadline_reminders()
        return [built for call in deliver_all.call_args_list for built in call.args[0]]

    def test_on_the_steps_date_only_its_evaluators_due_then_are_reminded(self):
        self.due(timedelta(days=3), timedelta(days=8))

        tasks.send_workflow_step_deadline_reminders()

        # The call's manager is reminded of the step's later date, the first
        # evaluator of theirs.
        self.assertEqual(self.recipients(), [self.second.email])

    def test_a_holder_completing_the_step_is_told_its_later_date(self):
        # The second evaluator manages the call too: due at the step's own
        # date as an evaluator, they complete the step by its later one.
        self.call.add_user(self.second, CallRole.MANAGER)
        self.due(timedelta(days=1), timedelta(days=3))
        first_due = self.slot_of(self.first).due_at

        told = {}
        for built in self.mails():
            for user in built.recipients:
                told.setdefault(user, []).append(
                    (built.audience, built.context["deadline"])
                )

        # Left out of the rule addressing the role's holders, not of the one
        # addressing the call's managers.
        self.assertEqual(
            told[self.second],
            [(NotificationRuleRecipients.CALL_MANAGERS, first_due)],
        )
        self.assertEqual(
            told[self.manager],
            [(NotificationRuleRecipients.CALL_MANAGERS, first_due)],
        )

    def test_the_steps_completer_is_reminded_of_its_later_date(self):
        self.due(timedelta(days=1), timedelta(days=3))
        first_due = self.slot_of(self.first).due_at

        mails = {tuple(mail.recipients): mail for mail in self.mails()}

        self.assertEqual(set(mails), {(self.first,), (self.manager,)})
        self.assertEqual(mails[(self.manager,)].context["deadline"], first_due)
        self.assertEqual(mails[(self.manager,)].context["days_before"], 3)
        self.instance.refresh_from_db()
        self.assertIn("deadline_approaching:3", self.instance.sent_notifications)

    def test_the_extended_evaluator_is_reminded_of_their_own_date_alone(self):
        self.due(timedelta(days=1), timedelta(days=3))
        first_due = self.slot_of(self.first).due_at

        mails = {tuple(mail.recipients): mail for mail in self.mails()}

        reminder = mails[(self.first,)]
        self.assertEqual(reminder.context["deadline"], first_due)
        self.assertEqual(reminder.context["days_before"], 3)
        self.assertIn(
            "deadline_approaching:3", self.slot_of(self.first).sent_notifications
        )

    def test_each_is_reminded_once(self):
        self.due(timedelta(days=1), timedelta(days=3))

        tasks.send_workflow_step_deadline_reminders()
        tasks.send_workflow_step_deadline_reminders()

        self.assertEqual(
            self.recipients(), sorted([self.first.email, self.manager.email])
        )
        self.assertIn("due in 3 days", mail.outbox[0].subject)

    def test_a_submitted_extension_still_holds_the_steps_date(self):
        self.due(timedelta(days=1), timedelta(days=3))
        StepContribution.objects.filter(pk=self.slot_of(self.first).pk).update(
            status=StepContributionStatuses.SUBMITTED
        )

        mails = self.mails()

        # The step's later date, to its audiences: the first, done, is one
        # of the role's holders as ever.
        self.assertEqual(
            sorted(user.pk for built in mails for user in built.recipients),
            sorted([self.first.pk, self.manager.pk]),
        )
        first_due = self.slot_of(self.first).due_at
        for built in mails:
            self.assertEqual(built.context["deadline"], first_due)

    def test_past_its_own_deadline_the_held_step_is_still_reminded(self):
        self.due(-timedelta(hours=2), timedelta(days=3))

        tasks.send_workflow_step_deadline_reminders()

        self.assertEqual(
            self.recipients(), sorted([self.first.email, self.manager.email])
        )

    def test_without_an_extension_the_step_is_reminded_as_ever(self):
        self.due(timedelta(days=3), timedelta(days=3))
        StepContribution.objects.filter(pk=self.slot_of(self.first).pk).update(
            extended_at=None
        )

        tasks.send_workflow_step_deadline_reminders()

        self.assertEqual(
            self.recipients(),
            sorted([self.first.email, self.second.email, self.manager.email]),
        )
