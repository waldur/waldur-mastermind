import datetime

from django.urls import reverse
from freezegun import freeze_time
from rest_framework import status

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import RoundRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import call_calendar, models
from waldur_mastermind.proposal.enums import (
    CallStates,
    ResponsibleRoles,
    RoundLifecycleStates,
    TeamScopes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_round_schedule import (
    LU,
    UTC,
    RoundScheduleTestBase,
)

FEED_URL = "/api/proposal-calendar-feed/"


def _local(value, tz=LU):
    return value.astimezone(tz)


@freeze_time("2026-12-01 09:00:00")
class CallCalendarTest(RoundScheduleTestBase):
    def get(self, user=None, **params):
        self.client.force_authenticate(user or self.manager)
        return self.client.get(
            factories.CallFactory.get_protected_url(self.call, "calendar"), params
        )

    def test_a_month_of_the_round_with_its_days_off(self):
        response = self.get(start="2026-12-01", end="2027-01-31")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        events = response.data["events"]
        kinds = [(event["kind"], event["step_key"]) for event in events]
        self.assertIn(("cutoff", ""), kinds)
        self.assertIn(("step", "check"), kinds)
        self.assertIn(("step", "allocation_decision"), kinds)
        check = next(event for event in events if event["step_key"] == "check")
        # The step's window ends on its due date: five working days after
        # Christmas Eve, the end of Mon 4 Jan 2027 in Luxembourg.
        self.assertEqual(_local(check["end"]).date(), datetime.date(2027, 1, 4))
        self.assertEqual(check["source"], "call")
        # The later round has no date in the range.
        self.assertEqual(
            {event["round_uuid"] for event in events}, {self.round.uuid.hex}
        )
        days_off = {day["date"]: day["kind"] for day in response.data["days_off"]}
        self.assertEqual(days_off[datetime.date(2026, 12, 25)], "public_holiday")
        self.assertEqual(days_off[datetime.date(2026, 12, 26)], "public_holiday")
        self.assertEqual(days_off[datetime.date(2027, 1, 2)], "weekend")

    def test_one_round(self):
        response = self.get(
            start="2027-02-01", end="2027-06-30", round_uuid=self.round.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {event["round_uuid"] for event in response.data["events"]},
            {self.round.uuid.hex},
        )

    def test_a_month_by_default(self):
        response = self.get()
        self.assertEqual(response.data["start"], datetime.date(2026, 12, 1))
        self.assertEqual(response.data["end"], datetime.date(2026, 12, 31))

    def test_range_is_bounded(self):
        self.assertEqual(
            self.get(start="2027-01-01", end="2026-12-01").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.get(start="2026-01-01", end="2027-12-31").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_a_month_by_default_is_the_organisations_month(self):
        # 23:30 UTC on New Year's Eve is already 1 January in Luxembourg.
        with freeze_time("2026-12-31 23:30:00"):
            response = self.get()
        self.assertEqual(response.data["start"], datetime.date(2027, 1, 1))
        self.assertEqual(response.data["end"], datetime.date(2027, 1, 31))

    def test_only_those_who_configure_the_call(self):
        self.assertEqual(
            self.get(user=self.panel_member).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.get(user=structure_factories.UserFactory()).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.get(user=structure_factories.UserFactory(is_staff=True)).status_code,
            status.HTTP_200_OK,
        )


@freeze_time("2026-12-01 09:00:00")
class CalendarFeedTest(RoundScheduleTestBase):
    def setUp(self):
        super().setUp()
        # The panel completes the technical assessment; the manager the rest.
        self.technical.completer = ResponsibleRoles.PANEL_MEMBER
        self.technical.save()

    def make_feed(self, user):
        self.client.force_authenticate(user)
        response = self.client.post(FEED_URL)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(None)
        return response.data["url"]

    def read(self, url):
        self.client.force_authenticate(None)
        return self.client.get(url)

    def summaries(self, content):
        return [
            line[len("SUMMARY:") :]
            for line in content.replace("\r\n ", "").split("\r\n")
            if line.startswith("SUMMARY:")
        ]

    def test_feed_of_a_call_manager(self):
        response = self.read(self.make_feed(self.manager))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response["Content-Type"].startswith("text/calendar"))
        content = response.content.decode()
        self.assertTrue(content.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertTrue(content.endswith("END:VCALENDAR\r\n"))
        summaries = self.summaries(content)
        for key in (
            "Check",
            "Technical_Assessment",
            "Scientific_Assessment",
            "Allocation_Decision",
        ):
            self.assertTrue(
                any(summary.startswith(f"Due: {key} ") for summary in summaries),
                (key, summaries),
            )
        # Both rounds' cut-offs.
        self.assertEqual(sum(summary.startswith("Cut-off") for summary in summaries), 2)
        # The check's due date: the end of Mon 4 Jan 2027 in Luxembourg.
        self.assertIn("DTSTART:20270104T225959Z", content)
        self.assertIsNotNone(
            models.CalendarFeed.objects.get(user=self.manager).last_used_at
        )

    def test_feed_of_a_panel_member_lists_their_steps_only(self):
        content = self.read(self.make_feed(self.panel_member)).content.decode()
        due = [s for s in self.summaries(content) if s.startswith("Due: ")]
        self.assertEqual(
            {summary.split(" ")[1] for summary in due}, {"Technical_Assessment"}
        )
        self.assertTrue(any(s.startswith("Cut-off") for s in self.summaries(content)))

    def lines(self, content):
        return content.replace("\r\n ", "").split("\r\n")

    def test_a_panel_member_of_one_round_gets_that_rounds_steps(self):
        RoundRole.PANEL_MEMBER.add_permission(PermissionEnum.EVALUATE_PROPOSALS)
        self.call.team_scope = TeamScopes.ROUND
        self.call.save(update_fields=["team_scope"])
        member = structure_factories.UserFactory()
        self.later_round.add_user(member, RoundRole.PANEL_MEMBER)
        uids = [
            line
            for line in self.lines(self.read(self.make_feed(member)).content.decode())
            if line.startswith("UID:step-")
        ]
        # The technical assessment the panel completes, in their round only.
        self.assertEqual(
            uids,
            [f"UID:step-{self.later_round.uuid.hex}-{self.technical.uuid.hex}@waldur"],
        )

    def test_a_moment_has_no_end_and_a_name_cannot_break_its_line(self):
        self.check.name = "Check\rURL:https://elsewhere.example"
        self.check.save(update_fields=["name"])
        content = self.read(self.make_feed(self.manager)).content.decode()
        # RFC 5545 wants DTEND later than DTSTART: a moment has none.
        self.assertNotIn("DTEND:", content)
        self.assertNotIn("\rURL:", content)
        self.assertNotIn("URL:https://elsewhere.example", self.lines(content))
        self.assertTrue(
            any(
                "Check\\nURL:https://elsewhere.example" in line
                for line in self.lines(content)
            )
        )

    def test_a_meeting_fixed_before_it_starts_is_its_first_day(self):
        self.technical.round_scoped = True
        self.technical.save()
        # Due on Sat 2 Jan (moved to Mon 4 Jan), before the panel's stage
        # starts on Tue 5 Jan: the event is that day, not a negative span.
        response = self.patch(
            {"step": "technical_assessment", "due_at": "2027-01-02T12:00:00Z"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        content = self.read(self.make_feed(self.manager)).content.decode()
        self.assertIn(
            "DTSTART;VALUE=DATE:20270105\r\nDTEND;VALUE=DATE:20270106", content
        )

    def urls(self, content):
        return {
            line[len("URL:") :]
            for line in content.replace("\r\n ", "").split("\r\n")
            if line.startswith("URL:")
        }

    def test_managers_are_linked_to_the_call(self):
        content = self.read(self.make_feed(self.manager)).content.decode()
        self.assertEqual(
            self.urls(content),
            {f"https://example.com/call/{self.call.uuid.hex}/edit/?tab=rounds"},
        )

    def test_others_are_linked_to_their_own_work(self):
        # The call's management page answers them 404: they hold no
        # CALL.LIST on the call.
        content = self.read(self.make_feed(self.panel_member)).content.decode()
        self.assertEqual(self.urls(content), {"https://example.com/reviews/"})

    def test_feed_of_someone_without_a_role_is_empty(self):
        content = self.read(
            self.make_feed(structure_factories.UserFactory())
        ).content.decode()
        self.assertNotIn("BEGIN:VEVENT", content)

    def test_closed_rounds_and_archived_calls_are_left_out(self):
        self.round.lifecycle_state = RoundLifecycleStates.CLOSED
        self.round.save(update_fields=["lifecycle_state"])
        url = self.make_feed(self.manager)
        content = self.read(url).content.decode()
        self.assertNotIn(f"{self.round.uuid.hex}@", content)
        self.assertIn(f"{self.later_round.uuid.hex}@", content)
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.ARCHIVED)
        self.assertNotIn("BEGIN:VEVENT", self.read(url).content.decode())

    def test_meeting_is_an_all_day_event(self):
        self.technical.round_scoped = True
        self.technical.save()
        content = self.read(self.make_feed(self.manager)).content.decode()
        # The panel meets in the second stage, from Tue 5 Jan 2027 to its due
        # date, Mon 18 Jan: an all-day event ends the day after.
        self.assertIn(
            "DTSTART;VALUE=DATE:20270105\r\nDTEND;VALUE=DATE:20270119", content
        )

    def test_a_new_feed_replaces_the_old_one(self):
        old = self.make_feed(self.manager)
        new = self.make_feed(self.manager)
        self.assertEqual(self.read(old).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.read(new).status_code, status.HTTP_200_OK)
        self.assertEqual(
            models.CalendarFeed.objects.filter(user=self.manager).count(), 1
        )

    def test_revoked_feed_is_gone(self):
        url = self.make_feed(self.manager)
        self.client.force_authenticate(self.manager)
        self.assertFalse(
            models.CalendarFeed.objects.get(user=self.manager).token_hash in url
        )
        response = self.client.post(FEED_URL + "revoke/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self.read(url).status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(self.manager)
        self.assertFalse(self.client.get(FEED_URL).data["active"])

    def test_unknown_token_and_inactive_owner(self):
        self.assertEqual(
            self.read(
                "http://testserver"
                + reverse("proposal-calendar-feed-ics", kwargs={"token": "x" * 43})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        url = self.make_feed(self.manager)
        self.manager.is_active = False
        self.manager.save()
        self.assertEqual(self.read(url).status_code, status.HTTP_404_NOT_FOUND)

    def test_feed_status_needs_sign_in(self):
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(FEED_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )
        self.client.force_authenticate(self.manager)
        self.assertFalse(self.client.get(FEED_URL).data["active"])
        self.make_feed(self.manager)
        self.client.force_authenticate(self.manager)
        self.assertTrue(self.client.get(FEED_URL).data["active"])


def test_ical_text_is_escaped_and_folded():
    assert call_calendar._escape("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    line = "SUMMARY:" + "ä" * 60
    folded = call_calendar._fold(line)
    assert folded.replace("\r\n ", "") == line
    assert all(len(part.encode()) <= 75 for part in folded.split("\r\n"))


def test_utc_rendering():
    moment = datetime.datetime(2027, 1, 4, 23, 59, 59, tzinfo=LU)
    assert call_calendar._utc(moment) == "20270104T225959Z"
    assert call_calendar._utc(moment.astimezone(UTC)) == "20270104T225959Z"
