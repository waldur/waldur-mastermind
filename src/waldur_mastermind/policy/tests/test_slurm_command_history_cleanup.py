"""Cleanup of the SLURM commands recorded for periodic settings sends."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from waldur_core.configuration.testing import override_config
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import models, tasks
from waldur_mastermind.policy.tests.factories import SlurmPeriodicUsagePolicyFactory


@override_config(
    SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS=30,
    SLURM_POLICY_COMMAND_HISTORY_MAX_PER_RESOURCE=3,
)
class CleanupSlurmCommandHistoryTest(TestCase):
    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory()
        self.policy = SlurmPeriodicUsagePolicyFactory(scope=self.offering)
        self.resource = marketplace_factories.ResourceFactory(offering=self.offering)
        self.other_resource = marketplace_factories.ResourceFactory(
            offering=self.offering
        )
        self.now = timezone.now()

    def _record(self, resource, age):
        row = models.SlurmCommandHistory.objects.create(
            policy=self.policy,
            resource=resource,
            billing_period="2026-Q4",
            command_type="fairshare",
            description="desc",
            shell_command="sacctmgr ...",
            parameters={},
        )
        # executed_at is auto_now_add, so it is set after the insert.
        models.SlurmCommandHistory.objects.filter(pk=row.pk).update(
            executed_at=self.now - age
        )
        return row.pk

    def _remaining(self, resource):
        return set(
            models.SlurmCommandHistory.objects.filter(resource=resource).values_list(
                "pk", flat=True
            )
        )

    def test_rows_past_retention_are_deleted(self):
        kept = self._record(self.resource, timedelta(days=29))
        self._record(self.resource, timedelta(days=31))

        result = tasks.cleanup_slurm_command_history()

        self.assertEqual(self._remaining(self.resource), {kept})
        self.assertEqual(result["expired_count"], 1)
        self.assertEqual(result["over_cap_count"], 0)

    def test_only_the_newest_rows_up_to_the_cap_are_kept(self):
        rows = [self._record(self.resource, timedelta(hours=h)) for h in range(6)]

        result = tasks.cleanup_slurm_command_history()

        # rows[0] is the newest.
        self.assertEqual(self._remaining(self.resource), set(rows[:3]))
        self.assertEqual(result["over_cap_count"], 3)

    def test_rows_sharing_a_timestamp_at_the_cap_keep_the_newest_by_id(self):
        same_time = [self._record(self.resource, timedelta(hours=1)) for _ in range(5)]

        tasks.cleanup_slurm_command_history()

        self.assertEqual(self._remaining(self.resource), set(sorted(same_time)[-3:]))

    def test_resources_under_the_cap_are_untouched(self):
        for h in range(5):
            self._record(self.resource, timedelta(hours=h))
        others = {self._record(self.other_resource, timedelta(hours=h)) for h in (1, 2)}

        tasks.cleanup_slurm_command_history()

        self.assertEqual(self._remaining(self.other_resource), others)
        self.assertEqual(len(self._remaining(self.resource)), 3)

    def test_the_cap_counts_each_policy_separately(self):
        other_policy = SlurmPeriodicUsagePolicyFactory(
            scope=marketplace_factories.OfferingFactory()
        )
        for h in range(3):
            self._record(self.resource, timedelta(hours=h))
        models.SlurmCommandHistory.objects.create(
            policy=other_policy,
            resource=self.resource,
            billing_period="2026-Q4",
            command_type="fairshare",
            description="desc",
            shell_command="sacctmgr ...",
            parameters={},
        )

        tasks.cleanup_slurm_command_history()

        self.assertEqual(len(self._remaining(self.resource)), 4)

    @mock.patch.object(tasks, "COMMAND_HISTORY_DELETE_BATCH", 2)
    def test_deletes_run_in_batches_until_done(self):
        for d in range(31, 36):
            self._record(self.resource, timedelta(days=d))

        result = tasks.cleanup_slurm_command_history()

        self.assertEqual(result["expired_count"], 5)
        self.assertEqual(self._remaining(self.resource), set())

    def test_a_pair_that_shrinks_during_the_run_is_skipped(self):
        # Both pairs are over the cap when they are counted; the second one's
        # rows go (as when its resource is deleted) before it is reached.
        for h in range(5):
            self._record(self.resource, timedelta(hours=h))
            self._record(self.other_resource, timedelta(hours=h))
        real_delete = tasks._delete_command_history_in_batches
        calls = []

        def delete_then_drop_other(queryset):
            calls.append(queryset)
            deleted = real_delete(queryset)
            if len(calls) == 2:  # the first pair's cap; the first call is retention
                models.SlurmCommandHistory.objects.filter(
                    resource=self.other_resource
                ).delete()
            return deleted

        with mock.patch.object(
            tasks, "_delete_command_history_in_batches", delete_then_drop_other
        ):
            result = tasks.cleanup_slurm_command_history()

        self.assertEqual(len(self._remaining(self.resource)), 3)
        self.assertEqual(result["over_cap_count"], 2)

    @override_config(
        SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS=0,
        SLURM_POLICY_COMMAND_HISTORY_MAX_PER_RESOURCE=-1,
    )
    def test_settings_below_one_keep_the_newest_command(self):
        newest = self._record(self.resource, timedelta(hours=1))
        self._record(self.resource, timedelta(hours=2))
        self._record(self.resource, timedelta(days=2))

        result = tasks.cleanup_slurm_command_history()

        self.assertEqual(result["retention_days"], 1)
        self.assertEqual(result["max_per_resource"], 1)
        self.assertEqual(self._remaining(self.resource), {newest})

    @override_config(SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS=10**9)
    def test_a_huge_retention_is_bounded(self):
        result = tasks.cleanup_slurm_command_history()

        self.assertEqual(
            result["retention_days"], tasks.COMMAND_HISTORY_MAX_RETENTION_DAYS
        )

    def test_management_command_runs_both_cleanups(self):
        self._record(self.resource, timedelta(days=31))
        out = StringIO()

        call_command("cleanup_slurm_logs", stdout=out)

        self.assertIn("log entries older than", out.getvalue())
        self.assertIn("1 command history entries older than 30 days", out.getvalue())
        self.assertEqual(self._remaining(self.resource), set())
