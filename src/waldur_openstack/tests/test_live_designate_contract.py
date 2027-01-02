"""Contract tests for the Designate integration against a live cloud.

Opt-in, with the same environment as ``test_live_openstack_contract``::

    export WALDUR_LIVE_OS_AUTH_URL=http://<keystone>:5000
    export WALDUR_LIVE_OS_USERNAME=admin
    export WALDUR_LIVE_OS_PASSWORD=...
    export WALDUR_LIVE_OS_PROJECT_NAME=admin
    export WALDUR_LIVE_OS_PROJECT_ID=<that project's id>

The cloud needs Designate in its catalog and Neutron's ``dns-integration``
extension; the openstack-emulator has both. Zones are named per run and
deleted afterwards.
"""

import os
import unittest
import uuid

from django.test import TransactionTestCase

from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_openstack import models
from waldur_openstack.backend import OpenStackBackend
from waldur_openstack.designate import get_designate_client
from waldur_openstack.exceptions import OpenStackBackendError
from waldur_openstack.session import get_keystone_client, get_neutron_client

from . import factories

LIVE_ENV = (
    "WALDUR_LIVE_OS_AUTH_URL",
    "WALDUR_LIVE_OS_USERNAME",
    "WALDUR_LIVE_OS_PASSWORD",
    "WALDUR_LIVE_OS_PROJECT_NAME",
    "WALDUR_LIVE_OS_PROJECT_ID",
)


@unittest.skipUnless(
    all(os.environ.get(name) for name in LIVE_ENV),
    "live OpenStack credentials not configured; set %s" % ", ".join(LIVE_ENV),
)
class LiveDesignateTest(TransactionTestCase):
    def setUp(self):
        super().setUp()
        cfg = {name: os.environ[name] for name in LIVE_ENV}
        self.service_settings = factories.SettingsFactory(
            backend_url=cfg["WALDUR_LIVE_OS_AUTH_URL"],
            username=cfg["WALDUR_LIVE_OS_USERNAME"],
            password=cfg["WALDUR_LIVE_OS_PASSWORD"],
            options={"tenant_name": cfg["WALDUR_LIVE_OS_PROJECT_NAME"]},
            shared=True,
            state=CoreStates.OK,
        )
        self.tenant = factories.TenantFactory(
            service_settings=self.service_settings,
            backend_id=cfg["WALDUR_LIVE_OS_PROJECT_ID"],
            user_username=cfg["WALDUR_LIVE_OS_USERNAME"],
            user_password=cfg["WALDUR_LIVE_OS_PASSWORD"],
        )
        self.backend = OpenStackBackend(self.service_settings)
        self.designate = get_designate_client(self.tenant)
        if not self.designate.is_available():
            self.skipTest("Designate is not in the cloud's catalog")
        self.zone_name = f"wal-{uuid.uuid4().hex[:8]}.example."
        self.addCleanup(self.drop_zones)

    def drop_zones(self):
        for zone in get_designate_client(self.tenant).list_zones():
            if zone.name.endswith(self.zone_name):
                get_designate_client(self.tenant).dns.delete_zone(
                    zone.id, ignore_missing=True
                )

    def make_zone(self) -> models.DnsZone:
        zone = factories.DnsZoneFactory(
            tenant=self.tenant,
            name=self.zone_name,
            backend_id="",
            backend_status="",
            serial=None,
            state=CoreStates.CREATING,
        )
        self.backend.create_dns_zone(zone)
        zone.refresh_from_db()
        return zone

    def test_zone_and_recordset_lifecycle(self):
        zone = self.make_zone()
        self.assertTrue(zone.backend_id)
        self.assertEqual(zone.backend_status, "ACTIVE")
        # Designate's SOA and NS come along with the zone.
        self.assertEqual(
            sorted(zone.recordsets.values_list("record_type", flat=True)),
            ["NS", "SOA"],
        )
        self.assertTrue(all(rs.is_managed for rs in zone.recordsets.all()))

        zone.ttl = 600
        self.backend.update_dns_zone(zone)
        zone.refresh_from_db()
        self.assertEqual(zone.ttl, 600)

        recordset = factories.DnsRecordSetFactory(
            zone=zone,
            name=f"www.{self.zone_name}",
            records=["192.0.2.10"],
            ttl=300,
            backend_id="",
            state=CoreStates.CREATING,
        )
        self.backend.create_dns_recordset(recordset)
        recordset.refresh_from_db()
        self.assertTrue(recordset.backend_id)
        self.assertEqual(recordset.backend_status, "ACTIVE")

        recordset.records = ["192.0.2.11", "192.0.2.12"]
        self.backend.update_dns_recordset(recordset)
        backend_recordset = self.designate.dns.get_recordset(
            recordset.backend_id, zone.backend_id
        )
        self.assertEqual(sorted(backend_recordset.records), recordset.records)

        self.backend.delete_dns_recordset(recordset)
        self.assertNotIn(
            recordset.backend_id,
            [rs.id for rs in self.designate.dns.recordsets(zone.backend_id)],
        )

        self.backend.delete_dns_zone(zone)
        self.assertNotIn(zone.backend_id, [z.id for z in self.designate.list_zones()])

    def test_pull_imports_zone_created_outside_waldur(self):
        backend_zone = self.designate.dns.create_zone(
            name=self.zone_name, email="hostmaster@example.org"
        )
        self.designate.dns.create_recordset(
            backend_zone.id,
            name=f"api.{self.zone_name}",
            type="A",
            records=["192.0.2.20"],
        )

        self.backend.pull_tenant_dns_zones(self.tenant)

        zone = self.tenant.dns_zones.get(backend_id=backend_zone.id)
        self.assertEqual(zone.name, self.zone_name)
        self.assertEqual(zone.state, CoreStates.OK)
        api = zone.recordsets.get(record_type="A")
        self.assertEqual(api.records, ["192.0.2.20"])

        self.designate.dns.delete_zone(backend_zone.id)
        self.backend.pull_tenant_dns_zones(self.tenant)
        self.assertFalse(self.tenant.dns_zones.filter(pk=zone.pk).exists())

    def test_floating_ip_is_published_in_zone(self):
        zone = self.make_zone()
        neutron = get_neutron_client(self.backend.admin_session)
        external = neutron.list_networks(**{"router:external": True})["networks"]
        if not external:
            self.skipTest("the cloud has no external network")
        floating_ip = factories.FloatingIPFactory(
            tenant=self.tenant,
            service_settings=self.service_settings,
            project=self.tenant.project,
            backend_id="",
            address=None,
            backend_network_id=external[0]["id"],
            dns_name="app1",
            dns_domain=self.zone_name,
        )
        self.backend.create_floating_ip(floating_ip)
        self.addCleanup(
            lambda: (
                neutron.delete_floatingip(floating_ip.backend_id)
                if floating_ip.backend_id
                else None
            )
        )
        floating_ip.refresh_from_db()

        self.backend.pull_dns_zone(zone)
        published = zone.recordsets.get(name=f"app1.{self.zone_name}")
        self.assertEqual(published.records, [floating_ip.address])

    def test_tenant_cleanup_deletes_zones(self):
        zone = self.make_zone()
        self.backend.delete_tenant_dns_zones(self.tenant)
        self.assertNotIn(zone.backend_id, [z.id for z in self.designate.list_zones()])

    def test_shared_zone_takes_records_from_the_target_tenant(self):
        keystone = get_keystone_client(self.backend.admin_session)
        target_project = keystone.projects.create(
            name=f"wal-dns-target-{uuid.uuid4().hex[:8]}", domain="default"
        )
        self.addCleanup(keystone.projects.delete, target_project.id)
        admin_user = keystone.users.find(name=os.environ["WALDUR_LIVE_OS_USERNAME"])
        admin_role = keystone.roles.find(name="admin")
        keystone.roles.grant(admin_role, user=admin_user, project=target_project)
        target_tenant = factories.TenantFactory(
            service_settings=self.service_settings,
            backend_id=target_project.id,
            user_username=os.environ["WALDUR_LIVE_OS_USERNAME"],
            user_password=os.environ["WALDUR_LIVE_OS_PASSWORD"],
        )
        zone = self.make_zone()

        self.backend.create_dns_zone_share(
            zone, core_utils.serialize_instance(target_tenant)
        )
        zone.refresh_from_db()
        self.assertTrue(zone.is_shared)
        self.assertEqual(
            [(s.target_project_id, s.target_tenant) for s in zone.shares.all()],
            [(target_project.id, target_tenant)],
        )

        # The target tenant sees the zone, not as its own.
        self.backend.pull_tenant_dns_zones(target_tenant)
        shared_in = target_tenant.dns_zones.get(backend_id=zone.backend_id)
        self.assertFalse(shared_in.is_owned)
        self.assertEqual(shared_in.owner_project_id, self.tenant.backend_id)

        # It creates a record of its own there, which it may change.
        recordset = factories.DnsRecordSetFactory(
            zone=shared_in,
            name=f"app1.{self.zone_name}",
            records=["192.0.2.40"],
            backend_id="",
            state=CoreStates.CREATING,
        )
        self.backend.create_dns_recordset(recordset)
        recordset.refresh_from_db()
        self.assertEqual(recordset.owner_project_id, target_project.id)
        self.assertTrue(recordset.is_editable)

        # The owner's records are visible to it, read only.
        self.backend.pull_dns_zone(shared_in)
        soa = shared_in.recordsets.get(record_type="SOA")
        self.assertFalse(soa.is_editable)

        # Designate keeps the share while the target has records in the zone.
        with self.assertRaises(OpenStackBackendError):
            self.backend.delete_dns_zone_share(zone, target_tenant.backend_id)
        self.backend.delete_dns_recordset(recordset)
        self.backend.delete_dns_zone_share(zone, target_tenant.backend_id)
        zone.refresh_from_db()
        self.assertFalse(zone.is_shared)
        self.assertFalse(zone.shares.exists())
        self.backend.pull_tenant_dns_zones(target_tenant)
        self.assertFalse(target_tenant.dns_zones.exists())

    def test_tenant_cleanup_deletes_shared_zone_with_its_shares(self):
        zone = self.make_zone()
        self.designate.dns.create_zone_share(
            zone.backend_id, target_project_id="some-other-project"
        )
        self.backend.delete_tenant_dns_zones(self.tenant)
        self.assertNotIn(zone.backend_id, [z.id for z in self.designate.list_zones()])
