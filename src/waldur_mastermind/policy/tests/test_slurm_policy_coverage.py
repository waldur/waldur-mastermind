"""Evaluation and the settings sync select the same resources for a policy.

Both go through ``SlurmPeriodicUsagePolicy.covered_resources``. They used to
decide separately: a policy not applied to all organisations that named no
group was skipped by evaluation for every resource, yet the sync still sent
its limits to all of the offering's resources.
"""

from unittest import mock

from ddt import data, ddt
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.models import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import tasks
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy
from waldur_mastermind.policy.tests.factories import SlurmPeriodicUsagePolicyFactory

NOBODY_WARNING = "This policy applies to no organization"


@ddt
class TestEvaluationAndSyncCoverTheSameResources(TestCase):
    def setUp(self):
        cache.clear()
        self.offering = marketplace_factories.OfferingFactory()
        self.group = structure_factories.OrganizationGroupFactory()
        self.second_group = structure_factories.OrganizationGroupFactory()
        self.other_group = structure_factories.OrganizationGroupFactory()

        # In the policy's group, in both of its groups, in a group the policy
        # does not name, and in no group at all.
        self.in_group = self._resource(self.group)
        self.in_both_groups = self._resource(self.group, self.second_group)
        self.in_other_group = self._resource(self.other_group)
        self.ungrouped = self._resource()
        self.all_resources = {
            self.in_group,
            self.in_both_groups,
            self.in_other_group,
            self.ungrouped,
        }

    def tearDown(self):
        cache.clear()

    def _resource(self, *groups):
        customer = structure_factories.CustomerFactory()
        customer.organization_groups.add(*groups)
        project = structure_factories.ProjectFactory(customer=customer)
        return marketplace_factories.ResourceFactory(
            offering=self.offering, project=project, state=ResourceStates.OK
        )

    def _policy(self, apply_to_all, *groups):
        policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering, apply_to_all=apply_to_all, actions=""
        )
        policy.organization_groups.add(*groups)
        return policy

    def _evaluated(self, policy):
        """The resources the usage-triggered evaluation queues for ``policy``."""
        with mock.patch.object(
            tasks.evaluate_resource_against_policy, "delay"
        ) as delay:
            for resource in self.all_resources:
                tasks.evaluate_slurm_resource_policy(str(resource.uuid))
        return {
            resource
            for resource in self.all_resources
            if mock.call(str(resource.uuid), str(policy.uuid)) in delay.call_args_list
        }

    def _synced(self):
        """The resources the periodic settings sync sends limits to."""
        sent = []
        with (
            mock.patch.object(
                tasks.utils, "offering_has_site_agent_queue", return_value=True
            ),
            mock.patch.object(
                SlurmPeriodicUsagePolicy, "calculate_slurm_settings", return_value={}
            ),
            mock.patch.object(
                SlurmPeriodicUsagePolicy,
                "apply_policy_actions",
                autospec=True,
                side_effect=lambda policy, resource: sent.append(resource) or True,
            ),
        ):
            tasks.sync_slurm_periodic_settings()
        self.assertEqual(len(sent), len(set(sent)), "a resource was sent twice")
        return set(sent)

    def _assert_covers(self, policy, expected):
        self.assertEqual(set(policy.covered_resources()), expected)
        self.assertEqual(self._evaluated(policy), expected)
        self.assertEqual(self._synced(), expected)

    def test_apply_to_all_covers_every_resource(self):
        self._assert_covers(self._policy(True), self.all_resources)

    def test_groups_cover_only_their_organizations(self):
        self._assert_covers(
            self._policy(False, self.group, self.second_group),
            {self.in_group, self.in_both_groups},
        )

    def test_policy_naming_no_group_covers_nobody(self):
        policy = self._policy(False)
        self.assertTrue(policy.applies_to_nobody())
        self._assert_covers(policy, set())

    @data(True, False)
    def test_policy_left_without_groups_covers_nobody(self, delete_group):
        """Deleting the last group, or removing it, leaves a policy covering nobody."""
        policy = self._policy(False, self.group)
        if delete_group:
            self.group.delete()
        else:
            policy.organization_groups.clear()
        self._assert_covers(policy, set())


class TestPolicyCoveringNobodyIsRefusedOrFlagged(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.offering = marketplace_factories.OfferingFactory(customer=self.customer)
        self.owner = structure_factories.UserFactory()
        self.customer.add_user(self.owner, CustomerRole.OWNER)
        self.group = structure_factories.OrganizationGroupFactory()

    def _payload(self, **overrides):
        payload = {
            "actions": "notify_organization_owners",
            "scope": marketplace_factories.OfferingFactory.get_url(self.offering),
            "limit_type": "GrpTRESMins",
            "component_limits_set": [],
        }
        payload.update(overrides)
        return payload

    def test_create_covering_nobody_is_refused(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            SlurmPeriodicUsagePolicyFactory.get_list_url(),
            self._payload(apply_to_all=False, organization_groups=[]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "Must either set apply_to_all=True or specify organization_groups.",
            str(response.data),
        )
        self.assertFalse(SlurmPeriodicUsagePolicy.objects.exists())

    def test_removing_the_last_group_is_refused(self):
        policy = SlurmPeriodicUsagePolicyFactory(
            scope=self.offering, apply_to_all=False
        )
        policy.organization_groups.set([self.group])
        self.client.force_authenticate(self.owner)
        response = self.client.patch(
            SlurmPeriodicUsagePolicyFactory.get_url(policy),
            {"organization_groups": []},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(list(policy.organization_groups.all()), [self.group])

    def _warnings(self, policy):
        self.client.force_authenticate(self.owner)
        response = self.client.get(SlurmPeriodicUsagePolicyFactory.get_url(policy))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data.get("warnings") or []

    def test_policy_left_without_groups_says_so(self):
        policy = SlurmPeriodicUsagePolicyFactory(
            scope=self.offering, apply_to_all=False
        )
        policy.organization_groups.set([self.group])
        self.assertFalse(
            any(NOBODY_WARNING in warning for warning in self._warnings(policy))
        )

        self.group.delete()

        self.assertTrue(
            any(NOBODY_WARNING in warning for warning in self._warnings(policy))
        )

    def test_listing_reads_the_groups_of_all_policies_at_once(self):
        """`applies_to_nobody` reads the prefetched groups, not a query per policy."""
        for _ in range(3):
            policy = SlurmPeriodicUsagePolicyFactory(
                scope=marketplace_factories.OfferingFactory(customer=self.customer),
                apply_to_all=False,
            )
            policy.organization_groups.set([self.group])
        groups_table = (
            SlurmPeriodicUsagePolicy.organization_groups.through._meta.db_table
        )
        self.client.force_authenticate(self.owner)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(SlurmPeriodicUsagePolicyFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)
        self.assertEqual(
            sum(groups_table in query["sql"] for query in queries.captured_queries), 1
        )

    def test_policy_applied_to_all_has_no_such_warning(self):
        policy = SlurmPeriodicUsagePolicyFactory(scope=self.offering, apply_to_all=True)
        self.assertFalse(
            any(NOBODY_WARNING in warning for warning in self._warnings(policy))
        )
