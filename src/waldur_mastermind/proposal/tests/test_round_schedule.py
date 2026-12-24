"""A round's step schedule on the call's working calendar: durations in
working days, the round's own durations and fixed dates, and the running
deadlines a calendar change would move."""

import datetime
import types
import zoneinfo

from django.db import transaction
from django.test import SimpleTestCase
from django.urls import get_resolver, reverse
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_transfer,
    models,
    round_schedule,
    workflow_checks,
    workflow_description,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    DeadlineRules,
    EvaluationStart,
    OutcomeSets,
    ProposalStates,
    ResponsibleRoles,
    RoundLifecycleStates,
    StepKinds,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.working_calendar import WorkingCalendar

LU = zoneinfo.ZoneInfo("Europe/Luxembourg")
UTC = datetime.UTC

# The URLconf is loaded before time is frozen: a library it imports
# (pydantic, for the SCIM views) cannot build a schema of freezegun's datetime.
get_resolver().url_patterns


def organisation(**values):
    defaults = {
        "count_working_days": True,
        "calendar_timezone": "Europe/Luxembourg",
        "weekend_days": [5, 6],
        "holiday_country": "LU",
        "holiday_subdivision": "",
        "closures": [],
        "working_holidays": [],
    }
    return types.SimpleNamespace(**{**defaults, **values})


def normalise(value):
    """The response's data with its date-times as datetimes (under
    freezegun the renderer cannot write them), and dates as text."""
    if isinstance(value, dict):
        return {key: normalise(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalise(item) for item in value]
    if isinstance(value, str) and "T" in value and value[:4].isdigit():
        parsed = parse_datetime(value)
        return parsed if parsed is not None else value
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value.isoformat()
    return value


def end_of(year, month, day):
    return datetime.datetime(year, month, day, 23, 59, 59, tzinfo=LU).astimezone(UTC)


class WorkingCalendarTest(SimpleTestCase):
    # Thu 24 Dec 2026, mid-morning in Luxembourg.
    START = datetime.datetime(2026, 12, 24, 10, 0, tzinfo=LU).astimezone(UTC)

    def test_ten_working_days_from_christmas_eve_in_luxembourg(self):
        # Skipped: 25-26 Dec (holidays), weekends, 1 Jan. Counted: 28, 29,
        # 30, 31 Dec, 4, 5, 6, 7, 8 and 11 Jan.
        calendar = WorkingCalendar.of(organisation())
        self.assertEqual(calendar.due_after(self.START, 10), end_of(2027, 1, 11))

    def test_closure_days_are_skipped_too(self):
        calendar = WorkingCalendar.of(
            organisation(
                closures=[{"start": "2026-12-28", "end": "2026-12-31", "name": "Xmas"}]
            )
        )
        self.assertEqual(calendar.due_after(self.START, 10), end_of(2027, 1, 15))

    def test_a_call_adds_days_off(self):
        call = types.SimpleNamespace(
            extra_non_working_days=[{"start": "2027-01-04", "name": "Panel travel"}]
        )
        calendar = WorkingCalendar.of(organisation(), call)
        self.assertEqual(calendar.due_after(self.START, 10), end_of(2027, 1, 12))
        self.assertEqual(
            calendar.day_off(datetime.date(2027, 1, 4)), ("call", "Panel travel")
        )

    def test_a_worked_holiday_counts(self):
        calendar = WorkingCalendar.of(organisation(working_holidays=["2027-01-01"]))
        self.assertEqual(calendar.due_after(self.START, 10), end_of(2027, 1, 8))

    def test_without_a_country_only_weekends_are_off(self):
        calendar = WorkingCalendar.of(organisation(holiday_country=""))
        # 24 Dec counts from the next day: 25, 28, 29, 30, 31 Dec, 1, 4-7 Jan.
        self.assertEqual(calendar.due_after(self.START, 10), end_of(2027, 1, 7))

    def test_fixed_date_on_a_saturday_moves_to_monday(self):
        calendar = WorkingCalendar.of(organisation())
        saturday = datetime.datetime(2027, 9, 25, 17, 0, tzinfo=UTC)
        self.assertEqual(calendar.fixed(saturday), (end_of(2027, 9, 27), True))
        monday = datetime.datetime(2027, 9, 27, 17, 0, tzinfo=UTC)
        self.assertEqual(calendar.fixed(monday), (monday, False))

    def test_switched_off_counts_calendar_days_from_the_instant(self):
        calendar = WorkingCalendar.of(organisation(count_working_days=False))
        self.assertEqual(
            calendar.due_after(self.START, 10), self.START + datetime.timedelta(days=10)
        )
        saturday = datetime.datetime(2027, 9, 25, 17, 0, tzinfo=UTC)
        self.assertEqual(calendar.fixed(saturday), (saturday, False))

    def test_days_off_name_their_reason(self):
        calendar = WorkingCalendar.of(organisation())
        days = calendar.days_off(
            datetime.date(2026, 12, 24), datetime.date(2026, 12, 27)
        )
        self.assertEqual(
            [(d["date"].day, d["kind"]) for d in days],
            [(25, "public_holiday"), (26, "public_holiday"), (27, "weekend")],
        )


@freeze_time("2026-12-01 09:00:00")
class RoundScheduleTestBase(test.APITestCase):
    """A call evaluated at the cut-off, Thu 24 Dec 2026 10:00 Luxembourg
    time, with three stages: a check (5 days), a technical and a scientific
    assessment side by side (10 and 15 days), and the decision (5 days).
    The organisation counts working days with Luxembourg's holidays."""

    def setUp(self):
        for permission in (
            PermissionEnum.LIST_CALLS,
            PermissionEnum.LIST_PROPOSALS,
            PermissionEnum.LIST_ROUNDS,
            PermissionEnum.UPDATE_CALL,
        ):
            CallRole.MANAGER.add_permission(permission)
        CallRole.PANEL_MEMBER.add_permission(PermissionEnum.LIST_CALLS)
        self.call = factories.CallFactory(
            state=CallStates.ACTIVE, evaluation_start=EvaluationStart.AT_CUTOFF
        )
        self.organisation = self.call.manager
        self.organisation.count_working_days = True
        self.organisation.holiday_country = "LU"
        self.organisation.calendar_timezone = "Europe/Luxembourg"
        self.organisation.save()
        self.call.workflow_steps.all().delete()
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.panel_member = structure_factories.UserFactory()
        self.call.add_user(self.panel_member, CallRole.PANEL_MEMBER)
        self.check = self.add_step("check", 0, duration_in_days=5)
        self.technical = self.add_step(
            "technical_assessment",
            1,
            kind=StepKinds.ASSESSMENT,
            outcome_set=OutcomeSets.DONE,
            duration_in_days=10,
        )
        self.scientific = self.add_step(
            "scientific_assessment",
            2,
            kind=StepKinds.ASSESSMENT,
            outcome_set=OutcomeSets.DONE,
            duration_in_days=15,
            parallel_with_previous=True,
        )
        self.decision = self.add_step(
            "allocation_decision", 3, duration_in_days=5, is_allocation_decision=True
        )
        self.cutoff = datetime.datetime(2026, 12, 24, 10, 0, tzinfo=LU).astimezone(UTC)
        self.round = factories.RoundFactory(
            call=self.call,
            start_time=self.cutoff - datetime.timedelta(days=60),
            cutoff_time=self.cutoff,
        )
        self.later_round = factories.RoundFactory(
            call=self.call,
            start_time=self.cutoff + datetime.timedelta(days=60),
            cutoff_time=self.cutoff + datetime.timedelta(days=120),
        )

    def add_step(self, key, order, kind=StepKinds.DECISION, **values):
        values.setdefault("outcome_set", OutcomeSets.APPROVAL)
        values.setdefault("completer", ResponsibleRoles.CALL_MANAGER)
        return models.CallWorkflowStep.objects.create(
            call=self.call, key=key, kind=kind, name=key.title(), order=order, **values
        )

    def url(self, call_round=None, action="schedule"):
        return factories.RoundFactory.get_url(
            self.call, call_round or self.round, action
        )

    def get_schedule(self, call_round=None, user=None):
        self.client.force_authenticate(user or self.manager)
        response = self.client.get(self.url(call_round))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        data = normalise(response.data)
        return {step["key"]: step for step in data["steps"]}, data

    def patch(self, data, call_round=None, user=None):
        self.client.force_authenticate(user or self.manager)
        return self.client.patch(self.url(call_round), data, format="json")


class RoundScheduleTest(RoundScheduleTestBase):
    def test_stages_follow_each_other_on_working_days(self):
        steps, data = self.get_schedule()
        self.assertEqual(data["anchor_source"], "cutoff")
        check = steps["check"]
        self.assertEqual(check["source"], "call")
        # 28, 29, 30, 31 Dec and 4 Jan.
        self.assertEqual(check["due_at"], end_of(2027, 1, 4))
        # The next stage starts the next working day; 10 and 15 working days.
        technical = steps["technical_assessment"]
        self.assertEqual(
            technical["start"],
            datetime.datetime(2027, 1, 5, tzinfo=LU).astimezone(UTC),
        )
        self.assertEqual(technical["due_at"], end_of(2027, 1, 18))
        scientific = steps["scientific_assessment"]
        self.assertEqual(scientific["due_at"], end_of(2027, 1, 25))
        self.assertTrue(scientific["critical"])
        self.assertFalse(technical["critical"])
        # The stage ends with its longest step.
        self.assertEqual(steps["allocation_decision"]["due_at"], end_of(2027, 2, 1))
        self.assertIn(
            {"date": "2026-12-25", "kind": "public_holiday", "name": "Christmas Day"},
            data["days_off"],
        )

    def test_call_days_off_must_leave_a_working_day_within_a_year(self):
        self.client.force_authenticate(self.manager)
        url = factories.CallFactory.get_protected_url(self.call)
        response = self.client.patch(
            url,
            {"extra_non_working_days": [{"start": "2027-01-01", "end": "2028-01-31"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("extra_non_working_days", response.data)
        response = self.client.patch(
            url,
            {"extra_non_working_days": [{"start": "2027-01-04", "end": "2027-01-08"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_round_duration_moves_the_step_and_later_steps_of_that_round_only(self):
        response = self.patch({"step": "check", "duration_in_days": 10})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        steps, _ = self.get_schedule()
        self.assertEqual(steps["check"]["source"], "round_duration")
        self.assertEqual(steps["check"]["due_at"], end_of(2027, 1, 11))
        self.assertEqual(steps["technical_assessment"]["due_at"], end_of(2027, 1, 25))
        other, _ = self.get_schedule(self.later_round)
        self.assertEqual(other["check"]["source"], "call")
        self.assertEqual(other["check"]["duration_in_days"], 5)

    def test_fixed_date_wins_and_clearing_falls_back_one_level(self):
        self.patch({"step": "check", "duration_in_days": 10})
        due = datetime.datetime(2027, 1, 7, 12, 0, tzinfo=UTC)
        self.patch({"step": "check", "due_at": due.isoformat()})
        steps, _ = self.get_schedule()
        self.assertEqual(steps["check"]["source"], "fixed")
        self.assertEqual(steps["check"]["due_at"], due)
        self.patch({"step": "check", "due_at": None})
        steps, _ = self.get_schedule()
        self.assertEqual(steps["check"]["source"], "round_duration")
        self.patch({"step": "check", "duration_in_days": None})
        steps, _ = self.get_schedule()
        self.assertEqual(steps["check"]["source"], "call")

    def test_fixed_date_on_a_saturday_moves_with_a_warning(self):
        saturday = datetime.datetime(2027, 1, 9, 17, 0, tzinfo=UTC)
        response = self.patch({"step": "check", "due_at": saturday.isoformat()})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        steps = {s["key"]: s for s in normalise(response.data)["steps"]}
        self.assertEqual(steps["check"]["due_at"], end_of(2027, 1, 11))
        self.assertEqual(steps["check"]["fixed_due_at"], saturday)
        self.assertIn("non_working_day", steps["check"]["warnings"])

    def test_due_after_the_decision_date_is_flagged(self):
        self.round.allocation_date = end_of(2027, 1, 20)
        self.round.save(update_fields=["allocation_date"])
        steps, _ = self.get_schedule()
        self.assertNotIn(
            "past_decision_date", steps["technical_assessment"]["warnings"]
        )
        self.assertIn("past_decision_date", steps["scientific_assessment"]["warnings"])

    def test_calendar_off_plans_calendar_days_from_the_cutoff(self):
        self.organisation.count_working_days = False
        self.organisation.save(update_fields=["count_working_days"])
        steps, data = self.get_schedule()
        day = datetime.timedelta(days=1)
        self.assertEqual(steps["check"]["due_at"], self.cutoff + 5 * day)
        self.assertEqual(
            steps["scientific_assessment"]["due_at"],
            self.cutoff + 20 * day,
        )
        self.assertEqual(data["days_off"], [])

    def test_planning_a_round_before_it_starts(self):
        response = self.patch(
            {"step": "technical_assessment", "duration_in_days": 30},
            call_round=self.later_round,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_past_fixed_date_is_refused(self):
        response = self.patch({"step": "check", "due_at": "2026-11-01T12:00:00Z"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_patch_names_something_to_change(self):
        response = self.patch({"step": "check"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_only_those_who_configure_the_call_read_and_write_it(self):
        self.client.force_authenticate(self.panel_member)
        self.assertEqual(
            self.client.get(self.url()).status_code, status.HTTP_404_NOT_FOUND
        )
        response = self.patch(
            {"step": "check", "duration_in_days": 3}, user=self.panel_member
        )
        self.assertIn(
            response.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        )
        self.assertFalse(models.RoundStep.objects.filter(duration_in_days=3).exists())

    def test_workflow_description_carries_each_rounds_schedule(self):
        self.patch({"step": "check", "duration_in_days": 10})
        description = workflow_description.describe_call(self.call)
        schedules = {r["uuid"]: r["schedule"] for r in description["call"]["rounds"]}
        this = {s["call_step"].key: s for s in schedules[self.round.uuid.hex]["steps"]}
        self.assertEqual(this["check"]["source"], "round_duration")
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "workflow-description")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rounds = {r["uuid"]: r for r in normalise(response.data)["call"]["rounds"]}
        steps = {s["key"]: s for s in rounds[self.round.uuid.hex]["schedule"]["steps"]}
        self.assertEqual(steps["check"]["due_at"], end_of(2027, 1, 11))


class DecisionDateCheckTest(RoundScheduleTestBase):
    """The workflow check against each round's own schedule. The steps up to
    the decision add up to 25 days: with working days on, the first round's
    decision is due 1 Feb 2027, else 18 Jan."""

    DAY = datetime.timedelta(days=1)

    def findings(self):
        self.call.refresh_from_db()
        return [
            f["message"]
            for f in workflow_checks.check_call(self.call)
            if f["code"] == "durations_exceed_decision_date"
        ]

    def allow(self, days, call_round=None):
        call_round = call_round or self.round
        call_round.allocation_date = call_round.cutoff_time + days * self.DAY
        call_round.save(update_fields=["allocation_date"])

    def working_days_off(self):
        self.organisation.count_working_days = False
        self.organisation.save(update_fields=["count_working_days"])

    def plan(self, step, **values):
        models.RoundStep.objects.update_or_create(
            round=self.round, call_step=step, defaults=values
        )

    def test_working_days_can_outlast_a_date_the_plain_sum_fits(self):
        self.allow(30)
        self.assertEqual(
            self.findings(),
            [
                "In round 1 the decision is due 1 February 2027, after the "
                "round's decision date, 23 January 2027: Check (5 working days) → "
                "Scientific_Assessment (15 working days) → "
                "Allocation_Decision (5 working days)."
            ],
        )
        self.working_days_off()
        self.assertEqual(self.findings(), [])

    def test_calendar_off_compares_days_as_before(self):
        self.working_days_off()
        self.allow(25)
        self.assertEqual(self.findings(), [])
        self.allow(24)
        [message] = self.findings()
        self.assertIn("Check (5 days)", message)

    def test_a_round_duration_makes_that_round_late_only(self):
        self.working_days_off()
        self.allow(30)
        self.allow(30, self.later_round)
        self.assertEqual(self.findings(), [])
        self.plan(self.check, duration_in_days=20)
        [message] = self.findings()
        self.assertIn("In round 1 ", message)
        self.assertIn("Check (20 days)", message)

    def test_a_round_duration_makes_that_round_on_time_only(self):
        self.working_days_off()
        self.allow(20)
        self.allow(20, self.later_round)
        self.assertEqual(len(self.findings()), 2)
        self.plan(self.scientific, duration_in_days=1)
        self.plan(self.technical, duration_in_days=1)
        [message] = self.findings()
        self.assertIn("In round 2 ", message)

    def test_a_fixed_date_makes_the_round_late_or_on_time(self):
        self.allow(30)
        self.plan(self.decision, due_at=self.cutoff + 29 * self.DAY)
        self.assertEqual(self.findings(), [])
        self.plan(self.decision, due_at=self.cutoff + 32 * self.DAY)
        [message] = self.findings()
        # The steps before the fixed date do not move it.
        self.assertTrue(
            message.endswith(
                "23 January 2027: Allocation_Decision (fixed: 25 January 2027)."
            ),
            message,
        )

    def test_the_path_starts_at_the_last_fixed_date_that_counts(self):
        self.working_days_off()
        self.allow(30)
        self.plan(self.scientific, due_at=self.cutoff + 28 * self.DAY)
        [message] = self.findings()
        self.assertIn(
            ": Scientific_Assessment (fixed: 21 January 2027) → "
            "Allocation_Decision (5 days).",
            message,
        )

    def test_a_date_fixed_before_the_earlier_steps_end_is_left_out(self):
        self.working_days_off()
        self.allow(20)
        self.plan(self.check, duration_in_days=20)
        for step in (self.technical, self.scientific):
            self.plan(step, due_at=self.cutoff + 10 * self.DAY)
        [message] = self.findings()
        self.assertIn(": Check (20 days) → Allocation_Decision (5 days).", message)

    def test_without_a_duration_the_message_names_no_path(self):
        self.working_days_off()
        self.call.workflow_steps.update(duration_in_days=None)
        self.allow(5)
        self.round.evaluation_started_at = self.cutoff + 10 * self.DAY
        self.round.save(update_fields=["evaluation_started_at"])
        self.assertEqual(
            self.findings(),
            [
                "In round 1 the decision is due 3 January 2027, after the "
                "round's decision date, 29 December 2026."
            ],
        )

    def test_an_open_ended_round_uses_its_allocation_date(self):
        self.later_round.delete()
        self.working_days_off()
        self.round.cutoff_time = None
        self.round.allocation_date = self.round.start_time + 24 * self.DAY
        self.round.save(update_fields=["cutoff_time", "allocation_date"])
        self.assertEqual(len(self.findings()), 1)
        self.round.allocation_date = self.round.start_time + 25 * self.DAY
        self.round.save(update_fields=["allocation_date"])
        self.assertEqual(self.findings(), [])

    def test_the_time_is_named_when_both_fall_on_one_day(self):
        self.round.allocation_date = datetime.datetime(2027, 2, 1, 12, 0, tzinfo=LU)
        self.round.save(update_fields=["allocation_date"])
        [message] = self.findings()
        self.assertIn("1 February 2027, 23:59", message)
        self.assertIn("1 February 2027, 12:00", message)

    def test_a_review_duration_still_limits_a_round_without_a_date(self):
        self.round.review_duration_in_days = 30
        self.round.save(update_fields=["review_duration_in_days"])
        self.assertEqual(len(self.findings()), 1)
        self.working_days_off()
        self.assertEqual(self.findings(), [])

    def test_an_open_ended_round_is_held_to_the_target(self):
        self.later_round.delete()
        self.round.cutoff_time = None
        self.round.save(update_fields=["cutoff_time"])
        self.working_days_off()
        for target, late in ((25, 0), (24, 1)):
            self.call.target_decision_days = target
            self.call.save(update_fields=["target_decision_days"])
            self.assertEqual(len(self.findings()), late)

    def test_an_evaluation_started_late_moves_the_decision(self):
        self.working_days_off()
        self.allow(30)
        self.round.evaluation_started_at = self.cutoff + 10 * self.DAY
        self.round.save(update_fields=["evaluation_started_at"])
        self.assertEqual(len(self.findings()), 1)

    def test_a_decision_without_a_duration_is_due_with_the_steps_before_it(self):
        self.working_days_off()
        self.decision.duration_in_days = None
        self.decision.save(update_fields=["duration_in_days"])
        self.allow(20)
        self.assertEqual(self.findings(), [])
        self.allow(19)
        self.assertEqual(len(self.findings()), 1)


class RunningDeadlinesTest(RoundScheduleTestBase):
    """Proposals at the check once the round's evaluation started."""

    def setUp(self):
        super().setUp()
        self.proposal = factories.ProposalFactory(
            round=self.round, state=ProposalStates.SUBMITTED
        )
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        with freeze_time(self.cutoff):
            with transaction.atomic():
                workflow_service.create_step_instances(self.proposal)
                workflow_service.activate_first_step(self.proposal)
        self.round.evaluation_started_at = self.cutoff
        self.round.lifecycle_state = RoundLifecycleStates.EVALUATING
        self.round.save(update_fields=["evaluation_started_at", "lifecycle_state"])

    def instance(self, call_step=None):
        return self.proposal.workflow_step_instances.get(
            call_step=call_step or self.check
        )

    def test_a_step_starting_gets_the_working_day_deadline(self):
        instance = self.instance()
        self.assertEqual(instance.deadline, end_of(2027, 1, 4))
        self.assertEqual(instance.deadline_rule, DeadlineRules.DURATION)
        self.assertEqual(instance.deadline_counted_from, self.cutoff)

    def test_a_calendar_change_flags_running_deadlines_until_applied(self):
        instance = self.instance()
        instance.sent_notifications = ["deadline_approaching:1"]
        instance.save(update_fields=["sent_notifications"])
        self.organisation.closures = [{"start": "2026-12-28", "end": "2026-12-28"}]
        self.organisation.save(update_fields=["closures"])

        steps, data = self.get_schedule()
        # Not started: planned on the calendar as it is now.
        self.assertEqual(
            steps["technical_assessment"]["start"],
            datetime.datetime(2027, 1, 6, tzinfo=LU).astimezone(UTC),
        )
        # Running: kept, and flagged.
        self.assertEqual(self.instance().deadline, end_of(2027, 1, 4))
        self.assertEqual(
            steps["check"]["pending_changes"],
            [
                {
                    "current_due_at": end_of(2027, 1, 4),
                    "planned_due_at": end_of(2027, 1, 5),
                    "count": 1,
                }
            ],
        )
        self.assertEqual(data["pending_changes_count"], 1)

        self.client.force_authenticate(self.manager)
        response = self.client.post(self.url(action="apply_schedule"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["moved"], 1)
        self.assertEqual(response.data["schedule"]["pending_changes_count"], 0)
        instance = self.instance()
        self.assertEqual(instance.deadline, end_of(2027, 1, 5))
        self.assertEqual(instance.sent_notifications, [])

    def test_a_deadline_set_by_hand_is_not_flagged_or_moved(self):
        instance = self.instance()
        manual = end_of(2027, 2, 1)
        round_schedule.assign(
            instance, round_schedule.Deadline(manual, DeadlineRules.MANUAL)
        )
        instance.save()
        self.organisation.closures = [{"start": "2026-12-28"}]
        self.organisation.save(update_fields=["closures"])
        steps, _ = self.get_schedule()
        self.assertEqual(steps["check"]["pending_changes"], [])
        self.client.force_authenticate(self.manager)
        response = self.client.post(self.url(action="apply_schedule"))
        self.assertEqual(response.data["moved"], 0)
        self.assertEqual(self.instance().deadline, manual)

    def test_a_round_duration_applies_to_proposals_at_the_step_at_once(self):
        response = self.patch({"step": "check", "duration_in_days": 7})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.instance().deadline, end_of(2027, 1, 6))

    def test_a_restart_under_a_fixed_date_keeps_its_clock_when_the_date_goes(self):
        due = datetime.datetime(2027, 1, 7, 12, 0, tzinfo=UTC)
        self.patch({"step": "check", "due_at": due.isoformat()})
        instance = self.instance()
        round_step = models.RoundStep.objects.get(
            round=self.round, call_step=self.check
        )
        restarted = datetime.datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
        instance.save(
            update_fields=round_schedule.restart(instance, round_step, restarted)
        )
        response = self.patch({"step": "check", "due_at": None})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Five working days from the restart on Tue 5 Jan, not from the
        # step's start on Christmas Eve (which would give Mon 4 Jan).
        self.assertEqual(self.instance().deadline, end_of(2027, 1, 12))

    def test_only_call_managers_apply(self):
        self.client.force_authenticate(self.panel_member)
        response = self.client.post(self.url(action="apply_schedule"))
        self.assertIn(
            response.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        )


class WorkingCalendarSettingsTest(test.APITestCase):
    def setUp(self):
        self.organisation = factories.CallManagingOrganisationFactory()
        self.url = factories.CallManagingOrganisationFactory.get_url(self.organisation)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def test_staff_sets_the_calendar(self):
        response = self.client.patch(
            self.url,
            {
                "count_working_days": True,
                "weekend_days": [6, 5, 5],
                "holiday_country": "LU",
                "calendar_timezone": "Europe/Luxembourg",
                "closures": [
                    {"start": "2026-12-24", "end": "2027-01-01", "name": "Xmas"}
                ],
                "working_holidays": ["2026-12-26"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.weekend_days, [5, 6])
        self.assertEqual(
            self.organisation.closures,
            [{"start": "2026-12-24", "end": "2027-01-01", "name": "Xmas"}],
        )
        self.assertEqual(self.organisation.working_holidays, ["2026-12-26"])
        self.assertEqual(response.data["closures"][0]["end"], "2027-01-01")

    def test_unknown_country_region_and_timezone_are_refused(self):
        for data in (
            {"holiday_country": "XX"},
            {"holiday_country": "DE", "holiday_subdivision": "ZZ"},
            {"holiday_subdivision": "BY"},
            {"calendar_timezone": "Mars/Olympus"},
            {"weekend_days": [0, 1, 2, 3, 4, 5, 6]},
            {"closures": [{"start": "2027-01-02", "end": "2027-01-01"}]},
            # A year without a working day leaves a deadline nowhere to fall,
            # in one period or in two that meet.
            {"closures": [{"start": "2027-01-01", "end": "2028-02-01"}]},
            {
                "closures": [
                    {"start": "2027-01-01", "end": "2027-07-01"},
                    {"start": "2027-07-02", "end": "2028-01-10"},
                ]
            },
        ):
            response = self.client.patch(self.url, data, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, data)

    def test_a_region_adds_its_own_holidays(self):
        response = self.client.patch(
            self.url,
            {"holiday_country": "DE", "holiday_subdivision": "BY"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.organisation.refresh_from_db()
        calendar = WorkingCalendar.of(self.organisation)
        # Epiphany is a holiday in Bavaria, not in Germany as a whole.
        self.assertEqual(
            present(calendar.day_off(datetime.date(2027, 1, 6)))[0], "public_holiday"
        )


@freeze_time("2026-12-20 12:00:00")
class OrganisationDaysOffTest(test.APITestCase):
    def setUp(self):
        self.organisation = factories.CallManagingOrganisationFactory(
            count_working_days=True,
            calendar_timezone="Europe/Luxembourg",
            weekend_days=[5, 6],
            holiday_country="LU",
            closures=[{"start": "2026-12-28", "end": "2026-12-30", "name": "Winter"}],
            working_holidays=["2026-12-26"],
        )
        self.url = factories.CallManagingOrganisationFactory.get_url(
            self.organisation, "days-off"
        )
        self.client.force_authenticate(structure_factories.UserFactory())

    def test_lists_a_year_of_closures_and_holidays_without_weekends(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        data = normalise(response.data)
        self.assertEqual(data["start"], "2026-12-20")
        self.assertEqual(data["end"], "2027-12-20")
        self.assertEqual(data["timezone"], "Europe/Luxembourg")
        self.assertTrue(data["count_working_days"])
        days = data["days_off"]
        self.assertEqual(
            [(day["date"], day["kind"]) for day in days[:5]],
            [
                # Boxing day is worked; the 27th is a Sunday, left out.
                ("2026-12-25", "public_holiday"),
                ("2026-12-28", "closure"),
                ("2026-12-29", "closure"),
                ("2026-12-30", "closure"),
                ("2027-01-01", "public_holiday"),
            ],
        )
        self.assertEqual(days[1]["name"], "Winter")
        self.assertNotIn("weekend", {day["kind"] for day in days})

    def test_weekends_on_request_and_a_range(self):
        response = self.client.get(
            self.url,
            {"start": "2026-12-24", "end": "2026-12-27", "include_weekends": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [
                (day["date"], day["kind"])
                for day in normalise(response.data)["days_off"]
            ],
            [
                ("2026-12-25", "public_holiday"),
                ("2026-12-26", "weekend"),
                ("2026-12-27", "weekend"),
            ],
        )

    def test_a_backward_or_too_long_range_is_refused(self):
        for params in (
            {"start": "2027-01-02", "end": "2027-01-01"},
            {"start": "2027-01-01", "end": "2028-01-03"},
        ):
            response = self.client.get(self.url, params)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, params)

    def test_anonymous_is_refused(self):
        self.client.force_authenticate(None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class ScheduleTransferTest(RoundScheduleTestBase):
    def test_export_and_import_carry_round_overrides_and_call_days_off(self):
        self.call.extra_non_working_days = [
            {"start": "2027-01-04", "end": "2027-01-04", "name": "Panel travel"}
        ]
        self.call.save(update_fields=["extra_non_working_days"])
        self.patch({"step": "check", "duration_in_days": 8})
        self.patch(
            {"step": "allocation_decision", "due_at": "2027-03-01T12:00:00+00:00"}
        )
        document, _ = call_transfer.export_call(self.call)
        exported = document["rounds"][0]["step_schedule"]
        self.assertEqual(
            exported,
            [
                {"step": "check", "due_at": None, "duration_in_days": 8},
                {
                    "step": "allocation_decision",
                    "due_at": "2027-03-01T12:00:00+00:00",
                    "duration_in_days": None,
                },
            ],
        )
        imported, _, _ = call_transfer.import_call(
            document, self.organisation, self.manager, name="Copy", check_portal=False
        )
        self.assertEqual(
            imported.extra_non_working_days, self.call.extra_non_working_days
        )
        first = imported.round_set.order_by("start_time").first()
        self.assertEqual(
            {
                (rs.call_step.key, rs.due_at, rs.duration_in_days)
                for rs in first.steps.all()
            },
            {
                ("check", None, 8),
                (
                    "allocation_decision",
                    datetime.datetime(2027, 3, 1, 12, 0, tzinfo=UTC),
                    None,
                ),
            },
        )


def test_url_helper_matches_route():
    # The PATCH route shares the GET path.
    assert reverse(
        "proposal-call-schedule_round",
        kwargs={"uuid": "a" * 32, "obj_uuid": "b" * 32},
    ).endswith("/schedule/")
