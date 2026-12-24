"""A time in a proposal mail says its zone.

Mails are rendered in the deployment's TIME_ZONE, UTC on most deployments,
while the portal shows times in the reader's own zone: a deadline written
without a zone is read as local time and is wrong by the offset. Every time a
proposal mail shows therefore goes through the ``datetime_tz`` filter.
"""

import datetime
import pathlib
import re

from django.core import mail
from django.test import TestCase, override_settings
from rest_framework import test

from waldur_core.core.models import Notification
from waldur_core.core.tests.helpers import html_body
from waldur_mastermind.proposal import notification_overrides, tasks
from waldur_mastermind.proposal.tests import fixtures

from .test_assignment_batch_notifications import AssignmentBatchTestMixin

TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates" / "proposal"

# Every context variable of a proposal mail holding a date or a time.
DATE_VARIABLES = {
    "adopted_at",
    "allocation_date",
    "assign_date",
    "cancellation_date",
    "close_date",
    "cutoff",
    "deadline",
    "deadline_date",
    "decision_date",
    "due_at",
    "end_date",
    "expired_at",
    "expires_at",
    "invited_at",
    "rejection_date",
    "review_deadline",
    "round_start_date",
    "sent_at",
    "start_date",
    "submission_date",
    "submitted_at",
    "update_date",
}
VARIABLE = re.compile(r"{{\s*([\w.]+)\s*((?:\|[^}]*)?)}}")

# 10:24 UTC is 13:24 in Tallinn in October (EEST, UTC+3).
DEADLINE = datetime.datetime(2026, 10, 6, 10, 24, tzinfo=datetime.UTC)


class TemplatesStateTheZoneTest(test.APITestCase):
    def test_every_date_in_a_proposal_mail_goes_through_datetime_tz(self):
        unzoned = []
        for path in sorted(TEMPLATES.iterdir()):
            for name, filters in VARIABLE.findall(path.read_text()):
                if name.split(".")[-1] not in DATE_VARIABLES:
                    continue
                if "datetime_tz" not in filters:
                    unzoned.append(f"{path.name}: {{{{ {name}{filters} }}}}")
        self.assertEqual(unzoned, [])


@override_settings(task_always_eager=True, TIME_ZONE="Europe/Tallinn")
class AssignmentInvitationDeadlineTest(AssignmentBatchTestMixin, test.APITestCase):
    def test_the_invitation_states_the_deadline_with_its_zone(self):
        batch = self._create_batch(expires_at=DEADLINE)

        tasks.send_assignment_batch_invitation(batch.uuid)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        for body in (message.body, html_body(message)):
            self.assertIn("2026-10-06 13:24 EEST", body)
            self.assertNotIn("a.m.", body)
            self.assertNotIn("p.m.", body)


class CancellationDateTest(TestCase):
    def setUp(self):
        Notification.objects.update_or_create(
            key="proposal.proposal_cancelled", defaults={"enabled": True}
        )
        self.proposal = fixtures.ProposalFixture().proposal

    def test_the_cancellation_time_states_its_zone(self):
        tasks.notify_proposal_creator_about_cancelled_proposal(
            self.proposal.uuid, DEADLINE.isoformat()
        )

        self.assertIn("2026-10-06 10:24 UTC", mail.outbox[0].body)

    def test_a_task_queued_with_the_old_zone_less_text_still_states_utc(self):
        # Tasks queued before the upgrade carry "%Y-%m-%d %H:%M:%S" in UTC.
        tasks.notify_proposal_creator_about_cancelled_proposal(
            self.proposal.uuid, "2026-10-06 10:24:00"
        )

        self.assertIn("2026-10-06 10:24 UTC", mail.outbox[0].body)


class CallWordingStartsFromThePortalsTest(TestCase):
    def test_every_portal_wording_renders_as_a_calls_wording(self):
        # An override starts from the shipped template, and renders in a
        # sandbox refusing {% load %}: the filter must be reachable there.
        for mail_type_def in notification_overrides.MAIL_TYPES:
            with self.subTest(mail_type=mail_type_def.key):
                sources = notification_overrides.portal_sources(mail_type_def)
                notification_overrides.validate(mail_type_def, **sources)
