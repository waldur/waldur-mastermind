"""The workflow mail sent for a round's proposals, one row per recipient,
for the call team: listed, filtered and exported."""

import csv
import io
from unittest import mock

from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from waldur_core.core import utils as core_utils
from waldur_core.core.models import Notification
from waldur_core.logging.models import NotificationDelivery
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, CustomerRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import exports, models, tasks
from waldur_mastermind.proposal.enums import (
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ProposalStates,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests import test_round_lifecycle as lifecycle

STATE_MAIL = "proposal.proposal_state_changed"
STEP_MAIL = "proposal.workflow_step_event"
SENT = NotificationDelivery.Status.SENT
FAILED = NotificationDelivery.Status.FAILED
DISABLED = NotificationDelivery.Status.DISABLED


class Base(lifecycle.LifecycleTestBase):
    def setUp(self):
        super().setUp()
        for key in (STATE_MAIL, STEP_MAIL):
            Notification.objects.update_or_create(key=key, defaults={"enabled": True})

    def url(self, call_round=None, action="sent-emails"):
        return factories.RoundFactory.get_own_url(
            call_round or self.round, action or None
        )

    def get(self, user=None, call_round=None, action="sent-emails", **params):
        self.client.force_authenticate(user or self.call_manager)
        return self.client.get(self.url(call_round, action), params)

    def proposal(self, call_round=None):
        proposal = factories.ProposalFactory(
            round=call_round or self.round, state=ProposalStates.IN_REVIEW
        )
        proposal.add_user(proposal.created_by, ProposalRole.MANAGER)
        return proposal

    def announce(self, proposal, new_state=ProposalStates.REJECTED):
        """The results mail: the applicant told the proposal's outcome."""
        tasks.notify_user_about_proposal_state_update(
            proposal.uuid.hex, ProposalStates.IN_REVIEW, new_state
        )

    def step_started(self, proposal):
        """A step's mail to the call's managers."""
        call_step = factories.ensure_default_step(self.call, "allocation_decision")
        models.CallWorkflowStepNotificationRule.objects.get_or_create(
            workflow_step=call_step,
            trigger=NotificationRuleTriggers.STEP_STARTED,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
        )
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal, call_step=call_step, step=call_step.key
        )
        tasks.notify_workflow_step_event(
            instance.uuid.hex, NotificationRuleTriggers.STEP_STARTED
        )
        return instance

    @staticmethod
    def rows(response):
        return {
            (row["proposal_uuid"], row["template"], row["email"], row["status"])
            for row in response.data
        }


class ListTest(Base):
    def test_one_row_per_recipient_of_each_mail(self):
        proposal = self.proposal()
        self.announce(proposal)
        instance = self.step_started(proposal)

        response = self.get()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.rows(response),
            {
                (
                    proposal.uuid.hex,
                    "proposal_state_changed",
                    proposal.created_by.email,
                    SENT,
                ),
                (
                    proposal.uuid.hex,
                    "workflow_step_event",
                    self.call_manager.email,
                    SENT,
                ),
            },
        )
        step = next(r for r in response.data if r["template"] == "workflow_step_event")
        self.assertEqual(step["trigger"], NotificationRuleTriggers.STEP_STARTED)
        self.assertEqual(step["audience"], NotificationRuleRecipients.CALL_MANAGERS)
        self.assertEqual(step["step_key"], instance.call_step.key)
        self.assertEqual(step["notification_key"], STEP_MAIL)
        self.assertEqual(step["user_uuid"], self.call_manager.uuid.hex)
        self.assertEqual(step["proposal_name"], proposal.name)
        self.assertTrue(step["subject"])
        self.assertTrue(step["sent_at"])
        # The mail as sent opens through the proposal's workflow-mails.
        self.assertTrue(step["email_log_uuid"])
        response = self.client.get(
            factories.ProposalFactory.get_url(proposal, "workflow-mails"),
            {"uuid": step["email_log_uuid"]},
        )
        self.assertEqual(len(response.data), 1)

    def test_only_the_rounds_own_proposals(self):
        other_round = factories.RoundFactory(call=self.call)
        elsewhere = self.proposal(other_round)
        self.announce(elsewhere)
        proposal = self.proposal()
        self.announce(proposal)

        response = self.get()

        self.assertEqual(
            {row["proposal_uuid"] for row in response.data}, {proposal.uuid.hex}
        )

    def test_a_failed_send_and_a_switched_off_notification_are_listed(self):
        failing, disabled = self.proposal(), self.proposal()
        with mock.patch(
            "waldur_core.core.utils.send_mail", side_effect=RuntimeError("down")
        ):
            self.announce(failing)
        Notification.objects.filter(key=STATE_MAIL).update(enabled=False)
        self.announce(disabled)

        response = self.get()

        self.assertEqual(
            self.rows(response),
            {
                (
                    failing.uuid.hex,
                    "proposal_state_changed",
                    failing.created_by.email,
                    FAILED,
                ),
                (
                    disabled.uuid.hex,
                    "proposal_state_changed",
                    disabled.created_by.email,
                    DISABLED,
                ),
            },
        )
        self.assertEqual({row["email_log_uuid"] for row in response.data}, {None})

    def test_paginated(self):
        for _ in range(3):
            self.announce(self.proposal())

        response = self.get(page_size=2)

        self.assertEqual(len(response.data), 2)
        self.assertEqual(response["X-Result-Count"], "3")

    def test_query_count_does_not_grow_with_rows(self):
        self.announce(self.proposal())
        self.step_started(self.proposal())
        self.client.force_authenticate(self.call_manager)
        with CaptureQueriesContext(connection) as few:
            self.assertEqual(len(self.client.get(self.url()).data), 2)

        for _ in range(3):
            proposal = self.proposal()
            self.announce(proposal)
            self.step_started(proposal)
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(self.client.get(self.url()).data), 8)

        self.assertEqual(len(many), len(few))


class FilterTest(Base):
    def setUp(self):
        super().setUp()
        self.target = self.proposal()
        self.announce(self.target, ProposalStates.REJECTED)
        self.step_started(self.target)
        self.other = self.proposal()
        with mock.patch(
            "waldur_core.core.utils.send_mail", side_effect=RuntimeError("down")
        ):
            self.announce(self.other, ProposalStates.REJECTED)

    def templates(self, **params):
        response = self.get(**params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return sorted(row["template"] for row in response.data)

    def test_by_trigger(self):
        self.assertEqual(
            self.templates(trigger=NotificationRuleTriggers.STEP_STARTED),
            ["workflow_step_event"],
        )
        self.assertEqual(
            self.templates(trigger=[ProposalStates.ACCEPTED, ProposalStates.REJECTED]),
            ["proposal_state_changed", "proposal_state_changed"],
        )
        self.assertEqual(self.templates(trigger="deadline_approaching"), [])

    def test_by_template_status_and_proposal(self):
        self.assertEqual(
            self.templates(template="proposal_state_changed"),
            ["proposal_state_changed", "proposal_state_changed"],
        )
        self.assertEqual(self.templates(status=FAILED), ["proposal_state_changed"])
        self.assertEqual(
            self.templates(proposal_uuid=self.target.uuid.hex),
            ["proposal_state_changed", "workflow_step_event"],
        )

    def test_an_unknown_status_is_refused(self):
        response = self.get(status="bounced")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AccessTest(Base):
    def setUp(self):
        super().setUp()
        self.target = self.proposal()
        self.announce(self.target)

    def test_staff_and_support_read_it(self):
        support = structure_factories.UserFactory(is_support=True)
        for user in (self.staff, support):
            response = self.get(user)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertEqual(len(response.data), 1)

    def test_managers_of_another_call_do_not(self):
        other_call = factories.CallFactory()
        other_manager = structure_factories.UserFactory()
        other_call.add_user(other_manager, CallRole.MANAGER)
        for user in (other_manager, structure_factories.UserFactory()):
            response = self.get(user)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_an_owner_who_sees_the_round_but_does_not_run_the_call_does_not(self):
        # The organization's owners list its rounds, and do not configure
        # its calls.
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_ROUNDS)
        owner = structure_factories.UserFactory()
        self.call.manager.customer.add_user(owner, CustomerRole.OWNER)
        self.assertEqual(self.get(owner, action="").status_code, status.HTTP_200_OK)
        self.assertEqual(self.get(owner).status_code, status.HTTP_403_FORBIDDEN)

    def test_a_reviewer_of_the_call_does_not(self):
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        response = self.get(reviewer)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_the_applicant_team_does_not(self):
        response = self.get(self.target.created_by)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_manager_on_a_proposals_team_does_not_read_its_mail(self):
        own = self.proposal()
        own.add_user(self.call_manager, ProposalRole.MANAGER)
        self.announce(own)

        response = self.get()

        self.assertEqual(
            {row["proposal_uuid"] for row in response.data}, {self.target.uuid.hex}
        )


class PublishResultsTest(Base):
    def test_one_results_mail_per_recipient_per_proposal(self):
        accepted, rejected = self.make_decidable(), self.make_decidable()
        with (
            mock.patch(lifecycle.DECISION_EMAIL),
            mock.patch(lifecycle.STEP_EVENT),
        ):
            self.decide(accepted)
            self.decide(rejected, outcome="declined")
        mail.outbox = []

        # The mail server refuses the rejected proposal's applicant.
        send_mail = core_utils.send_mail
        refused = rejected.created_by.email

        def flaky_send_mail(subject, body, to, *args, **kwargs):
            if refused in to:
                raise RuntimeError("Relay refused")
            return send_mail(subject, body, to, *args, **kwargs)

        with (
            mock.patch(
                lifecycle.DECISION_EMAIL,
                side_effect=tasks.notify_user_about_proposal_state_update,
            ),
            mock.patch(
                "waldur_mastermind.proposal.tasks."
                "notify_reviewer_on_proposal_decision.delay"
            ),
            mock.patch(lifecycle.STEP_EVENT),
            mock.patch("waldur_core.core.utils.send_mail", side_effect=flaky_send_mail),
        ):
            response = self.publish()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        accepted.refresh_from_db()
        rejected.refresh_from_db()

        response = self.get(template="proposal_state_changed")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = sorted(
            (row["proposal_uuid"], row["trigger"], row["email"], row["status"])
            for row in response.data
        )
        self.assertEqual(
            rows,
            sorted(
                [
                    (
                        accepted.uuid.hex,
                        accepted.state,
                        accepted.created_by.email,
                        SENT,
                    ),
                    (rejected.uuid.hex, rejected.state, refused, FAILED),
                ]
            ),
        )
        self.assertEqual(accepted.state, ProposalStates.ACCEPTED)
        self.assertEqual(rejected.state, ProposalStates.REJECTED)
        # Filtered by what the results mail is sent on, the same rows.
        response = self.get(trigger=[ProposalStates.ACCEPTED, ProposalStates.REJECTED])
        self.assertEqual(len(response.data), 2)


class ExportTest(Base):
    def setUp(self):
        super().setUp()
        self.target = self.proposal()
        self.announce(self.target)
        self.step_started(self.target)

    def export(self, user=None, **params):
        self.client.force_authenticate(user or self.call_manager)
        return self.client.get(self.url(action="export-sent-emails"), params)

    def test_csv(self):
        response = self.export(trigger=ProposalStates.REJECTED)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        self.assertIn("sent-emails.csv", response["Content-Disposition"])
        content = b"".join(response.streaming_content).decode()
        header, *rows = list(csv.reader(io.StringIO(content)))
        self.assertEqual(
            header[:4], ["Sent at", "Proposal", "Proposal slug", "Template"]
        )
        self.assertEqual(len(rows), 1)
        row = dict(zip(header, rows[0]))
        self.assertEqual(row["Proposal"], self.target.name)
        self.assertEqual(row["Template"], "proposal_state_changed")
        self.assertEqual(row["Trigger"], ProposalStates.REJECTED)
        self.assertEqual(row["Recipient email"], self.target.created_by.email)
        self.assertEqual(row["Status"], SENT)

    def test_xlsx(self):
        response = self.export(file_format="xlsx")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], exports.XLSX_CONTENT_TYPE)

    def test_unknown_format_is_refused(self):
        self.assertEqual(
            self.export(file_format="pdf").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_not_for_the_applicant(self):
        response = self.export(self.target.created_by)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
