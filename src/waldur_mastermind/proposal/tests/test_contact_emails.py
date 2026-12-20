"""A proposal's contact emails and a notification rule's extra emails.

A call may ask the applicant for contact addresses (``contact_emails``,
hidden unless the call asks for them); every mail to the applicant about the
proposal is copied to them. A workflow mail rule may carry fixed addresses
(``extra_emails``) copied on every mail it sends. Both are bare addresses,
recorded per recipient without a user and listed in the round's sent emails.
"""

from django.core import mail
from django.test import override_settings
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.logging.models import NotificationDelivery
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole, OfferingRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, tasks
from waldur_mastermind.proposal.enums import (
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ProposalFieldStates,
    ProposalRoleEligibility,
    ProposalStates,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_awarded_resources import (
    AwardedResourcesBase,
)
from waldur_mastermind.proposal.tests.test_notification_roles import (
    ApplicantRolesMixin,
)
from waldur_mastermind.proposal.tests.test_notification_rules import (
    LIST_URL,
    NotificationRuleDeliveryTestBase,
    rule_url,
)
from waldur_mastermind.proposal.tests.test_offering_teams_notifications import (
    mail_after_commit,
)

STATE_MAIL = "proposal.proposal_state_changed"
STEP_MAIL = "proposal.workflow_step_event"


def set_contact_emails_state(call, state):
    config = models.CallProposalFieldConfig.objects.get(call=call)
    config.field_contact_emails = state
    config.save()


class ContactEmailsFieldStateTest(test.APITestCase):
    """The call decides whether the form asks for contact emails."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.call = self.proposal.round.call
        self.applicant = self.fixture.proposal_creator
        self.client.force_authenticate(self.applicant)

    def update(self, value):
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "update_project_details"),
            {"name": self.proposal.name, "contact_emails": value},
        )

    def test_a_new_call_does_not_ask_for_them(self):
        call = factories.CallFactory()
        self.assertEqual(
            models.CallProposalFieldConfig.get_states_for_call(call)["contact_emails"],
            ProposalFieldStates.HIDDEN,
        )

    @override_config(DEFAULT_PROPOSAL_HIDDEN_FIELDS=["description"])
    def test_they_stay_hidden_unless_the_installation_requires_them(self):
        call = factories.CallFactory()
        self.assertEqual(
            models.CallProposalFieldConfig.get_states_for_call(call)["contact_emails"],
            ProposalFieldStates.HIDDEN,
        )
        with override_config(DEFAULT_PROPOSAL_REQUIRED_FIELDS=["contact_emails"]):
            call = factories.CallFactory()
        self.assertEqual(
            models.CallProposalFieldConfig.get_states_for_call(call)["contact_emails"],
            ProposalFieldStates.REQUIRED,
        )

    def test_hidden_they_are_refused_and_not_shown(self):
        response = self.update("contact@example.com")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("contact_emails", response.data)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertNotIn("contact_emails", response.data)

    def test_hidden_they_are_refused_on_creation(self):
        response = self.client.post(
            factories.ProposalFactory.get_list_url(),
            {
                "name": "new",
                "round_uuid": self.fixture.round.uuid.hex,
                "contact_emails": "contact@example.com",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("contact_emails", response.data)

    def test_asked_for_they_are_taken_on_creation(self):
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)

        response = self.client.post(
            factories.ProposalFactory.get_list_url(),
            {
                "name": "new",
                "round_uuid": self.fixture.round.uuid.hex,
                "contact_emails": "contact@example.com",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["contact_emails"], "contact@example.com")

    def test_optional_they_are_taken_and_shown(self):
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)

        response = self.update("contact@example.com, office@example.com")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(
            self.proposal.contact_emails, "contact@example.com, office@example.com"
        )
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(
            response.data["contact_emails"], "contact@example.com, office@example.com"
        )

    def test_an_invalid_address_is_refused_by_name(self):
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)

        response = self.update("contact@example.com, not-an-address")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not-an-address", str(response.data["contact_emails"]))

    def test_optional_they_may_be_left_empty_at_submission(self):
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)

        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "submit")
        )

        self.assertNotIn("contact_emails", str(response.data))

    def test_required_they_block_submission_while_empty(self):
        set_contact_emails_state(self.call, ProposalFieldStates.REQUIRED)
        url = factories.ProposalFactory.get_url(self.proposal, "submit")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("contact_emails", str(response.data))

        self.assertEqual(self.update("contact@example.com").status_code, 200)
        response = self.client.post(url)
        self.assertNotIn("contact_emails", str(response.data))

    def test_once_submitted_they_change_only_when_unlocked(self):
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()

        response = self.update("contact@example.com")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("contact_emails", response.data)


class ContactEmailsVisibilityTest(test.APITestCase):
    """The applicant team and the call team read the contact emails;
    reviewers and experts do not."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal_submitted
        self.call = self.proposal.round.call
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)
        self.proposal.contact_emails = "contact@example.com"
        self.proposal.save()
        self.url = factories.ProposalFactory.get_url(self.proposal)

    def read(self, user):
        self.client.force_authenticate(user)
        return self.client.get(self.url)

    def assert_reads(self, user):
        response = self.read(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["contact_emails"], "contact@example.com")

    def assert_does_not_read(self, user):
        response = self.read(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("contact_emails", response.data)

    def test_the_applicant_team_reads_them(self):
        self.assert_reads(self.fixture.proposal_submitted_creator)
        member = structure_factories.UserFactory()
        self.proposal.add_user(member, ProposalRole.MEMBER)
        self.assert_reads(member)

    def test_the_call_team_reads_them(self):
        self.assert_reads(self.fixture.call_manager)
        self.assert_reads(self.fixture.staff)

    def test_a_reviewer_does_not(self):
        self.assert_does_not_read(self.fixture.reviewer_1)

    def test_an_expert_does_not(self):
        expert = structure_factories.UserFactory()
        self.call.add_user(expert, CallRole.PANEL_MEMBER)
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.CALL_PANEL_MEMBER,
        )
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal, role=role, user=expert
        )
        self.assert_does_not_read(expert)

    def test_an_outsider_does_not_see_the_proposal(self):
        response = self.read(structure_factories.UserFactory())
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_nobody_reads_them_once_the_call_hides_them(self):
        set_contact_emails_state(self.call, ProposalFieldStates.HIDDEN)
        self.assert_does_not_read(self.fixture.proposal_submitted_creator)
        self.assert_does_not_read(self.fixture.call_manager)


class RuleExtraEmailsApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.step = self.call.workflow_steps.get(key="allocation_decision")
        self.client.force_authenticate(self.fixture.call_manager)

    def test_a_rule_carries_extra_emails(self):
        response = self.client.post(
            LIST_URL,
            {
                "workflow_step": self.step.uuid.hex,
                "trigger": NotificationRuleTriggers.STEP_COMPLETED,
                "recipient": NotificationRuleRecipients.CALL_MANAGERS,
                "extra_emails": "office@example.com, host@example.com",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["extra_emails"], "office@example.com, host@example.com"
        )
        rule = models.CallWorkflowStepNotificationRule.objects.get(
            uuid=response.data["uuid"]
        )
        self.assertEqual(rule.extra_emails, "office@example.com, host@example.com")

    def test_an_invalid_address_is_refused_by_name(self):
        rule = self.step.notification_rules.first()

        response = self.client.patch(
            rule_url(rule), {"extra_emails": "office@example.com, office"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("office", str(response.data["extra_emails"]))

    def test_they_are_listed_with_the_steps_rules(self):
        rule = self.step.notification_rules.first()
        rule.extra_emails = "office@example.com"
        rule.save()

        response = self.client.get(
            f"/api/proposal-protected-calls/{self.call.uuid.hex}/workflow_steps/"
        )

        decision = next(s for s in response.data if s["step"] == "allocation_decision")
        listed = next(
            r for r in decision["notification_rules"] if r["uuid"] == rule.uuid.hex
        )
        self.assertEqual(listed["extra_emails"], "office@example.com")


class ContactEmailsCopyTest(ApplicantRolesMixin, NotificationRuleDeliveryTestBase):
    """Every mail to the applicant about the proposal is copied to its contact
    emails, and each mail of a rule to its extra emails."""

    def setUp(self):
        super().setUp()
        Notification.objects.update_or_create(
            key=STATE_MAIL, defaults={"enabled": True}
        )
        self.call.applicant_cc_roles = [
            RoleEnum.PROPOSAL_MANAGER,
            RoleEnum.PROPOSAL_ADMIN,
        ]
        self.call.save()
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)
        self.proposal.contact_emails = "contact@example.com, office@example.com"
        self.proposal.save()
        self.decision_instance = self.proposal.workflow_step_instances.get(
            step="allocation_decision"
        )
        self.decision_instance.status = WorkflowStepInstanceStatuses.ACTIVE
        self.decision_instance.save()

    def announce(self):
        mail.outbox = []
        tasks.notify_user_about_proposal_state_update(
            self.proposal.uuid.hex, ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW
        )

    def reject(self):
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            tasks.workflow_service.reject_at_step(
                self.proposal, self.decision_instance, "No", self.manager
            )

    def test_the_state_change_mail_is_copied_to_them(self):
        self.announce()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.applicant.email])
        self.assertEqual(
            sorted(message.cc),
            sorted(
                [
                    self.pi.email,
                    self.editor.email,
                    "contact@example.com",
                    "office@example.com",
                ]
            ),
        )

    def test_an_address_of_a_recipient_is_mailed_once(self):
        self.proposal.contact_emails = (
            "APPLICANT@example.com, pi@example.com, contact@example.com"
        )
        self.proposal.save()

        self.announce()

        message = mail.outbox[0]
        self.assertEqual(message.to, [self.applicant.email])
        self.assertEqual(
            sorted(message.cc),
            sorted([self.pi.email, self.editor.email, "contact@example.com"]),
        )

    def test_one_delivery_is_recorded_per_address(self):
        self.announce()

        copies = NotificationDelivery.objects.filter(
            notification_key=STATE_MAIL, user__isnull=True
        )
        self.assertEqual(
            sorted(copies.values_list("email", "status")),
            [
                ("contact@example.com", NotificationDelivery.Status.SENT),
                ("office@example.com", NotificationDelivery.Status.SENT),
            ],
        )

    def test_nothing_is_copied_once_the_call_hides_them(self):
        set_contact_emails_state(self.call, ProposalFieldStates.HIDDEN)

        self.announce()

        self.assertEqual(
            sorted(mail.outbox[0].cc), sorted([self.pi.email, self.editor.email])
        )

    def test_a_step_mail_to_the_applicant_is_copied_to_them(self):
        rule = self._rule("step_rejected", "applicant", step=self.decision)
        rule.notified_proposal_roles.set([ProposalRole.MEMBER])

        self.reject()

        message = next(m for m in mail.outbox if self.decision.name in m.subject)
        self.assertEqual(message.to, [self.member.email])
        self.assertEqual(
            sorted(message.cc),
            sorted(
                [
                    self.pi.email,
                    self.editor.email,
                    "contact@example.com",
                    "office@example.com",
                ]
            ),
        )

    def test_a_rule_to_the_applicant_copies_its_extra_emails(self):
        rule = self._rule(
            "step_rejected",
            "applicant",
            step=self.decision,
            extra_emails="ju@example.com, Contact@example.com",
        )
        rule.notified_proposal_roles.set([ProposalRole.MEMBER])

        self.reject()

        message = next(m for m in mail.outbox if self.decision.name in m.subject)
        self.assertEqual(message.to, [self.member.email])
        self.assertEqual(
            sorted(message.cc),
            sorted(
                [
                    self.pi.email,
                    self.editor.email,
                    "contact@example.com",
                    "office@example.com",
                    "ju@example.com",
                ]
            ),
        )

    def test_a_rule_to_another_audience_sends_its_extra_emails_a_copy_each(self):
        self._rule(
            "step_rejected",
            "call_managers",
            step=self.decision,
            extra_emails="ju@example.com, host@example.com",
        )

        self.reject()

        recipients = sorted(
            (tuple(message.to), tuple(message.cc))
            for message in mail.outbox
            if self.decision.name in message.subject
        )
        self.assertEqual(
            recipients,
            sorted(
                [
                    (("host@example.com",), ()),
                    (("ju@example.com",), ()),
                    ((self.manager.email,), ()),
                ]
            ),
        )
        # The contact emails are the applicant's: never on another audience.
        self.assertFalse(
            any(
                "contact@example.com" in message.to + message.cc
                for message in mail.outbox
            )
        )

    def test_an_address_two_rules_name_is_mailed_once(self):
        self._rule(
            "step_rejected",
            "call_managers",
            step=self.decision,
            extra_emails="ju@example.com",
        )
        self._rule(
            "step_rejected",
            "responsible_role",
            step=self.decision,
            extra_emails="JU@example.com",
        )

        self.reject()

        copies = [m for m in mail.outbox if "ju@example.com" in (m.to + m.cc)]
        self.assertEqual(len(copies), 1)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class AwardAcceptanceMailTest(AwardedResourcesBase):
    """Accepting an award, as the EuroHPC calls take it: the applicant is told
    with the principal investigator and proposal administrators copied, and
    the contact emails; the hosting entities hear of it under the award
    response's rule, with the rule's extra emails copied."""

    def setUp(self):
        super().setUp()
        for key in (STATE_MAIL, STEP_MAIL):
            Notification.objects.update_or_create(key=key, defaults={"enabled": True})
        models.CallWorkflowStepNotificationRule.objects.filter(
            workflow_step__call=self.call
        ).delete()
        self.call.applicant_cc_roles = [
            RoleEnum.PROPOSAL_MANAGER,
            RoleEnum.PROPOSAL_ADMIN,
        ]
        self.call.save()
        set_contact_emails_state(self.call, ProposalFieldStates.OPTIONAL)
        self.proposal.contact_emails = "contact@example.com"
        self.proposal.save()
        self.pi = structure_factories.UserFactory(email="pi@example.com")
        self.proposal.add_user(self.pi, ProposalRole.MANAGER)
        self.admin = structure_factories.UserFactory(email="admin@example.com")
        self.proposal.add_user(self.admin, ProposalRole.ADMIN)
        self.team = structure_factories.UserFactory(email="host@example.com")
        self.offering.add_user(self.team, OfferingRole.MANAGER)

        response_step = factories.CallWorkflowStepFactory(
            call=self.call, step="award_response", is_enabled=True
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step="award_response",
            status=WorkflowStepInstanceStatuses.PENDING,
        )
        models.CallWorkflowStepNotificationRule.objects.create(
            workflow_step=response_step,
            trigger=NotificationRuleTriggers.STEP_COMPLETED,
            recipient=NotificationRuleRecipients.OFFERING_TEAMS,
            extra_emails="ju-office@example.com",
        )
        self._start_allocation()
        self._decide()
        self.assertEqual(self.proposal.workflow_step, "award_response")
        mail.outbox = []

    def test_accepting_mails_everyone_in_the_acceptance_criteria(self):
        instance = self.proposal.workflow_step_instances.get(step="award_response")
        with mail_after_commit(), self.captureOnCommitCallbacks(execute=True):
            self.client.force_authenticate(self.applicant)
            response = self.client.post(
                factories.ProposalFactory.get_url(
                    self.proposal, action="complete_workflow_step"
                ),
                {
                    "step_uuid": instance.uuid.hex,
                    "outcome": WorkflowStepOutcomes.ACCEPTED,
                },
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)

        decision = [m for m in mail.outbox if m.to == [self.applicant.email]]
        self.assertEqual(len(decision), 1)
        self.assertEqual(
            sorted(decision[0].cc),
            sorted([self.pi.email, self.admin.email, "contact@example.com"]),
        )
        self.assertEqual(
            sorted(tuple(m.to) for m in mail.outbox if m.to != [self.applicant.email]),
            [("host@example.com",), ("ju-office@example.com",)],
        )

        # Every copy is in the round's sent emails, with its status.
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(
            factories.RoundFactory.get_own_url(self.proposal.round, "sent-emails")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = {
            (row["email"], row["template"], row["status"], row["user_uuid"])
            for row in response.data
            if row["email"] in ("contact@example.com", "ju-office@example.com")
        }
        self.assertEqual(
            rows,
            {
                (
                    "contact@example.com",
                    "proposal_state_changed",
                    NotificationDelivery.Status.SENT,
                    None,
                ),
                (
                    "ju-office@example.com",
                    "workflow_step_event",
                    NotificationDelivery.Status.SENT,
                    None,
                ),
            },
        )
