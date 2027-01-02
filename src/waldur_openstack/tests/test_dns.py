from types import SimpleNamespace
from unittest import mock

from ddt import data, ddt
from rest_framework import status, test

from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_openstack import designate, enums, executors, models

from . import factories, fixtures


class BaseDnsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant


@ddt
class DnsZoneCreateTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.url = factories.TenantFactory.get_url(self.tenant, "create_dns_zone")
        self.payload = {"name": "Apps.Example.org", "email": "hostmaster@example.org"}

    @data("staff", "owner", "admin", "manager")
    @mock.patch("waldur_openstack.executors.DnsZoneCreateExecutor.execute")
    def test_user_with_access_can_create_zone(self, user, mocked_execute):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        zone = models.DnsZone.objects.get()
        mocked_execute.assert_called_once_with(zone)
        self.assertEqual(zone.tenant, self.tenant)
        self.assertEqual(zone.project, self.tenant.project)

    def test_user_without_access_cannot_create_zone(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.post(self.url, self.payload)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(models.DnsZone.objects.exists())

    @mock.patch("waldur_openstack.executors.DnsZoneCreateExecutor.execute")
    def test_name_is_lowered_and_gets_trailing_dot(self, mocked_execute):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["name"], "apps.example.org.")

    def test_invalid_name_is_refused(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(
            self.url, {"name": "bad name.org", "email": "a@example.org"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_email_is_required(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(self.url, {"name": "apps.example.org."})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_duplicate_name_in_tenant_is_refused(self):
        factories.DnsZoneFactory(tenant=self.tenant, name="apps.example.org.")
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_tenant_must_be_ok(self):
        self.tenant.state = CoreStates.ERRED
        self.tenant.save()
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)


class DnsZoneManageTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(tenant=self.tenant)
        self.url = factories.DnsZoneFactory.get_url(self.zone)

    def test_project_member_sees_zone(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(factories.DnsZoneFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([z["uuid"] for z in response.data], [self.zone.uuid.hex])

    def test_other_user_does_not_see_zone(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(factories.DnsZoneFactory.get_list_url())
        self.assertEqual(response.data, [])

    def test_recordset_count(self):
        factories.DnsRecordSetFactory.create_batch(2, zone=self.zone)
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(self.url)
        self.assertEqual(response.data["recordset_count"], 2)

    @mock.patch("waldur_openstack.executors.DnsZoneUpdateExecutor.execute")
    def test_update_ttl_and_email(self, mocked_execute):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.patch(
            self.url, {"ttl": 300, "email": "dns@example.org", "name": "other.org."}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.zone.refresh_from_db()
        self.assertEqual(self.zone.ttl, 300)
        self.assertEqual(self.zone.email, "dns@example.org")
        # The name is what Designate knows the zone by.
        self.assertTrue(self.zone.name.startswith("zone"))
        mocked_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.DnsZoneUpdateExecutor.execute")
    def test_clearing_the_ttl_is_refused(self, mocked_execute):
        # Designate stores a TTL for every zone and refuses to clear it, so a
        # cleared field must not be accepted and then ignored.
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.patch(self.url, {"ttl": None}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("ttl", response.data)
        mocked_execute.assert_not_called()

    def test_member_cannot_update_zone(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.patch(self.url, {"ttl": 300})
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    @mock.patch("waldur_openstack.executors.DnsZoneDeleteExecutor.execute")
    def test_delete_zone(self, mocked_execute):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        mocked_execute.assert_called_once()


@ddt
class DnsRecordSetCreateTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, name="apps.example.org."
        )
        self.url = factories.DnsZoneFactory.get_url(self.zone, "create_recordset")
        self.client.force_authenticate(self.fixture.admin)

    def post(self, **payload):
        body = {"name": "www", "record_type": "A", "records": ["192.0.2.10"]}
        body.update(payload)
        return self.client.post(self.url, body, format="json")

    @data(
        ("www", "www.apps.example.org."),
        ("WWW.apps.example.org.", "www.apps.example.org."),
        ("www.apps.example.org", "www.apps.example.org."),
        ("@", "apps.example.org."),
        # Record names keep the underscore (ACME, DKIM, SRV), unlike
        # floating IP DNS names.
        ("_acme-challenge", "_acme-challenge.apps.example.org."),
    )
    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_name_is_resolved_against_zone(self, case, mocked_execute):
        given, expected = case
        response = self.post(name=given)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        recordset = models.DnsRecordSet.objects.get()
        self.assertEqual(recordset.name, expected)
        self.assertEqual(recordset.zone, self.zone)
        self.assertEqual(recordset.tenant, self.tenant)
        mocked_execute.assert_called_once_with(recordset)

    def test_name_outside_zone_is_refused(self):
        response = self.post(name="www.example.net.")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_soa_cannot_be_created(self):
        response = self.post(name="@", record_type="SOA", records=["x"])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apex_ns_cannot_be_created(self):
        response = self.post(name="@", record_type="NS", records=["ns1.example.org."])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(("A", "2001:db8::1"), ("A", "not-an-ip"), ("AAAA", "192.0.2.1"))
    def test_address_must_match_type(self, case):
        record_type, record = case
        response = self.post(record_type=record_type, records=[record])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_records_are_required(self):
        response = self.post(records=[])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_duplicate_name_and_type_is_refused(self):
        factories.DnsRecordSetFactory(zone=self.zone, name="www.apps.example.org.")
        response = self.post()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cname_cannot_share_a_name(self):
        factories.DnsRecordSetFactory(zone=self.zone, name="www.apps.example.org.")
        response = self.post(record_type="CNAME", records=["other.example.org"])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_cname_target_gets_trailing_dot(self, mocked_execute):
        response = self.post(record_type="CNAME", records=["Other.Example.org"])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            models.DnsRecordSet.objects.get().records, ["other.example.org."]
        )

    def test_zone_must_be_ok(self):
        self.zone.state = CoreStates.CREATING
        self.zone.save()
        response = self.post()
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)


class DnsRecordSetManageTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, name="apps.example.org."
        )
        self.recordset = factories.DnsRecordSetFactory(
            zone=self.zone, name="www.apps.example.org."
        )
        self.soa = factories.DnsRecordSetFactory(
            zone=self.zone, name="apps.example.org.", record_type="SOA", records=["x"]
        )
        self.client.force_authenticate(self.fixture.admin)

    def test_list_filters_by_zone(self):
        factories.DnsRecordSetFactory(zone=factories.DnsZoneFactory(tenant=self.tenant))
        response = self.client.get(
            factories.DnsRecordSetFactory.get_list_url(),
            {"zone_uuid": self.zone.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_list_filters_by_type(self):
        response = self.client.get(
            factories.DnsRecordSetFactory.get_list_url(), {"record_type": "SOA"}
        )
        self.assertEqual([r["uuid"] for r in response.data], [self.soa.uuid.hex])
        self.assertTrue(response.data[0]["is_managed"])

    @mock.patch("waldur_openstack.executors.DnsRecordSetUpdateExecutor.execute")
    def test_update_records(self, mocked_execute):
        response = self.client.patch(
            factories.DnsRecordSetFactory.get_url(self.recordset),
            {"records": ["192.0.2.20", "192.0.2.21"], "record_type": "TXT"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.recordset.refresh_from_db()
        self.assertEqual(self.recordset.records, ["192.0.2.20", "192.0.2.21"])
        self.assertEqual(self.recordset.record_type, "A")
        mocked_execute.assert_called_once()

    def test_update_validates_records_for_type(self):
        response = self.client.patch(
            factories.DnsRecordSetFactory.get_url(self.recordset),
            {"records": ["2001:db8::1"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_managed_recordset_cannot_be_updated(self):
        response = self.client.patch(
            factories.DnsRecordSetFactory.get_url(self.soa),
            {"records": ["y"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_managed_recordset_cannot_be_deleted(self):
        response = self.client.delete(factories.DnsRecordSetFactory.get_url(self.soa))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.DnsRecordSetDeleteExecutor.execute")
    def test_delete_recordset(self, mocked_execute):
        response = self.client.delete(
            factories.DnsRecordSetFactory.get_url(self.recordset)
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_execute.assert_called_once()


class FloatingIpDnsTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.url = factories.TenantFactory.get_url(self.tenant, "create_floating_ip")
        self.client.force_authenticate(self.fixture.admin)

    @mock.patch("waldur_openstack.executors.FloatingIPCreateExecutor.execute")
    def test_dns_name_and_domain_are_stored(self, mocked_execute):
        response = self.client.post(
            self.url, {"dns_name": "App1", "dns_domain": "apps.example.org"}
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        floating_ip = models.FloatingIP.objects.get(uuid=response.data["uuid"])
        self.assertEqual(floating_ip.dns_name, "app1")
        self.assertEqual(floating_ip.dns_domain, "apps.example.org.")

    def test_name_without_domain_is_refused(self):
        response = self.client.post(self.url, {"dns_name": "app1"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_name_must_be_a_single_label(self):
        response = self.client.post(
            self.url, {"dns_name": "a.b", "dns_domain": "apps.example.org."}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_name_with_underscore_is_refused(self):
        # Neutron's DNS labels are [a-z0-9-]: it would refuse app_1 later
        # and the floating IP would go to ERRED.
        response = self.client.post(
            self.url, {"dns_name": "app_1", "dns_domain": "apps.example.org."}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dns_name", response.data)

    def test_domain_with_underscore_is_refused(self):
        response = self.client.post(
            self.url, {"dns_name": "app1", "dns_domain": "_apps.example.org."}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dns_domain", response.data)

    def test_domain_with_numeric_top_level_label_is_refused(self):
        response = self.client.post(
            self.url, {"dns_name": "app1", "dns_domain": "apps.example.123."}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dns_domain", response.data)

    @mock.patch("waldur_openstack.backend.get_neutron_client")
    @mock.patch("waldur_openstack.backend.get_tenant_session")
    def test_backend_sends_dns_attributes_to_neutron(self, _session, get_neutron):
        neutron = get_neutron.return_value
        neutron.create_floatingip.return_value = {
            "floatingip": {
                "id": "fip-1",
                "status": "DOWN",
                "floating_ip_address": "203.0.113.5",
                "floating_network_id": "ext-net",
            }
        }
        floating_ip = factories.FloatingIPFactory(
            tenant=self.tenant,
            service_settings=self.tenant.service_settings,
            project=self.tenant.project,
            backend_id="",
            address=None,
            dns_name="app1",
            dns_domain="apps.example.org.",
            backend_network_id="ext-net",
        )
        self.tenant.get_backend().create_floating_ip(floating_ip)
        request = neutron.create_floatingip.call_args.args[0]["floatingip"]
        self.assertEqual(request["dns_name"], "app1")
        self.assertEqual(request["dns_domain"], "apps.example.org.")

    @mock.patch("waldur_openstack.backend.get_neutron_client")
    @mock.patch("waldur_openstack.backend.get_tenant_session")
    def test_backend_omits_dns_attributes_when_unset(self, _session, get_neutron):
        neutron = get_neutron.return_value
        neutron.create_floatingip.return_value = {
            "floatingip": {
                "id": "fip-1",
                "status": "DOWN",
                "floating_ip_address": "203.0.113.5",
                "floating_network_id": "ext-net",
            }
        }
        floating_ip = factories.FloatingIPFactory(
            tenant=self.tenant,
            service_settings=self.tenant.service_settings,
            project=self.tenant.project,
            backend_id="",
            address=None,
            backend_network_id="ext-net",
        )
        self.tenant.get_backend().create_floating_ip(floating_ip)
        request = neutron.create_floatingip.call_args.args[0]["floatingip"]
        self.assertNotIn("dns_name", request)
        self.assertNotIn("dns_domain", request)


def _backend_zone(**attrs):
    values = dict(
        id="z1",
        name="apps.example.org.",
        description=None,
        email="hostmaster@example.org",
        ttl=3600,
        type="PRIMARY",
        serial=7,
        status="ACTIVE",
        project_id="",
        is_shared=False,
    )
    values.update(attrs)
    return SimpleNamespace(**values)


def _backend_recordset(**attrs):
    values = dict(
        id="r1",
        name="www.apps.example.org.",
        description=None,
        type="A",
        records=["192.0.2.10"],
        ttl=None,
        status="ACTIVE",
        project_id="",
    )
    values.update(attrs)
    return SimpleNamespace(**values)


class DnsSyncTest(BaseDnsTest):
    def test_new_zone_is_imported(self):
        designate.sync_tenant_zones(self.tenant, [_backend_zone()])
        zone = models.DnsZone.objects.get()
        self.assertEqual(zone.backend_id, "z1")
        self.assertEqual(zone.name, "apps.example.org.")
        self.assertEqual(zone.serial, 7)
        self.assertEqual(zone.project, self.tenant.project)
        self.assertEqual(zone.state, CoreStates.OK)

    def test_stable_zone_is_updated(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant, backend_id="z1", ttl=60)
        designate.sync_tenant_zones(self.tenant, [_backend_zone(ttl=600, serial=9)])
        zone.refresh_from_db()
        self.assertEqual(zone.ttl, 600)
        self.assertEqual(zone.serial, 9)

    def test_busy_zone_is_left_alone(self):
        zone = factories.DnsZoneFactory(
            tenant=self.tenant, backend_id="z1", ttl=60, state=CoreStates.UPDATING
        )
        designate.sync_tenant_zones(self.tenant, [_backend_zone(ttl=600)])
        zone.refresh_from_db()
        self.assertEqual(zone.ttl, 60)

    def test_zone_gone_from_designate_is_dropped(self):
        factories.DnsZoneFactory(tenant=self.tenant, backend_id="gone")
        creating = factories.DnsZoneFactory(
            tenant=self.tenant, backend_id=None, state=CoreStates.CREATING
        )
        designate.sync_tenant_zones(self.tenant, [])
        self.assertEqual(list(models.DnsZone.objects.all()), [creating])

    def test_zones_of_other_tenants_are_untouched(self):
        other = factories.DnsZoneFactory(backend_id="z9")
        designate.sync_tenant_zones(self.tenant, [])
        self.assertTrue(models.DnsZone.objects.filter(pk=other.pk).exists())

    def test_recordsets_are_synced(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)
        kept = factories.DnsRecordSetFactory(zone=zone, backend_id="r1", ttl=60)
        factories.DnsRecordSetFactory(zone=zone, backend_id="gone")
        designate.sync_zone_recordsets(
            zone,
            [
                _backend_recordset(ttl=300, records=["192.0.2.11"]),
                _backend_recordset(
                    id="soa", name=zone.name, type="SOA", records=["ns1. x. 1"]
                ),
            ],
        )
        kept.refresh_from_db()
        self.assertEqual(kept.ttl, 300)
        self.assertEqual(kept.records, ["192.0.2.11"])
        soa = zone.recordsets.get(backend_id="soa")
        self.assertTrue(soa.is_managed)
        self.assertEqual(soa.tenant, self.tenant)
        self.assertEqual(zone.recordsets.count(), 2)


class DnsBackendAvailabilityTest(BaseDnsTest):
    @mock.patch("waldur_openstack.backend.get_designate_client")
    def test_pull_skips_cloud_without_designate(self, get_client):
        get_client.return_value.is_available.return_value = False
        self.tenant.get_backend().pull_tenant_dns_zones(self.tenant)
        get_client.return_value.pull_tenant_zones.assert_not_called()

    @mock.patch("waldur_openstack.backend.get_designate_client")
    def test_tenant_cleanup_deletes_zones(self, get_client):
        factories.DnsZoneFactory(tenant=self.tenant)
        self.tenant.get_backend().delete_tenant_dns_zones(self.tenant)
        get_client.return_value.delete_tenant_zones.assert_called_once()

    @mock.patch("waldur_openstack.backend.get_designate_client")
    def test_tenant_cleanup_skips_cloud_without_designate(self, get_client):
        get_client.return_value.is_available.return_value = False
        self.tenant.get_backend().delete_tenant_dns_zones(self.tenant)
        get_client.return_value.delete_tenant_zones.assert_not_called()


class DnsZoneShareApiTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, owner_project_id=self.tenant.backend_id
        )
        self.target = factories.TenantFactory(
            service_settings=self.tenant.service_settings, project=self.fixture.project
        )
        self.url = factories.DnsZoneFactory.get_url(self.zone, "share")
        self.client.force_authenticate(self.fixture.admin)
        # Unshare asks Designate whether the project still has records.
        patcher = mock.patch("waldur_openstack.designate.get_designate_client")
        patcher.start().return_value.project_has_recordsets.return_value = False
        self.addCleanup(patcher.stop)

    @mock.patch("waldur_openstack.executors.DnsZoneShareExecutor.execute")
    def test_share_with_visible_tenant(self, mocked_execute):
        response = self.client.post(self.url, {"target_tenant": self.target.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        mocked_execute.assert_called_once()
        self.assertEqual(
            mocked_execute.call_args.kwargs["target_tenant"],
            core_utils.serialize_instance(self.target),
        )

    def test_tenant_the_user_cannot_see_is_refused(self):
        hidden = factories.TenantFactory(service_settings=self.tenant.service_settings)
        response = self.client.post(self.url, {"target_tenant": hidden.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_tenant_of_another_cloud_is_refused(self):
        other = factories.TenantFactory(project=self.fixture.project)
        response = self.client.post(self.url, {"target_tenant": other.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_own_tenant_is_refused(self):
        response = self.client.post(self.url, {"target_tenant": self.tenant.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_existing_share_is_refused(self):
        models.DnsZoneShare.objects.create(
            zone=self.zone, target_project_id=self.target.backend_id
        )
        response = self.client.post(self.url, {"target_tenant": self.target.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_member_cannot_share(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(self.url, {"target_tenant": self.target.uuid.hex})
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    @mock.patch("waldur_openstack.executors.DnsZoneUnshareExecutor.execute")
    def test_unshare(self, mocked_execute):
        share = models.DnsZoneShare.objects.create(
            zone=self.zone,
            target_project_id=self.target.backend_id,
            target_tenant=self.target,
        )
        response = self.client.post(
            factories.DnsZoneFactory.get_url(self.zone, "unshare"),
            {"share": share.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(
            mocked_execute.call_args.kwargs,
            {
                "target_project_id": self.target.backend_id,
                "target_tenant": core_utils.serialize_instance(self.target),
            },
        )

    @mock.patch("waldur_openstack.executors.DnsZoneUnshareExecutor.execute")
    def test_share_with_a_project_waldur_does_not_know_can_be_removed(
        self, mocked_execute
    ):
        share = models.DnsZoneShare.objects.create(
            zone=self.zone, target_project_id="project-outside-waldur"
        )
        response = self.client.post(
            factories.DnsZoneFactory.get_url(self.zone, "unshare"),
            {"share": share.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(
            mocked_execute.call_args.kwargs,
            {"target_project_id": "project-outside-waldur", "target_tenant": None},
        )

    def test_unshare_needs_a_share_of_the_zone(self):
        other_zone = factories.DnsZoneFactory(tenant=self.tenant)
        share = models.DnsZoneShare.objects.create(
            zone=other_zone, target_project_id=self.target.backend_id
        )
        for value in (share.uuid.hex, "0" * 32):
            response = self.client.post(
                factories.DnsZoneFactory.get_url(self.zone, "unshare"),
                {"share": value},
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_shares_are_listed_on_the_zone(self):
        models.DnsZoneShare.objects.create(
            zone=self.zone,
            target_project_id=self.target.backend_id,
            target_tenant=self.target,
        )
        response = self.client.get(factories.DnsZoneFactory.get_url(self.zone))
        self.assertTrue(response.data["is_owned"])
        self.assertEqual(
            [share["target_tenant_uuid"] for share in response.data["shares"]],
            [self.target.uuid.hex],
        )


class SharedInDnsZoneTest(BaseDnsTest):
    """A zone another project shares with the tenant."""

    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, owner_project_id="owner-project", is_shared=True
        )
        self.owners = factories.DnsRecordSetFactory(
            zone=self.zone, owner_project_id="owner-project"
        )
        self.own = factories.DnsRecordSetFactory(
            zone=self.zone, owner_project_id=self.tenant.backend_id
        )
        self.client.force_authenticate(self.fixture.admin)

    def test_zone_is_not_owned(self):
        response = self.client.get(factories.DnsZoneFactory.get_url(self.zone))
        self.assertFalse(response.data["is_owned"])

    def test_zone_cannot_be_updated_deleted_or_shared(self):
        url = factories.DnsZoneFactory.get_url(self.zone)
        self.assertEqual(
            self.client.patch(url, {"ttl": 60}).status_code, status.HTTP_409_CONFLICT
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_409_CONFLICT)
        response = self.client.post(
            factories.DnsZoneFactory.get_url(self.zone, "share"),
            {"target_tenant": factories.TenantFactory().uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_recordsets_can_be_created(self, mocked_execute):
        response = self.client.post(
            factories.DnsZoneFactory.get_url(self.zone, "create_recordset"),
            {"name": "app1", "record_type": "A", "records": ["192.0.2.30"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_only_own_recordsets_are_editable(self):
        self.assertFalse(self.owners.is_editable)
        self.assertTrue(self.own.is_editable)
        url = factories.DnsRecordSetFactory.get_url(self.owners)
        self.assertEqual(
            self.client.patch(
                url, {"records": ["192.0.2.31"]}, format="json"
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.DnsRecordSetDeleteExecutor.execute")
    def test_own_recordset_can_be_deleted(self, mocked_execute):
        response = self.client.delete(factories.DnsRecordSetFactory.get_url(self.own))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)


class DnsShareSyncTest(BaseDnsTest):
    def test_shares_are_synced_and_tenants_resolved(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)
        target = factories.TenantFactory(
            service_settings=self.tenant.service_settings, backend_id="target-project"
        )
        models.DnsZoneShare.objects.create(zone=zone, target_project_id="gone")
        designate.sync_zone_shares(
            zone,
            [
                SimpleNamespace(id="s1", target_project_id="target-project"),
                SimpleNamespace(id="s2", target_project_id="unknown-project"),
            ],
        )
        shares = {share.target_project_id: share for share in zone.shares.all()}
        self.assertEqual(set(shares), {"target-project", "unknown-project"})
        self.assertEqual(shares["target-project"].target_tenant, target)
        self.assertIsNone(shares["unknown-project"].target_tenant)

    def test_pulled_zone_records_its_owner(self):
        designate.sync_tenant_zones(
            self.tenant, [_backend_zone(project_id="owner-project", is_shared=True)]
        )
        zone = models.DnsZone.objects.get()
        self.assertEqual(zone.owner_project_id, "owner-project")
        self.assertTrue(zone.is_shared)
        self.assertFalse(zone.is_owned)

    def test_tenant_cleanup_keeps_zones_shared_with_it(self):
        client = designate.DesignateClient(self.tenant)
        dns = mock.Mock()
        own_zone = SimpleNamespace(
            id="own", name="own.org.", project_id=self.tenant.backend_id
        )
        shared_zone = SimpleNamespace(
            id="shared", name="shared.org.", project_id="owner"
        )
        dns.zones.return_value = [own_zone, shared_zone]
        mine = SimpleNamespace(id="r-mine", project_id=self.tenant.backend_id)
        theirs = SimpleNamespace(id="r-theirs", project_id="owner")
        dns.recordsets.return_value = [mine, theirs]
        client._dns_proxy = dns
        client._is_available = True

        client.delete_tenant_zones()

        dns.delete_zone.assert_called_once_with(
            "own", ignore_missing=True, delete_shares=True
        )
        dns.delete_recordset.assert_called_once_with(
            mine, zone="shared", ignore_missing=True
        )


class DnsZoneUnshareExecutorTest(BaseDnsTest):
    def test_tenant_waldur_knows_is_pulled_after_unsharing(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)
        target = core_utils.serialize_instance(factories.TenantFactory())

        signature = executors.DnsZoneUnshareExecutor.get_task_signature(
            zone,
            core_utils.serialize_instance(zone),
            target_project_id="p",
            target_tenant=target,
        )

        self.assertEqual(
            [task.args[1] for task in signature.tasks],
            ["delete_dns_zone_share", "pull_tenant_dns_zones"],
        )
        self.assertEqual(signature.tasks[0].kwargs["target_project_id"], "p")

    def test_unknown_project_is_only_unshared(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)

        signature = executors.DnsZoneUnshareExecutor.get_task_signature(
            zone,
            core_utils.serialize_instance(zone),
            target_project_id="p",
            target_tenant=None,
        )

        self.assertEqual(signature.args[1], "delete_dns_zone_share")


class DnsReviewFixesTest(BaseDnsTest):
    """Names as long as DNS allows, wildcard records, zones being deleted,
    failed creates, a blank contact email and the other record types."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.admin)

    def test_floating_ip_keeps_a_long_neutron_dns_name(self):
        floating_ip = factories.FloatingIPFactory(
            tenant=self.tenant, dns_name="h" * 200
        )
        floating_ip.refresh_from_db()
        self.assertEqual(len(floating_ip.dns_name), 200)

    def test_zone_and_recordset_with_long_names_are_imported(self):
        zone_name = ".".join(["z" * 60] * 3) + ".org."
        designate.sync_tenant_zones(self.tenant, [_backend_zone(name=zone_name)])
        zone = models.DnsZone.objects.get()
        self.assertEqual(zone.name, zone_name)
        record_name = "r" * 50 + "." + zone_name
        designate.sync_zone_recordsets(zone, [_backend_recordset(name=record_name)])
        self.assertEqual(zone.recordsets.get().name, record_name)

    def test_record_name_too_long_with_the_zone_is_refused(self):
        # 238 characters: valid, but no room for a 30-character label more.
        zone = factories.DnsZoneFactory(
            tenant=self.tenant, name=".".join(["z" * 60] * 3) + "." + "y" * 50 + ".org."
        )
        response = self.client.post(
            factories.DnsZoneFactory.get_url(zone, "create_recordset"),
            {"name": "w" * 30, "record_type": "A", "records": ["192.0.2.1"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)

    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_wildcard_record(self, mocked_execute):
        zone = factories.DnsZoneFactory(tenant=self.tenant, name="example.org.")
        url = factories.DnsZoneFactory.get_url(zone, "create_recordset")
        for given, expected in (
            ("*.apps", "*.apps.example.org."),
            ("*.apps.example.org.", "*.apps.example.org."),
        ):
            response = self.client.post(
                url,
                {"name": given, "record_type": "A", "records": ["192.0.2.1"]},
                format="json",
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
            self.assertEqual(response.data["name"], expected)
            models.DnsRecordSet.objects.all().delete()

    def test_wildcard_only_as_the_leftmost_label(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant, name="example.org.")
        for name in ("apps.*", "a*.apps", "*.*.apps"):
            response = self.client.post(
                factories.DnsZoneFactory.get_url(zone, "create_recordset"),
                {"name": name, "record_type": "A", "records": ["192.0.2.1"]},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, name)

    def test_zone_name_cannot_be_a_wildcard(self):
        response = self.client.post(
            factories.TenantFactory.get_url(self.tenant, "create_dns_zone"),
            {"name": "*.example.org", "email": "hostmaster@example.org"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_zone_being_deleted_in_designate_is_not_imported(self):
        designate.sync_tenant_zones(
            self.tenant, [_backend_zone(action="DELETE", status="PENDING")]
        )
        self.assertFalse(models.DnsZone.objects.exists())

    def test_zone_being_deleted_in_designate_is_dropped(self):
        factories.DnsZoneFactory(tenant=self.tenant, backend_id="z1")
        zones = designate.sync_tenant_zones(
            self.tenant, [_backend_zone(action="DELETE", status="PENDING")]
        )
        self.assertEqual(zones, [])
        self.assertFalse(models.DnsZone.objects.exists())

    def test_failed_create_stays_visible(self):
        failed = factories.DnsZoneFactory(
            tenant=self.tenant, backend_id=None, state=CoreStates.ERRED
        )
        designate.sync_tenant_zones(self.tenant, [])
        self.assertTrue(models.DnsZone.objects.filter(pk=failed.pk).exists())

    def test_failed_recordset_create_stays_visible(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)
        failed = factories.DnsRecordSetFactory(
            zone=zone, backend_id=None, state=CoreStates.ERRED
        )
        designate.sync_zone_recordsets(zone, [])
        self.assertTrue(models.DnsRecordSet.objects.filter(pk=failed.pk).exists())

    def test_blank_email_on_update_is_refused(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant)
        response = self.client.patch(
            factories.DnsZoneFactory.get_url(zone), {"email": ""}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_designate_record_types_are_accepted(self):
        for record_type in ("NAPTR", "CERT", "HTTPS", "SVCB", "TLSA"):
            self.assertIn(record_type, enums.DnsRecordTypes.values)


class PullTenantZonesErrorTest(BaseDnsTest):
    def test_an_sdk_error_in_one_zone_does_not_stop_the_others(self):
        from openstack import exceptions as openstack_exceptions

        client = designate.DesignateClient.__new__(designate.DesignateClient)
        client.tenant = self.tenant
        backend_zones = [_backend_zone(id="z1"), _backend_zone(id="z2", name="b.org.")]
        pulled = []

        def pull_recordsets(zone):
            if zone.backend_id == "z1":
                raise openstack_exceptions.HttpException("boom")
            pulled.append(zone.backend_id)

        with (
            mock.patch.object(client, "list_zones", return_value=backend_zones),
            mock.patch.object(client, "pull_recordsets", side_effect=pull_recordsets),
            mock.patch.object(client, "pull_shares"),
        ):
            client.pull_tenant_zones()
        self.assertEqual(pulled, ["z2"])


@mock.patch("waldur_openstack.executors.DnsZoneUnshareExecutor.execute")
@mock.patch("waldur_openstack.designate.get_designate_client")
class DnsUnshareWithRecordsTest(BaseDnsTest):
    """Designate refuses to unshare while the project has records in the
    zone; asked of Designate, as Waldur's copy is as old as the last pull."""

    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(tenant=self.tenant)
        self.share = models.DnsZoneShare.objects.create(
            zone=self.zone, target_project_id="other-project"
        )
        self.url = factories.DnsZoneFactory.get_url(self.zone, "unshare")
        self.client.force_authenticate(self.fixture.admin)

    def unshare(self):
        return self.client.post(self.url, {"share": self.share.uuid.hex})

    def test_refused_while_the_project_has_records(self, get_client, execute):
        get_client.return_value.project_has_recordsets.return_value = True

        response = self.unshare()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        get_client.return_value.project_has_recordsets.assert_called_once_with(
            self.zone, "other-project"
        )
        execute.assert_not_called()

    def test_records_deleted_since_the_last_pull_do_not_block(
        self, get_client, execute
    ):
        factories.DnsRecordSetFactory(zone=self.zone, owner_project_id="other-project")
        get_client.return_value.project_has_recordsets.return_value = False

        response = self.unshare()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        execute.assert_called_once()

    def test_designate_unreachable(self, get_client, execute):
        from waldur_openstack.exceptions import OpenStackBackendError

        get_client.return_value.project_has_recordsets.side_effect = (
            OpenStackBackendError("503")
        )

        response = self.unshare()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        execute.assert_not_called()


class DesignateProjectRecordsTest(BaseDnsTest):
    def test_only_the_projects_own_records_count(self):
        zone = factories.DnsZoneFactory(tenant=self.tenant, backend_id="z1")
        client = designate.DesignateClient(self.tenant)
        client._dns_proxy = mock.Mock()
        client._is_available = True
        client._dns_proxy.recordsets.return_value = [
            SimpleNamespace(id="r1", project_id="owner"),
            SimpleNamespace(id="r2", project_id="other-project"),
        ]

        self.assertTrue(client.project_has_recordsets(zone, "other-project"))
        self.assertFalse(client.project_has_recordsets(zone, "third-project"))
        client._dns_proxy.recordsets.assert_called_with("z1")


class DnsSecondReviewTest(BaseDnsTest):
    def client_with(self, dns):
        client = designate.DesignateClient(self.tenant)
        client._dns_proxy = dns
        client._is_available = True
        return client

    def test_ttl_of_zero_is_sent(self):
        dns = mock.Mock()
        dns.create_zone.return_value = _backend_zone(ttl=0)
        dns.update_zone.return_value = _backend_zone(ttl=0)
        dns.recordsets.return_value = []
        dns.get_zone.return_value = _backend_zone(ttl=0)
        client = self.client_with(dns)
        zone = factories.DnsZoneFactory(tenant=self.tenant, ttl=0, backend_id=None)

        with mock.patch.object(client, "_wait_active", side_effect=lambda r: r):
            client.create_zone(zone)
            client.update_zone(zone)

        self.assertEqual(dns.create_zone.call_args.kwargs["ttl"], 0)
        self.assertEqual(dns.update_zone.call_args.kwargs["ttl"], 0)

    def test_record_ttl_of_zero_is_sent(self):
        dns = mock.Mock()
        dns.create_recordset.return_value = _backend_recordset(ttl=0)
        dns.update_recordset.return_value = _backend_recordset(ttl=0)
        client = self.client_with(dns)
        zone = factories.DnsZoneFactory(tenant=self.tenant, backend_id="z1")
        recordset = factories.DnsRecordSetFactory(zone=zone, ttl=0, backend_id=None)

        with mock.patch.object(client, "_wait_active", side_effect=lambda r: r):
            client.create_recordset(recordset)
            client.update_recordset(recordset)
            recordset.ttl = None
            client.update_recordset(recordset)

        self.assertEqual(dns.create_recordset.call_args.kwargs["ttl"], 0)
        self.assertEqual(
            [c.kwargs["ttl"] for c in dns.update_recordset.call_args_list], [0, None]
        )

    @mock.patch("waldur_openstack.backend.get_designate_client")
    def test_designate_down_does_not_fail_the_tenant_pull(self, get_client):
        from waldur_openstack.exceptions import OpenStackBackendError

        get_client.return_value.pull_tenant_zones.side_effect = OpenStackBackendError(
            "503"
        )

        with self.assertLogs("waldur_openstack.backend", "WARNING"):
            self.tenant.get_backend().pull_tenant_dns_zones_safely(self.tenant)

    def test_tenant_pulls_end_with_the_dns_pull(self):
        serialized = core_utils.serialize_instance(self.tenant)
        for executor in (
            executors.TenantImportExecutor,
            executors.ExistingTenantPullExecutor,
        ):
            tasks = executor.get_task_signature(self.tenant, serialized).tasks
            methods = [
                t.kwargs.get("backend_method")
                or (t.args[1] if len(t.args) > 1 else None)
                for t in tasks
            ]
            self.assertEqual(methods[-1], "pull_tenant_dns_zones_safely", executor)
            self.assertNotIn("pull_tenant_dns_zones", methods, executor)


class DnsCnameTargetsTest(BaseDnsTest):
    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, name="apps.example.org."
        )
        self.client.force_authenticate(self.fixture.admin)

    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_cname_with_several_targets_is_refused(self, mocked_execute):
        url = factories.DnsZoneFactory.get_url(self.zone, "create_recordset")
        body = {"name": "www", "record_type": "CNAME"}

        response = self.client.post(
            url,
            {**body, "records": ["a.example.org.", "b.example.org."]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("records", response.data)

        response = self.client.post(
            url, {**body, "records": ["a.example.org."]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @mock.patch("waldur_openstack.executors.DnsRecordSetUpdateExecutor.execute")
    def test_cname_update_with_several_targets_is_refused(self, mocked_execute):
        recordset = factories.DnsRecordSetFactory(
            zone=self.zone,
            name="www.apps.example.org.",
            record_type="CNAME",
            records=["a.example.org."],
        )

        response = self.client.patch(
            factories.DnsRecordSetFactory.get_url(recordset),
            {"records": ["a.example.org.", "b.example.org."]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mocked_execute.assert_not_called()


class DnsWithoutBackendIdTest(BaseDnsTest):
    """Zones and recordsets have no backend ID until Designate has created
    them, nor after a failed create: any number may be in that state."""

    def setUp(self):
        super().setUp()
        self.zone = factories.DnsZoneFactory(
            tenant=self.tenant, name="apps.example.org."
        )
        self.client.force_authenticate(self.fixture.admin)

    @mock.patch("waldur_openstack.executors.DnsZoneCreateExecutor.execute")
    def test_several_zones_can_be_created(self, mocked_execute):
        url = factories.TenantFactory.get_url(self.tenant, "create_dns_zone")
        for name in ("a.example.org", "b.example.org"):
            response = self.client.post(
                url, {"name": name, "email": "hostmaster@example.org"}
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
        self.assertEqual(self.tenant.dns_zones.filter(backend_id=None).count(), 2)

    @mock.patch("waldur_openstack.executors.DnsRecordSetCreateExecutor.execute")
    def test_several_recordsets_can_be_created(self, mocked_execute):
        url = factories.DnsZoneFactory.get_url(self.zone, "create_recordset")
        for name in ("a", "b"):
            response = self.client.post(
                url,
                {"name": name, "record_type": "A", "records": ["192.0.2.1"]},
                format="json",
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
        self.assertEqual(self.zone.recordsets.filter(backend_id=None).count(), 2)

    def test_failed_zones_survive_a_pull(self):
        for _ in range(2):
            factories.DnsZoneFactory(
                tenant=self.tenant, backend_id=None, state=CoreStates.ERRED
            )
        designate.sync_tenant_zones(self.tenant, [])
        # The zone that was in Designate is gone, the failed ones are not.
        self.assertEqual(
            list(self.tenant.dns_zones.values_list("backend_id", flat=True)),
            [None, None],
        )

    def test_failed_recordsets_survive_a_pull(self):
        factories.DnsRecordSetFactory(zone=self.zone, backend_id="gone")
        for _ in range(2):
            factories.DnsRecordSetFactory(
                zone=self.zone, backend_id=None, state=CoreStates.ERRED
            )
        designate.sync_zone_recordsets(self.zone, [])
        self.assertEqual(
            list(self.zone.recordsets.values_list("backend_id", flat=True)),
            [None, None],
        )
