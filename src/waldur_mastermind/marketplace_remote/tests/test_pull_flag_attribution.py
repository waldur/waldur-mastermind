"""A pull mirrors a remote resource's attributes, not who holds the flags here.

``attributes._policy_attribution`` records who paused, downscaled or restricted
the resource in this Waldur. The remote keeps a record of its own under the same
key, about its own flags.
"""

from unittest import mock

from django.core.cache import cache
from rest_framework import test

from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import REMOTE_OFFERING, ResourceStates
from waldur_mastermind.marketplace.resources.flag_attribution import ATTRIBUTION_KEY
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_remote import tasks
from waldur_mastermind.policy import policy_actions
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy
from waldur_mastermind.policy.tests import factories as policy_factories

STAFF = {"paused": {"source": "staff", "timestamp": "2026-01-15T00:00:00+00:00"}}
# Names a cost policy that does not exist, so any cost policy's reset may lift it.
REMOTE = {
    "paused": {
        "policy_class": "ProjectEstimatedCostPolicy",
        "policy_uuid": "1" * 32,
        "action": "request_pausing",
    }
}


class PullFlagAttributionTest(test.APITestCase):
    def setUp(self):
        cache.clear()
        self.resource = factories.ResourceFactory(
            offering=factories.OfferingFactory(
                type=REMOTE_OFFERING, plugin_options={"supports_pausing": True}
            ),
            state=ResourceStates.OK,
            backend_id="remote-uuid",
            effective_id="remote-backend",
        )

    def store(self, attribution, paused=True):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused=paused, attributes={"size": 1, ATTRIBUTION_KEY: attribution}
        )
        self.resource.refresh_from_db()

    def pull(self, **attributes):
        remote = mock.Mock(backend_id="remote-backend")
        remote.to_dict.return_value = {"attributes": attributes}
        remote.state.value = "OK"
        with (
            mock.patch.object(tasks, "get_client_for_offering"),
            mock.patch.object(tasks.utils, "import_resource_orders"),
            mock.patch(
                "waldur_api_client.api.marketplace_resources."
                "marketplace_resources_retrieve.sync",
                return_value=remote,
            ),
        ):
            tasks.ResourcePullTask().pull(self.resource)

    def assert_attributes(self, expected):
        self.assertEqual(self.resource.attributes, expected)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.attributes, expected)

    def test_keeps_the_local_record_and_mirrors_the_rest(self):
        for reported in (
            {},
            {ATTRIBUTION_KEY: REMOTE},
            {ATTRIBUTION_KEY: "not an object"},
            {ATTRIBUTION_KEY: None},
        ):
            with self.subTest(reported=reported):
                self.store(STAFF)
                self.pull(colour="red", **reported)
                self.assert_attributes({"colour": "red", ATTRIBUTION_KEY: STAFF})

    def test_does_not_store_the_remotes_record(self):
        self.pull(size=2, **{ATTRIBUTION_KEY: REMOTE})
        self.assert_attributes({"size": 2})

    def test_writes_nothing_when_only_the_record_differs(self):
        self.store(STAFF)
        with mock.patch.object(models.Resource, "save") as save:
            self.pull(size=1, **{ATTRIBUTION_KEY: REMOTE})
        save.assert_not_called()

    def test_keeps_a_record_made_after_the_resource_was_loaded(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused=True, attributes={ATTRIBUTION_KEY: STAFF}
        )
        self.pull(size=2)
        self.assert_attributes({"size": 2, ATTRIBUTION_KEY: STAFF})

    def assert_paused(self, expected):
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.paused, expected)

    def test_a_slurm_policy_that_does_not_cover_it_leaves_a_staff_pause(self):
        policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.resource.offering,
            apply_to_all=False,
            actions="request_slurm_resource_pausing",
            grace_ratio=0.2,
        )
        self.store(STAFF)
        self.pull(size=1)
        with mock.patch.object(
            SlurmPeriodicUsagePolicy, "get_resource_usage_percentage", return_value=10
        ):
            policy_actions.request_slurm_resource_pausing(policy)
        self.assert_paused(True)

    def cost_policy(self):
        policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.resource.project, actions="request_pausing"
        )
        type(policy).objects.filter(pk=policy.pk).update(has_fired=True)
        policy.refresh_from_db()
        return policy

    def test_deleting_a_cost_policy_leaves_a_staff_pause(self):
        policy = self.cost_policy()
        self.store(STAFF)
        self.pull(size=1, **{ATTRIBUTION_KEY: REMOTE})
        policy.delete()
        self.assert_paused(True)

    def test_deleting_a_cost_policy_lifts_its_own_pause(self):
        policy = self.cost_policy()
        self.store({"paused": {**REMOTE["paused"], "policy_uuid": policy.uuid.hex}})
        self.pull(size=1)
        policy.delete()
        self.assert_paused(False)
