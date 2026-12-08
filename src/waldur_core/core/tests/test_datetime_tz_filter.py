"""The ``datetime_tz`` template filter: a time in a mail says its zone."""

import datetime

from django.template import Context, Template
from django.test import SimpleTestCase, override_settings

from waldur_core.core.templatetags.waldur_dates import datetime_tz

MOMENT = datetime.datetime(2026, 10, 6, 10, 24, 37, tzinfo=datetime.UTC)


class DatetimeTzFilterTest(SimpleTestCase):
    def test_aware_datetime_is_rendered_with_its_zone(self):
        self.assertEqual(datetime_tz(MOMENT), "2026-10-06 10:24 UTC")

    @override_settings(TIME_ZONE="Europe/Tallinn")
    def test_datetime_is_rendered_in_the_deployment_zone(self):
        self.assertEqual(datetime_tz(MOMENT), "2026-10-06 13:24 EEST")

    @override_settings(TIME_ZONE="Europe/Tallinn")
    def test_naive_datetime_is_read_in_the_deployment_zone(self):
        self.assertEqual(
            datetime_tz(datetime.datetime(2026, 1, 6, 10, 24)),
            "2026-01-06 10:24 EET",
        )

    def test_date_has_no_time_and_no_zone(self):
        self.assertEqual(datetime_tz(datetime.date(2026, 9, 15)), "2026-09-15")

    def test_text_passes_through(self):
        self.assertEqual(
            datetime_tz("no cut-off (open until closed)"),
            "no cut-off (open until closed)",
        )

    def test_nothing_renders_as_nothing(self):
        self.assertEqual(datetime_tz(None), "")
        self.assertEqual(datetime_tz(""), "")

    def test_filter_is_a_builtin(self):
        # Mail templates use it without {% load %}: a call's own wording of a
        # mail starts from the shipped template, in a sandbox refusing load.
        rendered = Template("{{ moment|datetime_tz }}").render(
            Context({"moment": MOMENT})
        )
        self.assertEqual(rendered, "2026-10-06 10:24 UTC")
