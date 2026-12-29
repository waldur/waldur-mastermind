"""Shared setup of the OpenPortal tests."""

import datetime

import openportal

# The compiled openportal module keeps the first `datetime.date` class it meets
# for the life of the process. If that happens inside freeze_time, it keeps
# freezegun's FakeDate and rejects real dates in every later test: "'date'
# object cannot be cast as 'FakeDate'". Show it the real class at collection,
# before any test can freeze the clock.
openportal.ProjectUsageReport(
    openportal.ProjectIdentifier("project.portal"),
    unit=openportal.UsageUnit("NHR"),
).set_report(datetime.date(2026, 1, 1), openportal.DailyProjectUsageReport())
