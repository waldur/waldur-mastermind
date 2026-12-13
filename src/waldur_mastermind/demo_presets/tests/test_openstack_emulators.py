"""Demo presets whose OpenStack clouds load into openstack-emulators.

The emulator is never contacted here: ``requests.post`` is replaced. What
the emulator does with the converted preset is checked by the round-trip CI
job against a real emulator (``test_openstack_emulator_round_trip.py``).
"""

import copy
import json
from io import StringIO
from unittest import mock

import requests
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework import test

from waldur_core.core.enums import CoreStates
from waldur_core.structure.models import Customer, ServiceSettings
from waldur_mastermind.demo_presets import openstack_consistency, openstack_emulators
from waldur_mastermind.demo_presets.manifest import DemoPresetManager
from waldur_openstack.models import Tenant

ALPHA = {
    "keystone_url": "http://openstack-alpha:5000/v3",
    "status_url": "http://openstack-alpha:10000",
    "username": "admin",
    "password": "secret-alpha",
    "domain": "Default",
    "project": "admin",
}
BETA = {
    **ALPHA,
    "keystone_url": "http://openstack-beta:5000/v3",
    "status_url": "http://openstack-beta:10000",
    "password": "secret-beta",
}
EMULATORS = {"alpha": ALPHA, "beta": BETA}


def preset(name="openstack_cloud"):
    return copy.deepcopy(DemoPresetManager.load_preset_data(name))


def _response(status, headers=None, body=None):
    response = mock.Mock(
        status_code=status, headers=headers or {}, text=json.dumps(body or {})
    )
    response.json.return_value = body or {}
    return response


class FakeEmulators:
    """Answers the token and inline-load requests, recording the loads."""

    def __init__(self, fail_on=None):
        self.loads = {}
        self.fail_on = fail_on

    def __call__(self, url, json=None, headers=None, timeout=None):
        name = "alpha" if "alpha" in url else "beta"
        if url.endswith("/auth/tokens"):
            return _response(201, {"X-Subject-Token": f"token-{name}"})
        if self.fail_on == name:
            return _response(
                400, body={"error": {"message": {"errors": ["Port 'x': refused"]}}}
            )
        assert headers == {"X-Auth-Token": f"token-{name}"}
        self.loads[name] = json
        return _response(200, body={"message": "loaded"})


class ConsistencyTest(TestCase):
    def test_every_built_in_preset_describes_a_possible_cloud(self):
        for name in sorted(p.name for p in DemoPresetManager.list_presets()):
            data = DemoPresetManager.load_preset_data(name) or {}
            if not any(data.get(k) for k in openstack_consistency.OPENSTACK_KEYS):
                continue
            with self.subTest(preset=name):
                self.assertEqual(openstack_consistency.problems(data), [])

    def _broken(self, change):
        data = preset()
        change(data)
        return openstack_consistency.problems(data)

    def test_instance_without_a_system_volume(self):
        def drop(data):
            data["openstack_volumes"] = [
                v
                for v in data["openstack_volumes"]
                if v["name"] != "web-frontend-01-system"
            ]

        self.assertIn(
            "instance web-frontend-01: no bootable system volume", self._broken(drop)
        )

    def test_fixed_ip_outside_its_subnet(self):
        def move(data):
            data["openstack_ports"][0]["fixed_ips"][0]["ip_address"] = "10.99.0.5"

        self.assertTrue(any("is outside" in p for p in self._broken(move)))

    def test_flavor_size_disagrees(self):
        def grow(data):
            data["openstack_instances"][0]["cores"] = 99

        self.assertTrue(any("99 cores" in p for p in self._broken(grow)))

    def test_quota_usage_disagrees(self):
        def bump(data):
            data["openstack_tenants"][0]["quotas"][0]["usage"] += 1

        self.assertTrue(any("usage" in p for p in self._broken(bump)))

    def test_resource_backend_id_disagrees(self):
        def rename(data):
            data["resources"][0]["backend_id"] = "elsewhere"

        self.assertTrue(any("is not its scope's" in p for p in self._broken(rename)))

    def test_security_group_of_another_tenant(self):
        def swap(data):
            other = next(
                g
                for g in data["openstack_security_groups"]
                if g["tenant_uuid"] != data["openstack_instances"][0]["tenant_uuid"]
            )
            data["openstack_instances"][0]["security_group_uuids"] = [other["uuid"]]

        self.assertTrue(any("in another tenant" in p for p in self._broken(swap)))


class ConversionTest(TestCase):
    def setUp(self):
        self.data = preset()
        self.clouds = openstack_emulators.clouds(self.data)

    def _ids(self, key, settings_name):
        settings_uuids = {r["uuid"] for r in self.clouds[settings_name]}
        tenants = {
            t["uuid"]
            for t in self.data["openstack_tenants"]
            if t["service_settings_uuid"] in settings_uuids
        }
        return {
            r["backend_id"] for r in self.data[key] if r.get("tenant_uuid") in tenants
        }

    def test_the_preset_has_two_clouds(self):
        self.assertEqual(sorted(self.clouds), ["alpha", "beta"])

    def test_each_emulator_gets_its_own_cloud_under_the_preset_ids(self):
        for name in ("alpha", "beta"):
            with self.subTest(emulator=name):
                converted = openstack_emulators.emulator_preset(
                    self.data, self.clouds[name], name
                )
                neutron, nova, cinder = (
                    converted["neutron"],
                    converted["nova"],
                    converted["cinder"],
                )
                self.assertEqual(
                    {s["id"] for s in nova["servers"]},
                    self._ids("openstack_instances", name),
                )
                self.assertEqual(
                    {v["id"] for v in cinder["volumes"]},
                    self._ids("openstack_volumes", name),
                )
                self.assertEqual(
                    {p["id"] for p in neutron["ports"]},
                    self._ids("openstack_ports", name),
                )
                self.assertEqual(
                    {f["id"] for f in neutron["floating_ips"]},
                    self._ids("openstack_floating_ips", name),
                )
                self.assertEqual(
                    {g["id"] for g in neutron["security_groups"]},
                    self._ids("openstack_security_groups", name),
                )

    def test_servers_boot_from_their_system_volume_on_their_ports(self):
        converted = openstack_emulators.emulator_preset(
            self.data, self.clouds["alpha"], "alpha"
        )
        server = next(
            s for s in converted["nova"]["servers"] if s["id"] == "instance-web-fe-001"
        )
        volumes = {v["id"]: v for v in converted["cinder"]["volumes"]}

        self.assertEqual(server["boot_volume"], "vol-web-fe-sys-001")
        self.assertNotIn("image", server)
        self.assertEqual(server["ports"], ["port-instance-web-fe-001"])
        self.assertEqual(server["flavor"], "flavor-medium-001")
        self.assertNotIn("attach_to", volumes["vol-web-fe-sys-001"])
        self.assertEqual(
            volumes["vol-web-be-data-001"]["attach_to"], "instance-web-be-001"
        )

    def test_tenants_become_projects_with_their_user_and_quotas(self):
        converted = openstack_emulators.emulator_preset(
            self.data, self.clouds["beta"], "beta"
        )
        [project] = converted["keystone"]["projects"]

        self.assertEqual(project["id"], "tenant-standby-001")
        self.assertEqual(project["users"][0]["name"], "standby-user")
        self.assertEqual(project["quotas"]["cores"], 4)
        self.assertEqual(project["quotas"]["gigabytes"], 50)

    def test_the_external_network_holds_the_floating_ips(self):
        converted = openstack_emulators.emulator_preset(
            self.data, self.clouds["beta"], "beta"
        )
        external = [n for n in converted["neutron"]["networks"] if n.get("external")]

        self.assertEqual([n["id"] for n in external], ["net-external-beta-001"])
        self.assertEqual(external[0]["subnets"][0]["cidr"], "198.51.100.0/24")

    def test_an_emulator_no_cloud_names_gets_an_empty_preset(self):
        converted = openstack_emulators.emulator_preset(self.data, [], "gamma")

        self.assertEqual(converted["keystone"]["projects"], [])
        self.assertEqual(converted["nova"]["servers"], [])


class SeedTest(TestCase):
    def test_every_mapped_emulator_is_reset_and_loaded(self):
        fake = FakeEmulators()
        output = StringIO()
        with mock.patch.object(requests, "post", side_effect=fake):
            openstack_emulators.seed(preset(), EMULATORS, "openstack_cloud", output)

        self.assertEqual(sorted(fake.loads), ["alpha", "beta"])
        self.assertTrue(all(load["reset"] for load in fake.loads.values()))
        self.assertEqual(
            [p["id"] for p in fake.loads["beta"]["config"]["keystone"]["projects"]],
            ["tenant-standby-001"],
        )
        self.assertIn("Emulator alpha reset", output.getvalue())

    def test_a_preset_without_clouds_still_resets_the_emulators(self):
        fake = FakeEmulators()
        with mock.patch.object(requests, "post", side_effect=fake):
            openstack_emulators.seed({}, EMULATORS, "empty", StringIO())

        self.assertEqual(sorted(fake.loads), ["alpha", "beta"])
        self.assertEqual(fake.loads["alpha"]["config"]["nova"]["servers"], [])

    def test_an_unmapped_emulator_is_refused(self):
        with self.assertRaisesRegex(openstack_emulators.EmulatorError, "beta"):
            openstack_emulators.seed(
                preset(), {"alpha": ALPHA}, "openstack_cloud", StringIO()
            )

    def test_a_rejected_row_names_the_emulator(self):
        with mock.patch.object(
            requests, "post", side_effect=FakeEmulators(fail_on="beta")
        ):
            with self.assertRaisesRegex(
                openstack_emulators.EmulatorError, "beta.*refused"
            ):
                openstack_emulators.seed(
                    preset(), EMULATORS, "openstack_cloud", StringIO()
                )

    def test_an_unreachable_emulator_names_it(self):
        with mock.patch.object(
            requests, "post", side_effect=requests.ConnectionError("refused")
        ):
            with self.assertRaisesRegex(
                openstack_emulators.EmulatorError, "cannot be reached"
            ):
                openstack_emulators.seed(
                    preset(), EMULATORS, "openstack_cloud", StringIO()
                )


class PointAtEmulatorsTest(TestCase):
    def test_connections_point_at_their_emulators(self):
        rows = openstack_emulators.point_at_emulators(preset(), EMULATORS)[
            "openstack_service_settings"
        ]
        by_name = {r["emulator"]: r for r in rows}

        self.assertEqual(by_name["alpha"]["backend_url"], ALPHA["keystone_url"])
        self.assertEqual(by_name["beta"]["backend_url"], BETA["keystone_url"])
        self.assertEqual(by_name["beta"]["password"], "secret-beta")
        self.assertEqual(by_name["alpha"]["options"]["tenant_name"], "admin")

    def test_a_preset_without_clouds_is_untouched(self):
        data = preset("research_institution")
        data["openstack_service_settings"][0].pop("emulator")

        self.assertIs(openstack_emulators.point_at_emulators(data, EMULATORS), data)


class LoadTest(test.APITestCase):
    def _load(self, **kwargs):
        return DemoPresetManager.load_preset(
            "openstack_cloud",
            cleanup_first=True,
            dry_run=False,
            skip_users=False,
            skip_roles=False,
            **kwargs,
        )

    def test_a_load_seeds_the_emulators_and_points_the_clouds_at_them(self):
        fake = FakeEmulators()
        with (
            mock.patch.object(requests, "post", side_effect=fake),
            mock.patch.object(openstack_emulators, "queue_pulls") as pulls,
        ):
            result = self._load(openstack_emulators=EMULATORS)

        self.assertTrue(result["success"], result["message"])
        self.assertEqual(sorted(fake.loads), ["alpha", "beta"])
        urls = set(
            ServiceSettings.objects.filter(type="OpenStack").values_list(
                "backend_url", flat=True
            )
        )
        self.assertEqual(urls, {ALPHA["keystone_url"], BETA["keystone_url"]})
        self.assertEqual(
            Tenant.objects.get(
                backend_id="tenant-standby-001"
            ).service_settings.backend_url,
            BETA["keystone_url"],
        )
        pulls.assert_called_once()

    def test_the_deployment_setting_is_used_when_no_mapping_is_given(self):
        fake = FakeEmulators()
        with (
            override_settings(
                WALDUR_CORE={
                    **settings.WALDUR_CORE,
                    "DEMO_PRESETS_OPENSTACK_EMULATORS": EMULATORS,
                }
            ),
            mock.patch.object(requests, "post", side_effect=fake),
            mock.patch.object(openstack_emulators, "queue_pulls"),
        ):
            result = self._load()

        self.assertTrue(result["success"], result["message"])
        self.assertEqual(sorted(fake.loads), ["alpha", "beta"])

    def test_a_failed_emulator_leaves_the_database_as_it_was(self):
        Customer.objects.create(name="Kept")
        with mock.patch.object(
            requests, "post", side_effect=FakeEmulators(fail_on="alpha")
        ):
            result = self._load(openstack_emulators=EMULATORS)

        self.assertFalse(result["success"])
        self.assertIn("alpha", result["message"])
        self.assertTrue(Customer.objects.filter(name="Kept").exists())

    def test_without_emulators_nothing_is_contacted(self):
        with mock.patch.object(requests, "post") as post:
            result = self._load()

        self.assertTrue(result["success"], result["message"])
        post.assert_not_called()
        self.assertTrue(
            ServiceSettings.objects.filter(
                backend_url__contains="cloud.demo.waldur.com"
            ).exists()
        )

    def test_a_dry_run_contacts_no_emulator(self):
        with mock.patch.object(requests, "post") as post:
            DemoPresetManager.load_preset(
                "openstack_cloud", dry_run=True, openstack_emulators=EMULATORS
            )

        post.assert_not_called()


class CommandTest(TestCase):
    def test_the_mapping_must_be_json(self):
        with self.assertRaisesRegex(CommandError, "not JSON"):
            call_command(
                "demo_presets",
                "load",
                "openstack_cloud",
                "-y",
                openstack_emulators="{nope",
            )

    def test_the_mapping_reaches_the_load(self):
        with mock.patch.object(
            DemoPresetManager,
            "load_preset",
            return_value={"success": True, "message": "ok", "output": ""},
        ) as load:
            call_command(
                "demo_presets",
                "load",
                "openstack_cloud",
                "-y",
                openstack_emulators=json.dumps(EMULATORS),
                stdout=StringIO(),
            )

        self.assertEqual(load.call_args.kwargs["openstack_emulators"], EMULATORS)


class SharedEmulatorTest(TestCase):
    def test_names_on_one_emulator_share_one_reset_and_load(self):
        posts = []

        def post(url, json=None, headers=None, timeout=None):
            posts.append((url, json))
            if url.endswith("/auth/tokens"):
                return _response(201, {"X-Subject-Token": "token"})
            return _response(200, body={"message": "loaded"})

        shared = {"alpha": ALPHA, "beta": {**ALPHA}}
        with mock.patch.object(requests, "post", side_effect=post):
            openstack_emulators.seed(preset(), shared, "openstack_cloud", StringIO())

        loads = [body for url, body in posts if url.endswith("/load/inline")]
        self.assertEqual(len(loads), 1)
        projects = {p["id"] for p in loads[0]["config"]["keystone"]["projects"]}
        self.assertIn("tenant-web-prod-001", projects)
        self.assertIn("tenant-standby-001", projects)


class QueuePullsTest(test.APITestCase):
    def test_each_cloud_and_its_tenants_are_pulled(self):
        with (
            mock.patch.object(requests, "post", side_effect=FakeEmulators()),
            mock.patch(
                "waldur_core.structure.executors.ServiceSettingsPullExecutor.execute"
            ) as settings_pull,
            mock.patch(
                "waldur_openstack.executors.TenantPullExecutor.execute"
            ) as tenant_pull,
        ):
            result = DemoPresetManager.load_preset(
                "openstack_cloud",
                cleanup_first=True,
                dry_run=False,
                skip_users=False,
                skip_roles=False,
                openstack_emulators=EMULATORS,
            )

        self.assertTrue(result["success"], result["message"])
        self.assertEqual(
            {call.args[0].backend_url for call in settings_pull.call_args_list},
            {ALPHA["keystone_url"], BETA["keystone_url"]},
        )
        self.assertEqual(
            {call.args[0].backend_id for call in tenant_pull.call_args_list},
            set(Tenant.objects.values_list("backend_id", flat=True)),
        )
        self.assertIn("Queued pulls of 2 cloud(s) and 4 tenant(s)", result["output"])

    def test_clouds_imported_as_updating_can_be_pulled(self):
        # Preset exports carry the cloud's state at export time, and the
        # importer defaults to UPDATING; the pull's schedule_updating() only
        # starts from OK or ERRED.
        with (
            mock.patch.object(requests, "post", side_effect=FakeEmulators()),
            mock.patch("waldur_core.core.executors.transaction.on_commit"),
        ):
            result = DemoPresetManager.load_preset(
                "openstack_cloud",
                cleanup_first=True,
                dry_run=False,
                skip_users=False,
                skip_roles=False,
                openstack_emulators=EMULATORS,
            )

        self.assertTrue(result["success"], result["message"])
        self.assertEqual(
            set(
                ServiceSettings.objects.filter(
                    backend_url__in=[ALPHA["keystone_url"], BETA["keystone_url"]]
                ).values_list("state", flat=True)
            ),
            {CoreStates.UPDATE_SCHEDULED},
        )
