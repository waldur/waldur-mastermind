from types import SimpleNamespace

from django.test import SimpleTestCase
from rest_framework import serializers

from waldur_core.core.tests.helpers import error_detail
from waldur_mastermind.marketplace.catalog import offering_checks


def component(**terms_set):
    values = dict(
        name="Cores",
        min_prepaid_duration=None,
        max_prepaid_duration=None,
        prepaid_duration_step=None,
        min_renewal_duration=None,
        max_renewal_duration=None,
        renewal_duration_step=None,
    )
    values.update(terms_set)
    return SimpleNamespace(**values)


class PrepaidDurationTest(SimpleTestCase):
    def refusal(self, months, **terms_set):
        with self.assertRaises(serializers.ValidationError) as caught:
            offering_checks.check_prepaid_duration(
                months, component(**terms_set), "duration"
            )
        return str(error_detail(caught.exception)["duration"])

    def test_any_duration_without_terms(self):
        offering_checks.check_prepaid_duration(7, component(), "duration")

    def test_within_bounds_and_on_step(self):
        offering_checks.check_prepaid_duration(
            9,
            component(
                min_prepaid_duration=3,
                max_prepaid_duration=12,
                prepaid_duration_step=3,
            ),
            "duration",
        )

    def test_below_minimum(self):
        self.assertIn(
            "selected duration of 2 months is less than the minimum required "
            "duration of 3 months for component 'Cores'",
            self.refusal(2, min_prepaid_duration=3),
        )

    def test_above_maximum(self):
        self.assertIn(
            "selected duration of 13 months exceeds the maximum allowed "
            "duration of 12 months",
            self.refusal(13, max_prepaid_duration=12),
        )

    def test_off_step_counts_from_the_minimum(self):
        message = self.refusal(8, min_prepaid_duration=3, prepaid_duration_step=3)
        self.assertIn("selected duration of 8 months is not valid", message)
        self.assertIn("start at 3 months with a step of 3 months (e.g. 3, 6", message)

    def test_off_step_without_minimum_counts_from_zero(self):
        self.assertIn(
            "start at 0 months with a step of 6 months",
            self.refusal(4, prepaid_duration_step=6),
        )

    def test_renewal_terms_do_not_apply(self):
        offering_checks.check_prepaid_duration(
            1, component(min_renewal_duration=6), "duration"
        )


class RenewalDurationTest(SimpleTestCase):
    def refusal(self, months, **terms_set):
        with self.assertRaises(serializers.ValidationError) as caught:
            offering_checks.check_renewal_duration(
                months, component(**terms_set), "extension_months"
            )
        return str(error_detail(caught.exception)["extension_months"])

    def test_below_minimum(self):
        self.assertIn(
            "renewal duration of 2 months is less than the minimum allowed "
            "renewal duration of 3 months for component 'Cores'",
            self.refusal(2, min_renewal_duration=3),
        )

    def test_above_maximum(self):
        self.assertIn(
            "renewal duration of 25 months exceeds the maximum allowed renewal "
            "duration of 24 months",
            self.refusal(25, max_renewal_duration=24),
        )

    def test_off_step(self):
        self.assertIn(
            "renewal duration of 5 months is not valid",
            self.refusal(5, min_renewal_duration=2, renewal_duration_step=2),
        )

    def test_prepaid_terms_do_not_apply(self):
        offering_checks.check_renewal_duration(
            1, component(min_prepaid_duration=6), "extension_months"
        )
