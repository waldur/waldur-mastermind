"""A call's dates as calendar events, and a person's iCal feed of them.

Both are read off the rounds' schedules (``round_schedule``), so a change to
a round's plan shows here at once. Per round: its start, its cut-off, its
decision date, and each evaluation step's window up to its due date; a step
run once per round (a panel meeting) is marked as a meeting.

The feed of a person lists the calls and rounds they have a role in: a
call's managers every step of it; a panel member, reviewer, panel chair or
holder of a proposal role the steps the workflow description says they
contribute to or complete, with the round's cut-off and decision. Events name
the step, the call and the round, and nothing of any proposal. They link a
call's managers to its management page and everyone else to their own work
across calls, as that page is the managers' alone.

A feed is read by URL with a token in it, so a calendar client can
subscribe without signing in. Only the token's hash is kept: the URL is
shown when the feed is made, a new one replaces it, and a revoked one is
gone.
"""

import dataclasses
import datetime
import hashlib
import secrets

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.permissions.enums import RoleEnum
from waldur_mastermind.proposal import (
    call_team,
    call_transfer,
    models,
    round_schedule,
    workflow_description,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    PickApprovalStates,
    RoundLifecycleStates,
)
from waldur_mastermind.proposal.permissions import configurable_call_ids
from waldur_mastermind.proposal.working_calendar import WorkingCalendar

MAX_RANGE_DAYS = 400


class EventKinds:
    ROUND_START = "round_start"
    CUTOFF = "cutoff"
    DECISION = "decision"
    STEP = "step"

    CHOICES = (
        (ROUND_START, "Round opens"),
        (CUTOFF, "Round cut-off"),
        (DECISION, "Decision due"),
        (STEP, "Step"),
    )


def call_link(call):
    """The call's rounds on its management page: for those who configure
    the call, as only they can open it."""
    return core_utils.format_homeport_link(
        "call/{call_uuid}/edit/?tab=rounds", call_uuid=call.uuid.hex
    )


def work_link():
    """The person's own work across calls -- tasks, reviews, assignments --
    where the reviewer mails link too: a panel member, reviewer or holder of
    a proposal role cannot open the call's management page."""
    return core_utils.format_homeport_link("reviews/")


def _round_event(call_round, kind, at, title):
    return {
        "uid": f"{kind}-{call_round.uuid.hex}",
        "kind": kind,
        "title": title,
        "start": at,
        "end": at,
        "all_day": False,
        "call_uuid": call_round.call.uuid,
        "call_name": call_round.call.name,
        "round_uuid": call_round.uuid,
        "round_name": call_round.name,
        "step_uuid": None,
        "step_key": "",
        "step_name": "",
        "source": None,
        "warnings": [],
        "meeting": False,
    }


def round_events(schedule, step_keys=None, round_dates=True, link=None) -> list[dict]:
    """The events of one round's ``schedule``: its dates, and its steps --
    those keyed in ``step_keys``, every one when None. Each links to
    ``link``, the call's management page by default."""
    call_round = schedule["round"]
    link = link or call_link(call_round.call)
    events = []
    if round_dates:
        events.append(
            _round_event(
                call_round,
                EventKinds.ROUND_START,
                call_round.start_time,
                "Round opens",
            )
        )
        if call_round.cutoff_time is not None:
            events.append(
                _round_event(
                    call_round, EventKinds.CUTOFF, call_round.cutoff_time, "Cut-off"
                )
            )
        if schedule["decision_date"] is not None:
            events.append(
                _round_event(
                    call_round,
                    EventKinds.DECISION,
                    schedule["decision_date"],
                    "Decision due",
                )
            )
    for planned in schedule["steps"]:
        step = planned["call_step"]
        if step_keys is not None and step.key not in step_keys:
            continue
        if planned["due_at"] is None:
            continue
        event = _round_event(call_round, EventKinds.STEP, planned["start"], "")
        event.update(
            {
                "uid": f"step-{call_round.uuid.hex}-{step.uuid.hex}",
                "title": step.name or step.key,
                "end": planned["due_at"],
                "all_day": step.round_scoped,
                "step_uuid": step.uuid,
                "step_key": step.key,
                "step_name": step.name or step.key,
                "source": planned["source"],
                "warnings": planned["warnings"],
                "meeting": step.round_scoped,
            }
        )
        events.append(event)
    for event in events:
        event["url"] = link
    return events


def _overlaps(event, first, last):
    return event["end"] >= first and event["start"] <= last


def call_calendar(call, start: datetime.date, end: datetime.date, call_round=None):
    """The call's events from ``start`` to ``end`` (dates, both included),
    of one round or all, and its days off in the range."""
    calendar = WorkingCalendar.for_call(call)
    first, last = calendar.start_of(start), calendar.end_of(end)
    rounds = (
        [call_round]
        if call_round is not None
        else call.round_set.prefetch_related("steps")
    )
    steps = round_schedule.evaluation_steps(call)
    events = []
    for each in rounds:
        each.call = call
        planned = round_schedule.schedule(each, calendar, steps, details=False)
        events.extend(
            event for event in round_events(planned) if _overlaps(event, first, last)
        )
    events.sort(key=lambda event: (event["start"], event["uid"]))
    return {
        "start": start,
        "end": end,
        "calendar": calendar,
        "events": events,
        "days_off": calendar.days_off(start, end) if calendar.enabled else [],
    }


# Feeds ----------------------------------------------------------------------

# How far back a round still in a feed may have started: a closed round's
# dates are history, an old one left open is not a plan any more.
FEED_PAST_DAYS = 365


TEAM_ROLES = (RoleEnum.CALL_PANEL_MEMBER, RoleEnum.CALL_REVIEWER)


@dataclasses.dataclass
class _Participation:
    """What ``user`` does in calls they do not manage, read once for the
    whole feed: the rounds they hold a team role for (on the call or on the
    round, as ``call_team`` grants them), the calls they review in, and their
    proposal roles per call."""

    team_rounds: dict
    reviewed_calls: set
    assignments: dict

    @classmethod
    def of(cls, user):
        team_rounds = {
            role: {row["pk"] for row in call_team.round_ids(user, role)}
            for role in TEAM_ROLES
        }
        reviewed_calls = set(
            models.Review.objects.filter(reviewer=user).values_list(
                "proposal__round__call_id", flat=True
            )
        )
        assignments = {}
        for call_id, key, is_lead in (
            models.ProposalRoleAssignment.objects.filter(
                user=user, revoked_at__isnull=True
            )
            .exclude(approval_state=PickApprovalStates.PROPOSED)
            .values_list("proposal__round__call_id", "role__key", "is_lead")
        ):
            keys = assignments.setdefault(call_id, set())
            keys.add(f"{workflow_description.ROLE_PREFIX}{key}")
            if is_lead:
                keys.add(f"{workflow_description.ROLE_LEAD_PREFIX}{key}")
        return cls(team_rounds, reviewed_calls, assignments)

    def call_ids(self, user):
        team_calls = set(
            models.Round.objects.filter(
                pk__in=set().union(*self.team_rounds.values())
            ).values_list("call_id", flat=True)
        )
        chaired = set(
            models.Call.objects.filter(
                Q(panel_chair=user) | Q(panel_vice_chair=user)
            ).values_list("pk", flat=True)
        )
        return team_calls | self.reviewed_calls | set(self.assignments) | chaired

    def actor_keys(self, user, call, call_round):
        """The workflow description's actors ``user`` is in ``call_round``."""
        keys = set(self.assignments.get(call.pk, ()))
        if call_round.pk in self.team_rounds[RoleEnum.CALL_PANEL_MEMBER]:
            keys.add(workflow_description.PANEL_MEMBER)
        if (
            call_round.pk in self.team_rounds[RoleEnum.CALL_REVIEWER]
            or call.pk in self.reviewed_calls
        ):
            keys.add(workflow_description.REVIEWER)
        if user.pk in (call.panel_chair_id, call.panel_vice_chair_id):
            keys.add(workflow_description.PANEL_CHAIR)
        return keys


def _acting_steps(description, actor_keys):
    """Keys of the steps those actors contribute to or complete."""
    return {
        step["key"]
        for step in description["steps"]
        if any(
            cell["actor"] in actor_keys
            and (cell["contributes"]["value"] or cell["completes"]["value"])
            for cell in step["roles"]
        )
    }


def _feed_rounds(call_ids):
    """Per call, its rounds a feed lists, with their round steps."""
    since = timezone.now() - datetime.timedelta(days=FEED_PAST_DAYS)
    rounds = (
        models.Round.objects.filter(call_id__in=call_ids)
        .exclude(lifecycle_state=RoundLifecycleStates.CLOSED)
        .filter(Q(cutoff_time__isnull=True) | Q(cutoff_time__gte=since))
        .prefetch_related("steps")
        .order_by("start_time", "id")
    )
    result = {}
    for call_round in rounds:
        result.setdefault(call_round.call_id, []).append(call_round)
    return result


def feed_events(user, calendars=None) -> list[dict]:
    """The events of ``user``'s feed: see the module docstring. The working
    calendar of each call is kept in ``calendars``, by call uuid."""
    calendars = {} if calendars is None else calendars
    managed = set(configurable_call_ids(user).values_list("pk", flat=True))
    participation = _Participation.of(user)
    taking_part = participation.call_ids(user) - managed
    calls = (
        models.Call.objects.filter(pk__in=managed | taking_part)
        .exclude(state=CallStates.ARCHIVED)
        .select_related("manager__customer")
    )
    rounds_of = _feed_rounds([call.pk for call in calls])
    events = []
    for call in calls:
        rounds = rounds_of.get(call.pk)
        if not rounds:
            continue
        calendar = calendars.setdefault(call.uuid, WorkingCalendar.for_call(call))
        steps = round_schedule.evaluation_steps(call)
        description, link = None, call_link(call)
        if call.pk not in managed:
            description = workflow_description.describe(*_description_inputs(call))
            link = work_link()
        for call_round in rounds:
            call_round.call = call
            step_keys = (
                None
                if description is None
                else _acting_steps(
                    description, participation.actor_keys(user, call, call_round)
                )
            )
            planned = round_schedule.schedule(
                call_round, calendar, steps, details=False
            )
            events.extend(round_events(planned, step_keys, link=link))
    events.sort(key=lambda event: (event["start"], event["uid"]))
    return events


def feed(user) -> str:
    """``user``'s feed as an iCalendar document."""
    calendars = {}
    return to_ical(feed_events(user, calendars), calendars=calendars)


def _description_inputs(call):
    """The workflow document of ``call`` for its role matrix alone: the
    rounds' schedules are read separately."""
    document, _ = call_transfer.export_call(
        call, {"documents": False, "offerings": False}
    )
    return document, workflow_description.live_context(call)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@transaction.atomic
def create_feed(user) -> str:
    """A new feed token for ``user``, replacing any earlier one."""
    token = secrets.token_urlsafe(32)
    models.CalendarFeed.objects.update_or_create(
        user=user,
        defaults={"token_hash": _hash(token), "last_used_at": None},
    )
    return token


def revoke_feed(user) -> bool:
    deleted, _ = models.CalendarFeed.objects.filter(user=user).delete()
    return bool(deleted)


def feed_of_token(token: str):
    """The live feed ``token`` opens, or None. A deactivated user's feed
    opens nothing."""
    feed = (
        models.CalendarFeed.objects.select_related("user")
        .filter(token_hash=_hash(token), user__is_active=True)
        .first()
    )
    if feed is not None:
        models.CalendarFeed.objects.filter(pk=feed.pk).update(
            last_used_at=timezone.now()
        )
    return feed


# iCalendar ------------------------------------------------------------------

PRODID = "-//Waldur//Call calendar//EN"


def _escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        # A lone CR too: some parsers end a line at it.
        .replace("\r", "\\n")
    )


def _fold(line: str) -> str:
    """Lines of at most 75 octets, continued with a space (RFC 5545 3.1)."""
    encoded = line.encode()
    if len(encoded) <= 75:
        return line
    parts, current = [], b""
    for char in line:
        piece = char.encode()
        if len(current) + len(piece) > (75 if not parts else 74):
            parts.append(current.decode())
            current = b""
        current += piece
    parts.append(current.decode())
    return "\r\n ".join(parts)


def _utc(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


def _ical_event(event, calendar, stamp) -> list[str]:
    where = f"{event['call_name']} / {event['round_name']}"
    lines = [
        "BEGIN:VEVENT",
        f"UID:{event['uid']}@waldur",
        f"DTSTAMP:{stamp}",
    ]
    if event["kind"] == EventKinds.STEP and event["meeting"]:
        first = calendar.local_date(event["start"])
        # A fixed date before the planned start would end the event before
        # it begins: it is then the start day alone.
        last = max(calendar.local_date(event["end"]), first)
        lines += [
            f"DTSTART;VALUE=DATE:{first.strftime('%Y%m%d')}",
            # An all-day event ends the day after its last day.
            f"DTEND;VALUE=DATE:{(last + datetime.timedelta(days=1)).strftime('%Y%m%d')}",
            f"SUMMARY:{_escape(event['title'] + ' — ' + where)}",
        ]
    elif event["kind"] == EventKinds.STEP:
        lines += [
            # A moment, not a span: no DTEND, as RFC 5545 wants DTEND later
            # than DTSTART.
            f"DTSTART:{_utc(event['end'])}",
            f"SUMMARY:{_escape('Due: ' + event['title'] + ' — ' + where)}",
        ]
    else:
        lines += [
            f"DTSTART:{_utc(event['start'])}",
            f"SUMMARY:{_escape(event['title'] + ' — ' + where)}",
        ]
    description = f"Call: {event['call_name']}\nRound: {event['round_name']}"
    lines += [
        f"DESCRIPTION:{_escape(description)}",
        f"URL:{event['url']}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT",
    ]
    return lines


def to_ical(events, name="Waldur calls", calendars=None) -> str:
    """``events`` as an iCalendar document; ``calendars`` holds the calls'
    working calendars already read, by call uuid."""
    stamp = _utc(timezone.now())
    calendars = {} if calendars is None else calendars
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape(name)}",
    ]
    for event in events:
        call_uuid = event["call_uuid"]
        if call_uuid not in calendars:
            call = models.Call.objects.select_related("manager").get(uuid=call_uuid)
            calendars[call_uuid] = WorkingCalendar.for_call(call)
        lines += _ical_event(event, calendars[call_uuid], stamp)
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
