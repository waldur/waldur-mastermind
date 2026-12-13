"""The dry run and the mail preview count deadlines as the call does: on its
working calendar, from the round's step schedule."""

import datetime
import zoneinfo

from django.urls import get_resolver
from django.utils import timezone
from django.utils.dateparse import parse_datetime as parse_text
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, round_schedule
from waldur_mastermind.proposal.enums import (
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ScheduleSources,
    WorkflowPhases,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_workflow_dry_run import DryRunMixin
from waldur_mastermind.proposal.working_calendar import WorkingCalendar

LU = zoneinfo.ZoneInfo("Europe/Luxembourg")

# The URLconf is loaded before time is frozen: a library it imports
# (pydantic, for the SCIM views) cannot build a schema of freezegun's datetime.
get_resolver().url_patterns
STEP = "administrative_check"


def parse_datetime(value):
    return value if isinstance(value, datetime.datetime) else parse_text(value)


def lu_end_of(day):
    return datetime.datetime.combine(
        day, datetime.time(23, 59, 59), tzinfo=LU
    ).astimezone(datetime.UTC)


class CalendarMixin(DryRunMixin):
    def setUp(self):
        super().setUp()
        self.call = self.import_template("ai_factory_large_scale")
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)
        self.check = models.CallWorkflowStep.objects.get(call=self.call, key=STEP)
        self.check.duration_in_days = 10
        self.check.save(update_fields=["duration_in_days"])
        models.CallWorkflowStepNotificationRule.objects.update_or_create(
            workflow_step=self.check,
            trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
            defaults={"days_before": 3, "is_enabled": True},
        )

    def working_days(self, on=True):
        organisation = self.call.manager
        organisation.count_working_days = on
        organisation.holiday_country = "LU"
        organisation.calendar_timezone = "Europe/Luxembourg"
        organisation.save()

    def reminder_days(self, data):
        return [
            m["day"]
            for m in data["messages"]
            if m["trigger"] == NotificationRuleTriggers.DEADLINE_APPROACHING
            and m["step"] == STEP
        ]


@freeze_time("2026-12-24 09:00:00")
class DryRunWorkingDaysTest(CalendarMixin, test.APITestCase):
    def test_a_step_is_due_on_its_tenth_working_day(self):
        # Thu 24 Dec: Christmas, St Stephen's day, New Year's day and the
        # weekends fall in the ten days.
        self.working_days()
        data = self.ok(self.call, [{"step": STEP, "expire": True}])
        check = self.step(data, STEP)
        self.assertTrue(data["working_days"])
        self.assertEqual(data["timezone"], "Europe/Luxembourg")
        self.assertEqual(parse_datetime(data["started_at"]), timezone.now())
        self.assertEqual(
            parse_datetime(check["deadline"]), lu_end_of(datetime.date(2027, 1, 11))
        )
        self.assertEqual(check["deadline_source"], ScheduleSources.CALL)
        self.assertEqual(check["duration_in_days"], 10)
        self.assertEqual(check["deadline_day"], 18)
        self.assertEqual(check["status"], "expired")
        self.assertEqual(check["ended_day"], 18)
        # The reminder three days before: Fri 8 Jan, calendar days, as the
        # beat sends it.
        self.assertIn(15, self.reminder_days(data))
        reminder = next(
            m
            for m in data["messages"]
            if m["trigger"] == NotificationRuleTriggers.DEADLINE_APPROACHING
            and m["step"] == STEP
        )
        self.assertIn("2027-01-11", reminder["text"])

    def test_the_step_started_mail_names_the_planned_deadline(self):
        self.working_days()
        models.CallWorkflowStepNotificationRule.objects.update_or_create(
            workflow_step=self.check,
            trigger=NotificationRuleTriggers.STEP_STARTED,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
            defaults={"is_enabled": True},
        )
        data = self.ok(self.call)
        started = [
            m
            for m in data["messages"]
            if m["trigger"] == NotificationRuleTriggers.STEP_STARTED
            and m["step"] == STEP
        ]
        self.assertTrue(started)
        self.assertIn("2027-01-11", started[0]["text"])

    def test_a_step_starting_later_counts_from_its_own_day(self):
        self.working_days()
        actions = [{"step": STEP, "outcome": "eligible"}]
        data = self.ok(self.call, actions)
        check = self.step(data, STEP)
        # Decided at its deadline, on day 18: the next step starts then.
        self.assertEqual(check["ended_day"], 18)
        following = [
            s
            for s in data["steps"]
            if s["started_day"] == 18 and s["key"] != STEP and s["duration_in_days"]
        ]
        for step in following:
            start = timezone.now() + datetime.timedelta(days=18)
            expected = WorkingCalendar.for_call(self.call).due_after(
                start, step["duration_in_days"]
            )
            self.assertEqual(parse_datetime(step["deadline"]), expected)

    def test_with_working_days_off_the_days_are_calendar_days(self):
        self.working_days(on=False)
        data = self.ok(self.call, [{"step": STEP, "expire": True}])
        check = self.step(data, STEP)
        self.assertFalse(data["working_days"])
        self.assertEqual(check["deadline_day"], 10)
        self.assertEqual(
            parse_datetime(check["deadline"]),
            timezone.now() + datetime.timedelta(days=10),
        )
        self.assertIn(7, self.reminder_days(data))


@freeze_time("2026-12-24 09:00:00")
class DryRunRoundScheduleTest(CalendarMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.older = factories.RoundFactory(
            call=self.call,
            start_time=timezone.now() - datetime.timedelta(days=90),
            cutoff_time=timezone.now() - datetime.timedelta(days=60),
        )
        self.latest = factories.RoundFactory(
            call=self.call,
            start_time=timezone.now() - datetime.timedelta(days=10),
            cutoff_time=timezone.now() + datetime.timedelta(days=10),
        )

    def test_the_latest_rounds_duration_wins_over_the_calls(self):
        models.RoundStep.objects.create(
            round=self.latest, call_step=self.check, duration_in_days=4
        )
        data = self.ok(self.call, [{"step": STEP, "expire": True}])
        check = self.step(data, STEP)
        self.assertEqual(data["round"]["uuid"], self.latest.uuid.hex)
        self.assertEqual(check["deadline_source"], ScheduleSources.ROUND_DURATION)
        self.assertEqual(check["duration_in_days"], 4)
        self.assertEqual(check["deadline_day"], 4)

    def test_a_picked_rounds_fixed_date_wins(self):
        fixed = timezone.now() + datetime.timedelta(days=6)
        models.RoundStep.objects.create(
            round=self.older, call_step=self.check, due_at=fixed, duration_in_days=4
        )
        data = self.ok(
            self.call, [{"step": STEP, "expire": True}], round=self.older.uuid.hex
        )
        check = self.step(data, STEP)
        self.assertEqual(data["round"]["uuid"], self.older.uuid.hex)
        self.assertEqual(check["deadline_source"], ScheduleSources.FIXED)
        self.assertEqual(parse_datetime(check["deadline"]), fixed)
        self.assertEqual(check["deadline_day"], 6)
        # The latest round has no schedule of its own: the call's duration.
        data = self.ok(self.call, [{"step": STEP, "expire": True}])
        self.assertEqual(self.step(data, STEP)["deadline_source"], ScheduleSources.CALL)

    def test_a_round_of_another_call_is_refused(self):
        other = factories.RoundFactory()
        response = self.dry(self.call, round=other.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("round", response.data["detail"])

    def test_nothing_of_the_real_round_changes(self):
        models.RoundStep.objects.create(
            round=self.latest, call_step=self.check, duration_in_days=4
        )
        self.ok(self.call, [{"step": STEP, "outcome": "eligible"}])
        self.assertEqual(models.RoundStep.objects.count(), 1)
        self.assertEqual(
            models.Round.objects.filter(call__name=self.call.name).count(), 2
        )


@freeze_time("2026-12-01 09:00:00")
class PreviewDeadlineTest(CalendarMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.working_days()
        self.cutoff = datetime.datetime(2026, 12, 24, 10, 0, tzinfo=LU).astimezone(
            datetime.UTC
        )
        self.round = factories.RoundFactory(
            call=self.call,
            start_time=self.cutoff - datetime.timedelta(days=30),
            cutoff_time=self.cutoff,
        )
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)

    def preview(self, step, **params):
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "notification_preview"),
            {
                "step": step,
                "trigger": NotificationRuleTriggers.DEADLINE_APPROACHING,
                "recipient": NotificationRuleRecipients.CALL_MANAGERS,
                **params,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def planned(self, call_round, key):
        plan = round_schedule.schedule(call_round, details=False)
        return next(s for s in plan["steps"] if s["call_step"].key == key)

    def test_the_deadline_is_the_rounds_planned_due_date(self):
        planned = self.planned(self.round, STEP)
        self.assertEqual(planned["due_at"], lu_end_of(datetime.date(2027, 1, 11)))
        data = self.preview(STEP)
        self.assertEqual(parse_datetime(data["deadline"]), planned["due_at"])
        self.assertEqual(data["deadline_source"], ScheduleSources.CALL)
        self.assertIn("2027-01-11", data["text"])

    def test_every_evaluation_step_is_due_as_planned(self):
        plan = round_schedule.schedule(self.round, details=False)
        for planned in plan["steps"]:
            if planned["due_at"] is None:
                continue
            data = self.preview(planned["call_step"].key)
            self.assertEqual(
                parse_datetime(data["deadline"]),
                planned["due_at"],
                planned["call_step"].key,
            )

    def test_a_picked_round_and_its_fixed_date(self):
        fixed = datetime.datetime(2027, 2, 5, 12, 0, tzinfo=LU).astimezone(datetime.UTC)
        later = factories.RoundFactory(
            call=self.call,
            start_time=self.cutoff - datetime.timedelta(days=60),
            cutoff_time=self.cutoff - datetime.timedelta(days=40),
        )
        models.RoundStep.objects.create(round=later, call_step=self.check, due_at=fixed)
        data = self.preview(STEP, round=later.uuid.hex)
        self.assertEqual(parse_datetime(data["deadline"]), fixed)
        self.assertEqual(data["deadline_source"], ScheduleSources.FIXED)
        # By default, the latest round: the call's duration.
        data = self.preview(STEP)
        self.assertEqual(data["deadline_source"], ScheduleSources.CALL)

    def test_a_step_with_no_duration_gets_an_example_date(self):
        step = (
            models.CallWorkflowStep.objects.filter(call=self.call)
            .exclude(phase=WorkflowPhases.EVALUATION)
            .order_by("order")
            .first()
        )
        if step is None:
            self.skipTest("The template has no step after the award.")
        step.duration_in_days = None
        step.save(update_fields=["duration_in_days"])
        self.client.force_authenticate(self.manager)
        data = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "notification_preview"),
            {
                "step": step.key,
                "trigger": NotificationRuleTriggers.STEP_STARTED,
                "recipient": NotificationRuleRecipients.CALL_MANAGERS,
            },
        ).data
        self.assertEqual(data["deadline_source"], "example")
        self.assertEqual(
            parse_datetime(data["deadline"]),
            timezone.now() + datetime.timedelta(days=14),
        )
