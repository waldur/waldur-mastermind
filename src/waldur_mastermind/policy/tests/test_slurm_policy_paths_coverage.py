"""Every SLURM policy path acts only on the resources the policy covers.

Usage-triggered evaluation and the settings sync select through
``SlurmPeriodicUsagePolicy.covered_resources``; so do the policy-wide pause and
downscale actions, ``is_triggered``, the keepers, the period-reset sweep and the
staff views. They never restrict a resource the policy does not cover, and
lift a flag on one only where the policy may have set it
(``may_lift_uncovered``): what a resource is left with when its organisation
leaves the policy's groups, but not a pause staff or another policy set.
"""

from unittest import mock

from ddt import data, ddt
from django.core.cache import cache
from django.db import transaction
from django.test import TestCase
from rest_framework import status, test

from waldur_core.core.tests.helpers import ApiTestCaseHost, present, versions_of
from waldur_core.core.utils import get_system_robot
from waldur_core.logging import middleware as logging_middleware
from waldur_core.logging.models import Event
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.models import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import policy_actions, resource_flags, tasks
from waldur_mastermind.policy.models import (
    SlurmPeriodicUsagePolicy,
    SlurmPolicyEvaluationLog,
)
from waldur_mastermind.policy.tests.factories import SlurmPeriodicUsagePolicyFactory

PAUSE = "request_slurm_resource_pausing"
DOWNSCALE = "request_slurm_resource_downscaling"


class CoverageTestMixin(ApiTestCaseHost):
    """An offering whose SLURM policy names one group: ``covered`` belongs to an
    organisation in it, ``uncovered`` to one outside. Usage is set per resource
    with ``self.usage``."""

    def setUp(self):
        cache.clear()
        self.offering = marketplace_factories.OfferingFactory(
            plugin_options={"supports_pausing": True, "supports_downscaling": True}
        )
        self.group = structure_factories.OrganizationGroupFactory()
        self.covered = self._resource(self.group)
        self.uncovered = self._resource()
        self.policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=False,
            actions=f"{PAUSE},{DOWNSCALE}",
            grace_ratio=0.2,
        )
        self.policy.organization_groups.add(self.group)
        self.usage = {}
        patcher = mock.patch.object(
            SlurmPeriodicUsagePolicy,
            "get_resource_usage_percentage",
            autospec=True,
            side_effect=lambda policy, resource, current_period=None: self.usage.get(
                resource.pk, 0.0
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        cache.clear()

    def _resource(self, *groups, **kwargs):
        customer = structure_factories.CustomerFactory()
        customer.organization_groups.add(*groups)
        project = structure_factories.ProjectFactory(customer=customer)
        return marketplace_factories.ResourceFactory(
            offering=self.offering,
            project=project,
            state=ResourceStates.OK,
            **kwargs,
        )

    def _restrict(self, resource):
        resource.paused = True
        resource.downscaled = True
        resource.save()

    def _assert_flags(self, resource, paused, downscaled):
        resource.refresh_from_db()
        self.assertEqual(
            (bool(resource.paused), bool(resource.downscaled)), (paused, downscaled)
        )


class TestPolicyWideActions(CoverageTestMixin, TestCase):
    def test_restricts_only_covered_resources(self):
        self.usage = {self.covered.pk: 150, self.uncovered.pk: 150}
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)
        self._assert_flags(self.covered, True, True)
        self._assert_flags(self.uncovered, False, False)

    def _actions(self, resource):
        resource.refresh_from_db()
        attribution = resource.attributes["_policy_attribution"]
        return attribution["paused"]["action"], attribution["downscaled"]["action"]

    def test_records_a_lift_as_a_lift(self):
        self.usage = {self.covered.pk: 150}
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)
        self.assertEqual(self._actions(self.covered), (PAUSE, DOWNSCALE))

        self.usage = {self.covered.pk: 10}
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)
        self._assert_flags(self.covered, False, False)
        self.assertEqual(
            self._actions(self.covered), ("reset_pausing", "reset_downscaling")
        )

    def test_records_the_lift_of_a_removed_action_as_a_lift(self):
        self.usage = {self.covered.pk: 150}
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)

        SlurmPeriodicUsagePolicy.objects.filter(pk=self.policy.pk).update(actions="")
        self.policy.refresh_from_db()
        policy_actions.lift_slurm_actions(self.policy, {PAUSE, DOWNSCALE})
        self._assert_flags(self.covered, False, False)
        self.assertEqual(
            self._actions(self.covered), ("reset_pausing", "reset_downscaling")
        )

    def test_lifts_its_flags_on_an_uncovered_resource(self):
        self._restrict(self.uncovered)
        self.usage = {self.uncovered.pk: 150}
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)
        self._assert_flags(self.uncovered, False, False)

    def test_is_triggered_counts_only_covered_resources(self):
        self.usage = {self.uncovered.pk: 150}
        self.assertFalse(self.policy.is_triggered())
        self.usage = {self.covered.pk: 150}
        self.assertTrue(self.policy.is_triggered())

    def test_is_triggered_counts_a_blocked_organisation(self):
        """One rule: blocked organisations are covered here as in evaluation."""
        customer = self.covered.project.customer
        customer.blocked = True
        customer.save()
        self.usage = {self.covered.pk: 150}
        self.assertTrue(self.policy.is_triggered())


class TestKeepers(CoverageTestMixin, TestCase):
    def test_a_policy_keeps_no_flag_on_a_resource_it_does_not_cover(self):
        self.usage = {self.covered.pk: 150, self.uncovered.pk: 150}
        self.assertTrue(policy_actions.policies_keep_paused(self.covered))
        self.assertTrue(policy_actions.policies_keep_downscaled(self.covered))
        self.assertFalse(policy_actions.policies_keep_paused(self.uncovered))
        self.assertFalse(policy_actions.policies_keep_downscaled(self.uncovered))


class TestPerResourceEvaluation(CoverageTestMixin, TestCase):
    def _evaluate(self, resource):
        with mock.patch.object(
            SlurmPeriodicUsagePolicy, "apply_policy_actions", return_value=True
        ) as send:
            tasks.evaluate_resource_against_policy(
                str(resource.uuid), str(self.policy.uuid)
            )
        return send

    def test_uncovered_resource_over_threshold_is_not_restricted(self):
        self.usage = {self.uncovered.pk: 150}
        send = self._evaluate(self.uncovered)
        self._assert_flags(self.uncovered, False, False)
        send.assert_not_called()
        # Nothing to lift either, so nothing is logged.
        self.assertFalse(
            SlurmPolicyEvaluationLog.objects.filter(resource=self.uncovered).exists()
        )

    def test_uncovered_restricted_resource_is_released_without_limits(self):
        self._restrict(self.uncovered)
        self.usage = {self.uncovered.pk: 150}
        send = self._evaluate(self.uncovered)
        self._assert_flags(self.uncovered, False, False)
        # The policy's limits are not sent to a resource it does not cover.
        send.assert_not_called()
        log = SlurmPolicyEvaluationLog.objects.get(resource=self.uncovered)
        self.assertEqual(log.new_state, {"paused": False, "downscaled": False})

    def test_release_is_attributed_to_the_policy_and_the_system_robot(self):
        self._restrict(self.uncovered)
        self.usage = {self.uncovered.pk: 150}
        logging_middleware.set_event_context(
            {"user_username": "requesting_user", "user_uuid": "0" * 32}
        )
        try:
            self._evaluate(self.uncovered)
        finally:
            logging_middleware.reset_event_context()

        self.uncovered.refresh_from_db()
        attribution = self.uncovered.attributes["_policy_attribution"]
        self.assertEqual(attribution["paused"]["policy_uuid"], self.policy.uuid.hex)
        self.assertEqual(attribution["downscaled"]["policy_uuid"], self.policy.uuid.hex)
        self.assertEqual(attribution["paused"]["action"], "reset_pausing")
        self.assertEqual(attribution["downscaled"]["action"], "reset_downscaling")
        revision = present(versions_of(self.uncovered).first()).revision
        self.assertEqual(revision.user, get_system_robot())
        self.assertIn("does not cover", revision.comment)
        event = Event.objects.filter(event_type="slurm_policy_evaluation").latest(
            "created"
        )
        self.assertEqual(event.context["user_username"], "system_robot")
        self.assertEqual(event.context["initiated_by_username"], "requesting_user")
        self.assertEqual(event.context["trigger"], "coverage_changed")

    def test_covered_resource_is_still_restricted(self):
        self.usage = {self.covered.pk: 150}
        send = self._evaluate(self.covered)
        self._assert_flags(self.covered, True, True)
        send.assert_called_once()

    def test_restricted_resource_is_evaluated_by_uncovering_policy(self):
        """Usage reported for a restricted resource reaches every policy of the
        offering, so one that no longer covers it can lift its flags."""
        self._restrict(self.uncovered)
        with mock.patch.object(tasks.evaluate_resource_against_policy, "delay") as d:
            tasks.evaluate_slurm_resource_policy(str(self.uncovered.uuid))
        d.assert_called_once_with(str(self.uncovered.uuid), str(self.policy.uuid))


class TestPeriodResetSweep(CoverageTestMixin, TestCase):
    def _queued(self):
        with mock.patch.object(tasks.evaluate_resource_against_policy, "delay") as d:
            tasks.reset_slurm_policies_on_period_boundary()
        return {call.args[0] for call in d.call_args_list}

    def test_queues_uncovered_restricted_resource_whatever_its_usage(self):
        self._restrict(self.covered)
        self._restrict(self.uncovered)
        self.usage = {self.covered.pk: 150, self.uncovered.pk: 150}
        self.assertEqual(self._queued(), {str(self.uncovered.uuid)})

    def test_queues_uncovered_restricted_resource_for_a_total_period(self):
        self.policy.period = SlurmPeriodicUsagePolicy.Periods.TOTAL
        self.policy.save()
        self._restrict(self.uncovered)
        self.assertEqual(self._queued(), {str(self.uncovered.uuid)})


class TestCoverageChangeReleasesFlags(CoverageTestMixin, TestCase):
    """Whatever shrinks the policy's coverage queues the release, which
    evaluates the restricted resources it no longer covers."""

    def setUp(self):
        super().setUp()
        self._restrict(self.covered)

    def _released(self, change):
        with (
            mock.patch.object(
                tasks.release_uncovered_slurm_resources, "delay"
            ) as release,
            mock.patch.object(tasks.evaluate_resource_against_policy, "delay") as ev,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    change()
            for call in release.call_args_list:
                tasks.release_uncovered_slurm_resources(*call.args)
        return release, {call.args[0] for call in ev.call_args_list}

    def test_organisation_leaving_the_group(self):
        customer = self.covered.project.customer
        release, evaluated = self._released(
            lambda: customer.organization_groups.remove(self.group)
        )
        release.assert_called_once_with(self.policy.uuid.hex)
        self.assertEqual(evaluated, {str(self.covered.uuid)})

    def test_group_dropping_the_organisation(self):
        customer = self.covered.project.customer
        _, evaluated = self._released(lambda: self.group.customers.remove(customer))
        self.assertEqual(evaluated, {str(self.covered.uuid)})

    def test_organisation_groups_cleared(self):
        customer = self.covered.project.customer
        _, evaluated = self._released(lambda: customer.organization_groups.clear())
        self.assertEqual(evaluated, {str(self.covered.uuid)})

    def test_group_deleted(self):
        _, evaluated = self._released(self.group.delete)
        self.assertEqual(evaluated, {str(self.covered.uuid)})

    def test_organisation_joining_a_group_releases_nothing(self):
        other = structure_factories.OrganizationGroupFactory()
        customer = self.covered.project.customer
        release, evaluated = self._released(
            lambda: customer.organization_groups.add(other)
        )
        release.assert_not_called()
        self.assertEqual(evaluated, set())

    def test_still_covered_resource_is_not_released(self):
        """The release re-checks coverage after the change."""
        other = structure_factories.OrganizationGroupFactory()
        self.policy.organization_groups.add(other)
        customer = self.covered.project.customer
        customer.organization_groups.add(other)
        _, evaluated = self._released(
            lambda: customer.organization_groups.remove(self.group)
        )
        self.assertEqual(evaluated, set())

    def test_released_resource_has_its_flags_lifted(self):
        customer = self.covered.project.customer
        customer.organization_groups.remove(self.group)
        self.usage = {self.covered.pk: 150}
        with mock.patch.object(
            SlurmPeriodicUsagePolicy, "apply_policy_actions", return_value=True
        ):
            with mock.patch.object(
                tasks.evaluate_resource_against_policy,
                "delay",
                side_effect=tasks.evaluate_resource_against_policy,
            ):
                tasks.release_uncovered_slurm_resources(self.policy.uuid.hex)
        self._assert_flags(self.covered, False, False)


class TestPolicyEditReleasesFlags(CoverageTestMixin, test.APITestCase):
    def test_removing_the_organisations_group_releases_its_resources(self):
        self._restrict(self.covered)
        other = structure_factories.OrganizationGroupFactory()
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        with mock.patch.object(
            tasks.release_uncovered_slurm_resources, "delay"
        ) as release:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    SlurmPeriodicUsagePolicyFactory.get_url(self.policy),
                    {
                        "organization_groups": [
                            structure_factories.OrganizationGroupFactory.get_url(other)
                        ]
                    },
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        release.assert_called_once_with(self.policy.uuid.hex)


class TestStaffViews(CoverageTestMixin, test.APITestCase):
    def test_dry_run_reports_only_covered_resources(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.post(
            SlurmPeriodicUsagePolicyFactory.get_url(self.policy, "dry-run"),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {str(row["resource_uuid"]) for row in response.data["resources"]},
            {str(self.covered.uuid)},
        )


OTHER_POLICY = {"policy_uuid": "0" * 32}


class TestOnlyFlagsThePolicyMaySetAreLifted(CoverageTestMixin, TestCase):
    """On a resource it does not cover, a policy lifts only a flag it could
    have set: it has the action, and no other policy is recorded as setting it.
    A staff pause on a resource the policy never covered stays."""

    def _sweep(self, period):
        with (
            mock.patch.object(
                SlurmPeriodicUsagePolicy, "_get_current_period", return_value=period
            ),
            mock.patch.object(
                tasks.evaluate_resource_against_policy,
                "delay",
                side_effect=tasks.evaluate_resource_against_policy,
            ),
        ):
            tasks.reset_slurm_policies_on_period_boundary()

    def _set(self, resource, attribution=None, **flags):
        for name, value in flags.items():
            setattr(resource, name, value)
        if attribution is not None:
            resource.attributes = {
                "_policy_attribution": {name: attribution for name in flags}
            }
        resource.save()

    def test_total_period_sweep_keeps_staff_pause(self):
        self.policy.actions = "notify_organization_owners"
        self.policy.save()
        self._set(self.uncovered, paused=True)
        self.usage = {self.uncovered.pk: 500}
        self._sweep("total")
        self._assert_flags(self.uncovered, True, False)

    def test_monthly_sweep_keeps_staff_pause_at_high_usage(self):
        self.policy.actions = "notify_organization_owners"
        self.policy.save()
        self._set(self.uncovered, paused=True)
        self.usage = {self.uncovered.pk: 500}
        self._sweep("2026-12")
        self._assert_flags(self.uncovered, True, False)

    def test_sweep_keeps_downscale_of_a_policy_that_only_pauses(self):
        self.policy.actions = PAUSE
        self.policy.save()
        self._set(self.uncovered, downscaled=True)
        self._sweep("2026-12")
        self._assert_flags(self.uncovered, False, True)

    def test_flags_another_policy_set_stay(self):
        self._set(self.uncovered, OTHER_POLICY, paused=True, downscaled=True)
        self._sweep("2026-12")
        self._assert_flags(self.uncovered, True, True)

    def test_flags_this_policy_set_are_lifted(self):
        self._set(
            self.uncovered,
            {"policy_uuid": self.policy.uuid.hex},
            paused=True,
            downscaled=True,
        )
        self._sweep("2026-12")
        self._assert_flags(self.uncovered, False, False)

    def test_policy_wide_actions_keep_flags_another_policy_set(self):
        self._set(self.uncovered, OTHER_POLICY, paused=True, downscaled=True)
        policy_actions.request_slurm_resource_pausing(self.policy)
        policy_actions.request_slurm_resource_downscaling(self.policy)
        self._assert_flags(self.uncovered, True, True)


class TestReleaseLeavesPolicyStateAlone(CoverageTestMixin, TestCase):
    def _evaluate(self, resource):
        tasks.evaluate_resource_against_policy(
            str(resource.uuid), str(self.policy.uuid)
        )
        self.policy.refresh_from_db()

    def test_project_grace_on_an_uncovered_resource_does_not_fire_the_policy(self):
        self.uncovered.downscaled = True
        self.uncovered.save()
        with mock.patch.object(
            tasks.resources_utils, "is_held_by_project_grace", return_value=True
        ):
            self._evaluate(self.uncovered)
        self.assertFalse(self.policy.has_fired)
        self._assert_flags(self.uncovered, False, False)
        log = SlurmPolicyEvaluationLog.objects.get(resource=self.uncovered)
        self.assertEqual(log.actions_taken, [])

    def test_held_uncovered_resource_is_not_logged(self):
        self.uncovered.paused = True
        self.uncovered.save()
        with mock.patch.object(
            tasks.resources_utils, "another_reason_keeps_paused", return_value=True
        ):
            self._evaluate(self.uncovered)
        self._assert_flags(self.uncovered, True, False)
        self.assertFalse(
            SlurmPolicyEvaluationLog.objects.filter(resource=self.uncovered).exists()
        )


class TestThresholdEditReleasesNothing(CoverageTestMixin, test.APITestCase):
    def test_edit_that_keeps_coverage_queues_no_release(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        with mock.patch.object(
            tasks.release_uncovered_slurm_resources, "delay"
        ) as release:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    SlurmPeriodicUsagePolicyFactory.get_url(self.policy),
                    {"grace_ratio": 0.3},
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        release.assert_not_called()


@ddt
class TestStaffFlagsOnUncoveredResources(CoverageTestMixin, test.APITestCase):
    """A flag staff set with ``set_paused`` / ``set_downscaled`` records a staff
    entry naming no policy. A policy that does not cover the resource leaves it
    on every automatic path -- also where an earlier pause and lift of its own
    left an entry naming it. The policy has both actions, so without the entry
    it would take the flags for its own."""

    PATHS = ("release", "period_sweep", "usage_report")

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.usage = {self.covered.pk: 150, self.uncovered.pk: 150}

    def _staff_set(self, resource, **flags):
        for field, value in flags.items():
            response = self.client.post(
                marketplace_factories.ResourceFactory.get_url(resource, f"set_{field}"),
                {field: value},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        resource.refresh_from_db()

    def _run(self, path):
        with (
            mock.patch.object(
                tasks.evaluate_resource_against_policy,
                "delay",
                side_effect=tasks.evaluate_resource_against_policy,
            ),
            mock.patch.object(
                SlurmPeriodicUsagePolicy, "apply_policy_actions", return_value=True
            ),
            mock.patch.object(
                SlurmPeriodicUsagePolicy,
                "_get_current_period",
                return_value="2026-12",
            ),
        ):
            if path == "release":
                tasks.release_uncovered_slurm_resources(self.policy.uuid.hex)
            elif path == "period_sweep":
                tasks.reset_slurm_policies_on_period_boundary()
            else:
                tasks.evaluate_slurm_resource_policy(str(self.uncovered.uuid))

    @data(*PATHS)
    def test_staff_flags_stay(self, path):
        self._staff_set(self.uncovered, paused=True, downscaled=True)
        self._run(path)
        self._assert_flags(self.uncovered, True, True)

    @data(*PATHS)
    def test_staff_flags_stay_over_a_stale_policy_entry(self, path):
        # The policy paused the resource and lifted it again; its entries stay.
        changes = [(PAUSE, "paused", True), (DOWNSCALE, "downscaled", True)]
        resource_flags.save_flag_changes(self.uncovered, self.policy, changes)
        lifts = [(PAUSE, "paused", False), (DOWNSCALE, "downscaled", False)]
        resource_flags.save_flag_changes(self.uncovered, self.policy, lifts)
        self.uncovered.refresh_from_db()
        attribution = self.uncovered.attributes["_policy_attribution"]
        self.assertEqual(attribution["paused"]["policy_uuid"], self.policy.uuid.hex)

        self._staff_set(self.uncovered, paused=True, downscaled=True)
        self._run(path)
        self._assert_flags(self.uncovered, True, True)

    def test_after_staff_lift_a_policy_pause_writes_its_own_entry(self):
        self._staff_set(self.covered, paused=True, downscaled=True)
        self._staff_set(self.covered, paused=False, downscaled=False)
        self.assertEqual(self.covered.attributes["_policy_attribution"], {})

        with mock.patch.object(
            SlurmPeriodicUsagePolicy, "apply_policy_actions", return_value=True
        ):
            tasks.evaluate_resource_against_policy(
                str(self.covered.uuid), str(self.policy.uuid)
            )

        self._assert_flags(self.covered, True, True)
        attribution = self.covered.attributes["_policy_attribution"]
        for field in ("paused", "downscaled"):
            self.assertEqual(attribution[field]["policy_uuid"], self.policy.uuid.hex)
            self.assertNotIn("source", attribution[field])
