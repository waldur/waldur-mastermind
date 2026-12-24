from unittest import mock

from ddt import data, ddt
from rest_framework import status, test

from waldur_aws.models import Instance
from waldur_core.structure.tests.factories import (
    ProjectFactory,
    ServiceSettingsFactory,
    SshPublicKeyFactory,
)

from . import factories, fixtures


@ddt
class InstanceCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.AWSFixture()
        self.url = factories.InstanceFactory.get_list_url()

    @mock.patch("waldur_aws.executors.InstanceCreateExecutor.execute")
    def test_instance_is_created(self, executor_mock):
        self.client.force_authenticate(self.fixture.owner)
        payload = self._get_valid_payload()

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        executor_mock.assert_called_once()

    @mock.patch("waldur_aws.executors.InstanceCreateExecutor.execute")
    def test_instance_is_created_with_ssh_key(self, executor_mock):
        ssh_key = SshPublicKeyFactory(user=self.fixture.owner)
        self.client.force_authenticate(self.fixture.owner)
        payload = self._get_valid_payload()
        payload["ssh_public_key"] = SshPublicKeyFactory.get_url(ssh_key)

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        instance = Instance.objects.get(uuid=response.data["uuid"])
        self.assertEqual(instance.key_name, ssh_key.name)
        self.assertEqual(instance.key_fingerprint, ssh_key.fingerprint_md5)

    @mock.patch("waldur_aws.executors.InstanceCreateExecutor.execute")
    def test_long_ssh_key_name_is_cut(self, executor_mock):
        ssh_key = SshPublicKeyFactory(user=self.fixture.owner, name="k" * 150)
        self.client.force_authenticate(self.fixture.owner)
        payload = self._get_valid_payload()
        payload["ssh_public_key"] = SshPublicKeyFactory.get_url(ssh_key)

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        instance = Instance.objects.get(uuid=response.data["uuid"])
        self.assertEqual(instance.key_name, "k" * 50)

    @data("member", "customer_support", "global_support")
    @mock.patch("waldur_aws.executors.InstanceCreateExecutor.execute")
    def test_who_only_sees_the_project_cannot_create_an_instance(
        self, user, executor_mock
    ):
        self.client.force_authenticate(getattr(self.fixture, user))

        response = self.client.post(self.url, self._get_valid_payload())

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        executor_mock.assert_not_called()

    def _get_valid_payload(self):
        return {
            "size": factories.SizeFactory.get_url(self.fixture.size),
            "image": factories.ImageFactory.get_url(self.fixture.image),
            "region": factories.RegionFactory.get_url(self.fixture.region),
            "service_settings": ServiceSettingsFactory.get_url(
                self.fixture.service_settings
            ),
            "project": ProjectFactory.get_url(self.fixture.project),
            "name": "aws-instance-name",
        }


class InstanceResizeTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.AWSFixture()

    @mock.patch("waldur_aws.executors.InstanceResizeExecutor.execute")
    def test_resize(self, executor):
        self.client.force_authenticate(self.fixture.owner)
        instance = self.fixture.instance
        instance.increase_backend_quotas_usage()
        size = factories.SizeFactory(
            cores=instance.cores + 2, ram=instance.ram + 1024, disk=instance.disk + 2048
        )
        size.regions.add(instance.region)

        payload = {
            "size": factories.SizeFactory.get_url(size),
        }

        response = self.client.post(
            factories.InstanceFactory.get_url(instance, "resize"), payload
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
