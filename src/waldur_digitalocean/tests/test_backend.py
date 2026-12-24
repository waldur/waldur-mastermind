from unittest import mock

import digitalocean
from django.test import TestCase

from waldur_core.structure.tests.factories import SshPublicKeyFactory
from waldur_digitalocean.backend import DigitalOceanBackend, NotFoundError

from . import factories, fixtures


class DropletCreateTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.DigitalOceanFixture()
        self.droplet = factories.DropletFactory(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            backend_id="",
        )
        self.ssh_key = SshPublicKeyFactory(user=self.fixture.owner)

        for name in ("Manager", "SSHKey"):
            patcher = mock.patch(f"digitalocean.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)

        patcher = mock.patch("digitalocean.Droplet")
        self.backend_droplet = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.backend_droplet.id = "1234567890"
        self.backend_droplet.action_ids = ["action-id"]

    def create_droplet(self, **kwargs):
        return DigitalOceanBackend(self.fixture.settings).create_droplet(
            self.droplet,
            backend_region_id=self.fixture.region.backend_id,
            backend_image_id=self.fixture.image.backend_id,
            backend_size_id=self.fixture.size.backend_id,
            **kwargs,
        )

    def test_long_ssh_key_name_is_cut(self):
        ssh_key = SshPublicKeyFactory(user=self.fixture.owner, name="k" * 150)

        action_id = self.create_droplet(ssh_key_uuid=ssh_key.uuid.hex)

        self.assertEqual(action_id, "action-id")
        self.droplet.refresh_from_db()
        self.assertEqual(self.droplet.backend_id, "1234567890")
        self.assertEqual(self.droplet.key_name, "k" * 50)
        self.assertEqual(self.droplet.key_fingerprint, ssh_key.fingerprint_md5)

    def test_droplet_is_not_started_if_ssh_key_cannot_be_stored(self):
        with mock.patch.object(self.droplet, "save", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.create_droplet(ssh_key_uuid=self.ssh_key.uuid.hex)

        self.backend_droplet.create.assert_not_called()

    def test_backend_id_is_stored_if_response_has_no_actions(self):
        self.backend_droplet.action_ids = []

        with self.assertRaises(IndexError):
            self.create_droplet()

        self.droplet.refresh_from_db()
        self.assertEqual(self.droplet.backend_id, "1234567890")

    def test_backend_id_is_empty_if_droplet_is_not_started(self):
        self.backend_droplet.create.side_effect = digitalocean.DataReadError(
            "The resource you were accessing could not be found."
        )

        with self.assertRaises(NotFoundError):
            self.create_droplet(ssh_key_uuid=self.ssh_key.uuid.hex)

        self.droplet.refresh_from_db()
        self.assertEqual(self.droplet.backend_id, "")
