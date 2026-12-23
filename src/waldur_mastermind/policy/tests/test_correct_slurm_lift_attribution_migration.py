"""Migration 0021 corrects entries that record a SLURM policy's lift as a hold."""

import importlib
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import reversion
from django.apps import apps as django_apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from waldur_mastermind.marketplace.models import Resource
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.models import (
    SlurmPeriodicUsagePolicy,
    SlurmPolicyEvaluationLog,
)

migration = importlib.import_module(
    "waldur_mastermind.policy.migrations.0021_correct_slurm_lift_attribution"
)

PAUSE = "request_slurm_resource_pausing"
DOWNSCALE = "request_slurm_resource_downscaling"


class CorrectSlurmLiftAttributionTest(TestCase):
    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory()
        self.policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering, apply_to_all=True, actions=f"{PAUSE},{DOWNSCALE}"
        )
        self.recorded = timezone.now() - timedelta(days=30)

    def _entry(self, action=PAUSE, **kwargs):
        return {
            "policy_class": "SlurmPeriodicUsagePolicy",
            "policy_uuid": self.policy.uuid.hex,
            "action": action,
            "timestamp": self.recorded.isoformat(),
            **kwargs,
        }

    def _resource(self, changes=(), field="paused", action=PAUSE, **values):
        """A resource with ``field`` set, an entry for it, and one revision per
        change of the flag the policy made: True for a hold, False for a lift."""
        resource = marketplace_factories.ResourceFactory(offering=self.offering)
        values = {
            field: True,
            "attributes": {
                "other": 1,
                "_policy_attribution": {field: self._entry(action)},
            },
            **values,
        }
        Resource.objects.filter(pk=resource.pk).update(**values)
        resource.refresh_from_db()
        for new in changes:
            with reversion.create_revision():
                reversion.add_to_revision(resource)
                reversion.set_comment(
                    f"Policy action '{action}': {field} changed from {not new} to "
                    f"{new}. Policy: SlurmPeriodicUsagePolicy {self.policy.uuid.hex}."
                )
        return resource

    def _log(self, resource, days, before, after):
        log = SlurmPolicyEvaluationLog.objects.create(
            policy=self.policy,
            resource=resource,
            billing_period="2026-Q4",
            usage_percentage=0,
            grace_limit_percentage=100,
            previous_state={"paused": before, "downscaled": False},
            new_state={"paused": after, "downscaled": False},
        )
        SlurmPolicyEvaluationLog.objects.filter(pk=log.pk).update(
            evaluated_at=self.recorded + timedelta(days=days)
        )

    def _migrate(self, resource, field="paused"):
        migration.correct_lift_entries(
            django_apps, SimpleNamespace(connection=connection)
        )
        resource.refresh_from_db()
        self.assertEqual(resource.attributes["other"], 1)
        return resource.attributes["_policy_attribution"][field]

    def test_grace_period_pause_after_a_lift_is_the_grace_periods(self):
        resource = self._resource([True, False], paused_by_grace_period=True)
        self.assertEqual(self._migrate(resource), {"source": "grace_period"})

    def test_policy_pause_handed_to_the_grace_period_keeps_its_entry(self):
        resource = self._resource([True, False, True], paused_by_grace_period=True)
        self.assertEqual(self._migrate(resource), self._entry())

    def test_pause_the_policy_holds_keeps_its_entry(self):
        resource = self._resource([True])
        self.assertEqual(self._migrate(resource), self._entry())

    def test_entry_without_a_revision_is_left(self):
        resource = self._resource(paused_by_grace_period=True)
        self.assertEqual(self._migrate(resource), self._entry())

    def test_usage_limit_downscale_after_a_lift_is_the_usage_limits(self):
        resource = self._resource(
            [True, False],
            field="downscaled",
            action=DOWNSCALE,
            usage_limit_restriction="downscaled",
        )
        self.assertEqual(
            self._migrate(resource, "downscaled"), {"source": "usage_limit"}
        )

    def test_pause_by_an_unknown_holder_becomes_a_lift_entry(self):
        resource = self._resource([True, False])
        self._log(resource, -1, True, True)
        self.assertEqual(self._migrate(resource), self._entry("reset_pausing"))

    def test_pause_an_evaluation_set_again_keeps_its_entry(self):
        resource = self._resource([True, False])
        self._log(resource, -1, True, True)
        self._log(resource, 1, False, True)
        self._log(resource, 2, True, True)
        self.assertEqual(self._migrate(resource), self._entry())

    def test_pause_an_evaluation_set_and_lifted_again_is_not_the_policys(self):
        resource = self._resource([True, False])
        self._log(resource, -1, True, True)
        self._log(resource, 1, False, True)
        self._log(resource, 2, True, False)
        self.assertEqual(self._migrate(resource), self._entry("reset_pausing"))

    def test_pause_older_than_the_evaluation_log_keeps_its_entry(self):
        """The purged rows may have shown the policy pausing it again."""
        resource = self._resource([True, False])
        self._log(resource, 1, True, True)
        self.assertEqual(self._migrate(resource), self._entry())

    def test_entry_with_a_broken_timestamp_is_left(self):
        for timestamp in (5, "2026-13-45T00:00:00", None):
            entry = self._entry(timestamp=timestamp)
            resource = self._resource(
                [True, False],
                attributes={"other": 1, "_policy_attribution": {"paused": entry}},
            )
            self.assertEqual(self._migrate(resource), entry)

    def test_a_change_made_while_it_runs_is_kept(self):
        resource = self._resource([True, False], paused_by_grace_period=True)
        staff = {"source": "staff"}

        def staff_takes_over(*args):
            Resource.objects.filter(pk=resource.pk).update(
                attributes={"other": 1, "_policy_attribution": {"paused": staff}}
            )
            return True

        with mock.patch.object(migration, "_last_change_was_lift", staff_takes_over):
            self.assertEqual(self._migrate(resource), staff)

    def test_a_holder_that_let_go_while_it_runs_is_not_recorded(self):
        resource = self._resource([True, False], paused_by_grace_period=True)

        def grace_period_ends(*args):
            Resource.objects.filter(pk=resource.pk).update(paused_by_grace_period=False)
            return True

        with mock.patch.object(migration, "_last_change_was_lift", grace_period_ends):
            self.assertEqual(self._migrate(resource), self._entry())

    def test_a_malformed_entry_of_the_other_flag_does_not_fail_it(self):
        resource = self._resource(
            [True, False],
            downscaled=True,
            attributes={
                "other": 1,
                "_policy_attribution": {"paused": self._entry(), "downscaled": "x"},
            },
        )
        self._log(resource, -1, True, True)
        self.assertEqual(self._migrate(resource), self._entry("reset_pausing"))

    def test_a_timestamp_without_an_offset_is_unreadable(self):
        entry = self._entry(timestamp="2026-01-01T00:00:00")
        resource = self._resource(
            [True, False],
            attributes={"other": 1, "_policy_attribution": {"paused": entry}},
        )
        self._log(resource, -1, True, True)
        self.assertEqual(self._migrate(resource), entry)

    def test_an_offset_the_database_rejects_does_not_fail_it(self):
        for offset in ("+23:59", "-20:00", "+05:30:15.123456"):
            with self.subTest(offset=offset):
                entry = self._entry(timestamp=f"2026-01-01T00:00:00{offset}")
                resource = self._resource(
                    [True, False],
                    attributes={"other": 1, "_policy_attribution": {"paused": entry}},
                )
                self._log(resource, -10000, True, True)
                self.assertEqual(
                    self._migrate(resource), {**entry, "action": "reset_pausing"}
                )

    def test_a_timestamp_out_of_range_in_utc_is_unreadable(self):
        for timestamp in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
            with self.subTest(timestamp=timestamp):
                entry = self._entry(timestamp=timestamp)
                resource = self._resource(
                    [True, False],
                    attributes={"other": 1, "_policy_attribution": {"paused": entry}},
                )
                self._log(resource, -10000, True, True)
                self.assertEqual(self._migrate(resource), entry)

    def test_other_entries_are_left(self):
        cost = {"policy_class": "ProjectEstimatedCostPolicy", "action": PAUSE}
        for entry in (cost, {"source": "staff"}):
            resource = self._resource(
                [True, False],
                attributes={"other": 1, "_policy_attribution": {"paused": entry}},
            )
            self.assertEqual(self._migrate(resource), entry)
