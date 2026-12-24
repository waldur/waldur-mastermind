from unittest import mock

from django.test import TestCase
from libcloud.common.types import LibcloudError

from waldur_aws.backend import AWSBackend, AWSBackendError
from waldur_core.structure.tests.factories import SshPublicKeyFactory

from . import factories, fixtures


class InstanceCreateTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.AWSFixture()
        self.instance = factories.InstanceFactory(
            service_settings=self.fixture.service_settings,
            project=self.fixture.project,
            region=self.fixture.region,
            backend_id="",
        )
        self.ssh_key = SshPublicKeyFactory(user=self.fixture.owner)

        self.manager = mock.Mock()
        self.manager.list_sizes.return_value = [
            mock.Mock(id=self.fixture.size.backend_id)
        ]
        self.manager.ex_describe_keypair.return_value = {"keyName": self.ssh_key.name}
        self.manager.create_node.return_value = mock.Mock(id="i-1234567890")

        patcher = mock.patch.object(AWSBackend, "_get_api", return_value=self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)

    def create_instance(self, **kwargs):
        AWSBackend(self.fixture.service_settings).create_instance(
            self.instance,
            backend_image_id=self.fixture.image.backend_id,
            backend_size_id=self.fixture.size.backend_id,
            **kwargs,
        )

    def test_backend_id_and_ssh_key_are_stored(self):
        self.create_instance(ssh_key_uuid=self.ssh_key.uuid.hex)

        self.instance.refresh_from_db()
        self.assertEqual(self.instance.backend_id, "i-1234567890")
        self.assertEqual(self.instance.key_name, self.ssh_key.name)
        self.assertEqual(self.instance.key_fingerprint, self.ssh_key.fingerprint_md5)
        self.assertEqual(
            self.manager.create_node.call_args.kwargs["ex_keyname"], self.ssh_key.name
        )

    def test_long_ssh_key_name_is_cut(self):
        ssh_key = SshPublicKeyFactory(user=self.fixture.owner, name="k" * 150)

        self.create_instance(ssh_key_uuid=ssh_key.uuid.hex)

        self.instance.refresh_from_db()
        self.assertEqual(self.instance.backend_id, "i-1234567890")
        self.assertEqual(self.instance.key_name, "k" * 50)
        self.assertEqual(self.instance.key_fingerprint, ssh_key.fingerprint_md5)

    def test_backend_id_is_stored_without_ssh_key(self):
        self.create_instance()

        self.instance.refresh_from_db()
        self.assertEqual(self.instance.backend_id, "i-1234567890")
        self.assertEqual(self.instance.key_name, "")
        self.assertEqual(self.instance.key_fingerprint, "")
        self.assertNotIn("ex_keyname", self.manager.create_node.call_args.kwargs)

    def test_machine_is_not_started_if_ssh_key_cannot_be_stored(self):
        with mock.patch.object(self.instance, "save", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.create_instance(ssh_key_uuid=self.ssh_key.uuid.hex)

        self.manager.create_node.assert_not_called()

    def test_backend_id_is_empty_if_machine_is_not_started(self):
        self.manager.create_node.side_effect = LibcloudError("Quota exceeded")

        with self.assertRaises(AWSBackendError):
            self.create_instance(ssh_key_uuid=self.ssh_key.uuid.hex)

        self.instance.refresh_from_db()
        self.assertEqual(self.instance.backend_id, "")
