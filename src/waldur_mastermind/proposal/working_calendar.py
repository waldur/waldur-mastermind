"""The working calendar of a call: which days count, and when a step is due.

A call's calendar is its managing organisation's -- weekend days, a country's
(and region's) public holidays, the organisation's own closures, the holidays
it works anyway, its timezone -- plus the call's own extra non-working days.
A call cannot take back a day its organisation does not work.

With ``count_working_days`` off the calendar counts calendar days from the
exact start, as deadlines always did. With it on, ``N`` days are the ``N``th
working day after the day the clock starts, and a deadline is the end of that
day in the organisation's timezone; a fixed date on a day off moves to the end
of the next working day.

Public holidays come from the ``holidays`` package, computed offline. It is
imported on first use only: most deployments never switch the calendar on,
and the package's country data is large (see "Lazy imports for heavy optional
dependencies" in the repository's CLAUDE.md).
"""

import dataclasses
import datetime
import functools
import zoneinfo
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from waldur_mastermind.proposal.enums import NonWorkingDayKinds

DEFAULT_WEEKEND_DAYS = (5, 6)  # Saturday, Sunday; Monday is 0.
# How far ahead a working day is looked for before the calendar is called
# broken: a year of days off in a row is a misconfiguration, not a plan.
MAX_DAYS_OFF_IN_A_ROW = 366
# The fields of a call-managing organization its calendar is made of.
ORGANISATION_FIELDS = (
    "count_working_days",
    "calendar_timezone",
    "weekend_days",
    "holiday_country",
    "holiday_subdivision",
    "closures",
    "working_holidays",
)
END_OF_DAY = datetime.time(23, 59, 59)


def default_weekend_days():
    return list(DEFAULT_WEEKEND_DAYS)


def supported_countries() -> dict[str, list[str]]:
    """Country codes the holiday data covers, each with its regions."""
    import holidays

    return holidays.list_supported_countries()


@functools.lru_cache(maxsize=256)
def _public_holidays(country, subdivision, year) -> dict[datetime.date, str]:
    import holidays

    kwargs: dict[str, Any] = {"years": year, "subdiv": subdivision or None}
    try:
        days = holidays.country_holidays(country, language="en_US", **kwargs)
    except NotImplementedError:
        # A country without English names keeps its own.
        days = holidays.country_holidays(country, **kwargs)
    return dict(days.items())


def _parse_date(value, field):
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError({field: _("%(value)s is not a date.") % {"value": value}})


def validate_weekend_days(value):
    if not isinstance(value, list) or any(
        not isinstance(day, int) or isinstance(day, bool) or not 0 <= day <= 6
        for day in value
    ):
        raise ValidationError(
            _("Weekend days are weekday numbers from 0 (Monday) to 6 (Sunday).")
        )
    if len(set(value)) >= 7:
        raise ValidationError(_("At least one day of the week must be a working day."))


def validate_periods(value):
    """A list of ``{"start": date, "end": date, "name": str}``; ``end``
    defaults to ``start``, for a single day."""
    if not isinstance(value, list):
        raise ValidationError(_("Expected a list of periods."))
    for index, period in enumerate(value):
        if not isinstance(period, dict) or "start" not in period:
            raise ValidationError(
                _("Period %(index)s needs a start date.") % {"index": index}
            )
        unknown = set(period) - {"start", "end", "name"}
        if unknown:
            raise ValidationError(
                _("Period %(index)s has unknown fields: %(fields)s.")
                % {"index": index, "fields": ", ".join(sorted(unknown))}
            )
        start = _parse_date(period["start"], "start")
        end = _parse_date(period.get("end") or period["start"], "end")
        if end < start:
            raise ValidationError(
                _("Period %(index)s ends before it starts.") % {"index": index}
            )
        if not isinstance(period.get("name", ""), str):
            raise ValidationError(
                _("The name of period %(index)s must be text.") % {"index": index}
            )


def validate_dates(value):
    if not isinstance(value, list):
        raise ValidationError(_("Expected a list of dates."))
    for item in value:
        _parse_date(item, "date")


def validate_timezone(value):
    try:
        zoneinfo.ZoneInfo(value)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise ValidationError(
            _("%(value)s is not a known timezone.") % {"value": value}
        )


def validate_country(country, subdivision=""):
    if not country:
        if subdivision:
            raise ValidationError(
                {"holiday_subdivision": _("A region needs a country.")}
            )
        return
    countries = supported_countries()
    if country not in countries:
        raise ValidationError(
            {
                "holiday_country": _("No public holiday data for country %(country)s.")
                % {"country": country}
            }
        )
    if subdivision and subdivision not in countries[country]:
        raise ValidationError(
            {
                "holiday_subdivision": _(
                    "No public holiday data for region %(region)s of %(country)s."
                )
                % {"region": subdivision, "country": country}
            }
        )


def _periods(value, kind):
    result = []
    for period in value or []:
        start = _parse_date(period["start"], "start")
        end = _parse_date(period.get("end") or period["start"], "end")
        result.append((start, end, kind, period.get("name") or ""))
    return tuple(result)


@dataclasses.dataclass(frozen=True)
class WorkingCalendar:
    enabled: bool = False
    tz: zoneinfo.ZoneInfo = zoneinfo.ZoneInfo("UTC")
    weekend_days: frozenset = frozenset(DEFAULT_WEEKEND_DAYS)
    country: str = ""
    subdivision: str = ""
    # (start, end, kind, name), both ends included.
    periods: tuple = ()
    working_holidays: frozenset = frozenset()

    @classmethod
    def of(cls, organisation, call=None) -> "WorkingCalendar":
        """The calendar of ``organisation`` with the extra days of ``call``."""
        if organisation is None:
            return cls()
        periods = _periods(organisation.closures, NonWorkingDayKinds.CLOSURE)
        if call is not None:
            periods += _periods(call.extra_non_working_days, NonWorkingDayKinds.CALL)
        return cls(
            enabled=organisation.count_working_days,
            tz=zoneinfo.ZoneInfo(organisation.calendar_timezone or "UTC"),
            weekend_days=frozenset(organisation.weekend_days or ()),
            country=organisation.holiday_country or "",
            subdivision=organisation.holiday_subdivision or "",
            periods=periods,
            working_holidays=frozenset(
                _parse_date(d, "working_holidays")
                for d in organisation.working_holidays or ()
            ),
        )

    @classmethod
    def for_call(cls, call) -> "WorkingCalendar":
        return cls.of(call.manager, call)

    # days -----------------------------------------------------------------

    def day_off(self, day: datetime.date) -> tuple[str, str] | None:
        """``(kind, name)`` of why ``day`` is not worked, or None. A call's
        or a closure's day is reported before a holiday or weekend on it."""
        for start, end, kind, name in self.periods:
            if start <= day <= end:
                return kind, name
        if self.country and day not in self.working_holidays:
            name = _public_holidays(self.country, self.subdivision, day.year).get(day)
            if name is not None:
                return NonWorkingDayKinds.PUBLIC_HOLIDAY, name
        if day.weekday() in self.weekend_days:
            return NonWorkingDayKinds.WEEKEND, day.strftime("%A")
        return None

    def is_working_day(self, day: datetime.date) -> bool:
        return self.day_off(day) is None

    def next_working_day(self, day: datetime.date) -> datetime.date:
        """The first working day after ``day``."""
        for _offset in range(MAX_DAYS_OFF_IN_A_ROW):
            day += datetime.timedelta(days=1)
            if self.is_working_day(day):
                return day
        raise ValidationError(
            _("The working calendar has no working day within a year of %(day)s.")
            % {"day": day.isoformat()}
        )

    def check_runs(self) -> None:
        """Refuse days off that run on for ``MAX_DAYS_OFF_IN_A_ROW`` days:
        a deadline counted into such a run has no working day to fall on,
        and a step that reaches it could not start or end."""
        for start, _end, _kind, _name in self.periods:
            try:
                self.next_working_day(start - datetime.timedelta(days=1))
            except ValidationError:
                raise ValidationError(
                    _(
                        "With these days off, no day is worked for a year from "
                        "%(day)s: a deadline there would have no day to fall on."
                    )
                    % {"day": start.isoformat()}
                )

    def days_off(self, first: datetime.date, last: datetime.date) -> list[dict]:
        """Every day off from ``first`` to ``last``, both included."""
        result, day = [], first
        while day <= last:
            off = self.day_off(day)
            if off is not None:
                result.append({"date": day, "kind": off[0], "name": off[1]})
            day += datetime.timedelta(days=1)
        return result

    # instants ---------------------------------------------------------------

    def local_date(self, moment: datetime.datetime) -> datetime.date:
        return moment.astimezone(self.tz).date()

    def end_of(self, day: datetime.date) -> datetime.datetime:
        """The deadline instant of ``day``: its end, in the calendar's zone."""
        return datetime.datetime.combine(day, END_OF_DAY, tzinfo=self.tz).astimezone(
            datetime.UTC
        )

    def start_of(self, day: datetime.date) -> datetime.datetime:
        return datetime.datetime.combine(
            day, datetime.time(), tzinfo=self.tz
        ).astimezone(datetime.UTC)

    def due_after(self, start: datetime.datetime, days: int) -> datetime.datetime:
        """When ``days`` days counted from ``start`` end: calendar days from
        the exact instant with the calendar off, else the end of the
        ``days``th working day after the day of ``start``."""
        if not self.enabled:
            return start + datetime.timedelta(days=days)
        day = self.local_date(start)
        for _count in range(days):
            day = self.next_working_day(day)
        return self.end_of(day)

    def fixed(self, due_at: datetime.datetime) -> tuple[datetime.datetime, bool]:
        """``(deadline, moved)`` of a fixed due date: with the calendar on, one
        on a day off moves to the end of the next working day."""
        if not self.enabled:
            return due_at, False
        day = self.local_date(due_at)
        if self.is_working_day(day):
            return due_at, False
        return self.end_of(self.next_working_day(day)), True

    def next_start(self, end: datetime.datetime) -> datetime.datetime:
        """When work after something ending at ``end`` starts: at once with
        the calendar off, else at the start of the next working day."""
        if not self.enabled:
            return end
        return self.start_of(self.next_working_day(self.local_date(end)))
