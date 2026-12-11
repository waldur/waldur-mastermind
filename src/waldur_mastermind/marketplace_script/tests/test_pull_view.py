from unittest import mock

from django.core.cache import cache
from rest_framework import status, test

from waldur_core.configuration.testing import override_config

from . import fixtures

URL = "/api/marketplace-script-sync-resource/"


@mock.patch("waldur_mastermind.marketplace_script.views.tasks.pull_resource")
class PullThrottleTest(test.APITestCase):
    def setUp(self):
        cache.clear()
        self.fixture = fixtures.ScriptFixture()
        self.resource = self.fixture.resource
        self.client.force_authenticate(self.fixture.staff)

    def pull(self, resource=None):
        resource = resource or self.resource
        return self.client.post(URL, {"resource_uuid": resource.uuid.hex})

    def test_second_pull_within_the_interval_is_refused(self, pull_resource):
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        response = self.pull()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], "300")
        pull_resource.delay.assert_called_once_with(self.resource.id)

    def test_pull_that_was_not_queued_does_not_block_the_next(self, pull_resource):
        pull_resource.delay.side_effect = [ConnectionError("broker down"), None]
        with self.assertRaises(ConnectionError):
            self.pull()
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)

    def test_pull_is_accepted_again_after_the_interval(self, pull_resource):
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        # The interval has passed once the cache entry has expired.
        cache.delete(f"marketplace-script-pull:{self.resource.uuid.hex}")
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(pull_resource.delay.call_count, 2)

    def test_other_resources_are_not_affected(self, pull_resource):
        other = fixtures.ScriptFixture().resource
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(self.pull(other).status_code, status.HTTP_202_ACCEPTED)

    @override_config(SCRIPT_PULL_MIN_INTERVAL=0)
    def test_limit_can_be_turned_off(self, pull_resource):
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(self.pull().status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(pull_resource.delay.call_count, 2)
