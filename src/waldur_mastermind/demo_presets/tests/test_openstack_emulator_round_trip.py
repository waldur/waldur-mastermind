"""openstack_cloud loaded into a real openstack-emulator, then pulled.

Skipped unless the run opts in with ``-m openstack_emulator`` (see this
package's conftest.py): it needs an emulator, which the "Test demo presets
against openstack-emulator" CI job runs as a service. Locally:

    openstack-emulator --port-offset 3000 &
    OPENSTACK_EMULATOR_KEYSTONE_URL=http://localhost:8000/v3 \\
    OPENSTACK_EMULATOR_STATUS_URL=http://localhost:13000 \\
    pytest --no-migrations -m openstack_emulator \\
        src/waldur_mastermind/demo_presets/tests/test_openstack_emulator_round_trip.py

Both of the preset's clouds go into the one emulator, as on a dev stack. The
pulls are the ones the periodic tasks run, so anything the emulator holds
differently from the preset shows up as a changed, erred or deleted record.
"""

import os
from unittest import mock

import pytest
from rest_framework import test

from waldur_core.core.enums import CoreStates
from waldur_core.structure.models import ServiceSettings
from waldur_mastermind.demo_presets import openstack_emulators
from waldur_mastermind.demo_presets.manifest import DemoPresetManager
from waldur_openstack import models
from waldur_openstack.backend import OpenStackBackend

pytestmark = pytest.mark.openstack_emulator

EMULATOR = {
    "keystone_url": os.environ.get(
        "OPENSTACK_EMULATOR_KEYSTONE_URL", "http://openstack-emulator:5000/v3"
    ),
    "status_url": os.environ.get(
        "OPENSTACK_EMULATOR_STATUS_URL", "http://openstack-emulator:10000"
    ),
    "username": "admin",
    "password": os.environ.get("OPENSTACK_EMULATOR_PASSWORD", "s4l4dus"),
    "domain": "Default",
    "project": "admin",
}


def _snapshot():
    return {
        "tenants": set(models.Tenant.objects.values_list("backend_id", flat=True)),
        "instances": set(models.Instance.objects.values_list("backend_id", flat=True)),
        "volumes": set(models.Volume.objects.values_list("backend_id", flat=True)),
        "networks": set(
            models.Network.objects.filter(tenant__isnull=False).values_list(
                "backend_id", flat=True
            )
        ),
        "subnets": set(models.SubNet.objects.values_list("backend_id", flat=True)),
        "security_groups": set(
            models.SecurityGroup.objects.values_list("backend_id", flat=True)
        ),
        "ports": set(models.Port.objects.values_list("backend_id", flat=True)),
        "floating_ips": set(
            models.FloatingIP.objects.values_list("backend_id", flat=True)
        ),
        "flavors": set(models.Flavor.objects.values_list("backend_id", flat=True)),
        "images": set(models.Image.objects.values_list("backend_id", flat=True)),
    }


class RoundTripTest(test.APITestCase):
    def setUp(self):
        with mock.patch.object(openstack_emulators, "queue_pulls"):
            result = DemoPresetManager.load_preset(
                "openstack_cloud",
                cleanup_first=True,
                dry_run=False,
                skip_users=False,
                skip_roles=False,
                openstack_emulators={"alpha": EMULATOR, "beta": EMULATOR},
            )
        assert result["success"], result["message"] + result["output"]
        self.before = _snapshot()
        self.sizes = {
            i.backend_id: (i.flavor_name, i.cores, i.ram)
            for i in models.Instance.objects.all()
        }

        clouds = ServiceSettings.objects.filter(backend_url=EMULATOR["keystone_url"])
        assert clouds.count() == 2
        for cloud in clouds:
            OpenStackBackend(cloud).pull_service_properties()
        for tenant in models.Tenant.objects.all():
            backend = OpenStackBackend(tenant.service_settings)
            backend.pull_tenant(tenant)
            for pull in (
                backend.pull_tenant_flavors,
                backend.pull_tenant_images,
                backend.pull_tenant_volume_types,
                backend.pull_tenant_security_groups,
                backend.pull_tenant_floating_ips,
                backend.pull_tenant_networks,
                backend.pull_tenant_subnets,
                backend.pull_tenant_ports,
                backend.pull_tenant_volumes,
                backend.pull_tenant_instances,
            ):
                pull(tenant)
        self.after = _snapshot()

    def test_nothing_the_preset_holds_is_lost(self):
        for kind, before in self.before.items():
            with self.subTest(kind=kind):
                self.assertEqual(before - self.after[kind], set())

    def test_nothing_is_erred(self):
        erred = [
            f"{model.__name__} {name}"
            for model in (models.Tenant, models.Instance, models.Volume)
            for name in model.objects.filter(state=CoreStates.ERRED).values_list(
                "name", flat=True
            )
        ]
        self.assertEqual(erred, [])

    def test_instances_keep_their_flavor_and_size(self):
        for instance in models.Instance.objects.all():
            with self.subTest(instance=instance.name):
                self.assertEqual(
                    (instance.flavor_name, instance.cores, instance.ram),
                    self.sizes[instance.backend_id],
                )
                self.assertGreater(instance.disk, 0)

    def test_tenants_live_in_their_own_cloud(self):
        standby = models.Tenant.objects.get(backend_id="tenant-standby-001")
        web = models.Tenant.objects.get(backend_id="tenant-web-prod-001")

        self.assertNotEqual(standby.service_settings, web.service_settings)
        self.assertEqual(standby.service_settings.backend_url, EMULATOR["keystone_url"])
