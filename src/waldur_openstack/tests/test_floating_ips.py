from unittest import mock

from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_openstack import models

from . import factories, fixtures


class FloatingIPListRetrieveTestCase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.active_ip = factories.FloatingIPFactory(
            runtime_state="ACTIVE",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )
        self.down_ip = factories.FloatingIPFactory(
            runtime_state="DOWN",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )
        self.other_ip = factories.FloatingIPFactory(runtime_state="UNDEFINED")

    def test_floating_ip_list_can_be_filtered_by_project(self):
        data = {
            "project": self.fixture.project.uuid.hex,
        }
        # when
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(factories.FloatingIPFactory.get_list_url(), data)
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_ip_uuids = [ip["uuid"] for ip in response.data]
        expected_ip_uuids = [ip.uuid.hex for ip in (self.active_ip, self.down_ip)]
        self.assertEqual(sorted(response_ip_uuids), sorted(expected_ip_uuids))

    def test_floating_ip_list_can_be_filtered_by_status(self):
        data = {
            "runtime_state": "ACTIVE",
        }
        # when
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(factories.FloatingIPFactory.get_list_url(), data)
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_ip_uuids = [ip["uuid"] for ip in response.data]
        expected_ip_uuids = [self.active_ip.uuid.hex]
        self.assertEqual(response_ip_uuids, expected_ip_uuids)

    def test_admin_receive_only_ips_from_his_project(self):
        # when
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(factories.FloatingIPFactory.get_list_url())
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_ip_uuids = [ip["uuid"] for ip in response.data]
        expected_ip_uuids = [ip.uuid.hex for ip in (self.active_ip, self.down_ip)]
        self.assertEqual(sorted(response_ip_uuids), sorted(expected_ip_uuids))

    def test_owner_receive_only_ips_from_his_customer(self):
        # when
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(factories.FloatingIPFactory.get_list_url())
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_ip_uuids = [ip["uuid"] for ip in response.data]
        expected_ip_uuids = [ip.uuid.hex for ip in (self.active_ip, self.down_ip)]
        self.assertEqual(sorted(response_ip_uuids), sorted(expected_ip_uuids))

    def test_regular_user_does_not_receive_any_ips(self):
        # when
        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(factories.FloatingIPFactory.get_list_url())
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_ip_uuids = [ip["uuid"] for ip in response.data]
        expected_ip_uuids = []
        self.assertEqual(response_ip_uuids, expected_ip_uuids)

    def test_admin_can_retrieve_floating_ip_from_his_project(self):
        # when
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(factories.FloatingIPFactory.get_url(self.active_ip))
        # then
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], self.active_ip.uuid.hex)

    def test_owner_can_not_retrieve_floating_ip_not_from_his_customer(self):
        # when
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(factories.FloatingIPFactory.get_url(self.other_ip))
        # then
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class BaseFloatingIPTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.OpenStackFixture()
        self.ip = self.fixture.floating_ip
        self.port = self.fixture.port
        self.client.force_login(self.fixture.staff)


class FloatingIPRetrieveTest(BaseFloatingIPTest):
    def test_floating_ip_access_from_port(self):
        self.ip.port = self.port
        self.ip.save()
        response = self.client.get(factories.PortFactory.get_url(self.port))
        response_fips = response.data["floating_ips"]
        self.assertEqual([factories.FloatingIPFactory.get_url(self.ip)], response_fips)


class FloatingIPAttachTest(BaseFloatingIPTest):
    def setUp(self) -> None:
        super().setUp()
        self.request_data = {"port": factories.PortFactory.get_url(self.port)}
        self.url = factories.FloatingIPFactory.get_url(self.ip, action="attach_to_port")

    def test_floating_ip_attach(self):
        response = self.client.post(self.url, self.request_data)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_floating_ip_attaching_for_ip_with_not_ok_state(self):
        self.ip.state = CoreStates.ERRED
        self.ip.save()
        response = self.client.post(self.url, self.request_data)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.FloatingIPAttachExecutor.execute")
    def test_floating_ip_attaching_triggers_executor(
        self, attach_ip_executor_action_mock
    ):
        response = self.client.post(self.url, self.request_data)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        attach_ip_executor_action_mock.assert_called_once()

    def test_floating_ip_attaching_to_port_with_not_ok_state(self):
        self.port.state = CoreStates.ERRED
        self.port.save()
        response = self.client.post(self.url, self.request_data)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("state", response.data["detail"])

    def test_floating_ip_attaching_to_port_from_different_tenant(self):
        self.port.tenant = factories.TenantFactory()
        self.port.save()
        response = self.client.post(self.url, self.request_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("tenant", response.data["detail"])


@mock.patch("waldur_openstack.executors.FloatingIPAttachExecutor.execute")
class FloatingIPAttachTargetTest(BaseFloatingIPTest):
    """The view refuses, before scheduling, what Neutron would refuse: an
    address that is not on the port, an ambiguous port, and a fixed IP that
    already holds a floating IP."""

    def setUp(self) -> None:
        super().setUp()
        self.url = factories.FloatingIPFactory.get_url(self.ip, action="attach_to_port")
        self.port_url = factories.PortFactory.get_url(self.port)

    def _set_fixed_ips(self, *addresses):
        self.port.fixed_ips = [
            {"ip_address": address, "subnet_id": "subnet-backend-id"}
            for address in addresses
        ]
        self.port.save()

    def _other_floating_ip(self, address="203.0.113.20", **kwargs):
        return factories.FloatingIPFactory(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            address=address,
            port=self.port,
            state=CoreStates.OK,
            **kwargs,
        )

    def test_port_only_on_single_ip_port_is_scheduled_as_before(self, execute):
        self._set_fixed_ips("10.0.0.5")
        response = self.client.post(self.url, {"port": self.port_url})
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()
        kwargs = execute.call_args.kwargs
        self.assertIsNone(kwargs["fixed_ip_address"])
        self.assertFalse(kwargs["replace_existing"])

    def test_fixed_ip_address_and_replace_existing_are_passed_on(self, execute):
        self._set_fixed_ips("10.0.0.5", "10.0.0.6")
        response = self.client.post(
            self.url,
            {
                "port": self.port_url,
                "fixed_ip_address": "10.0.0.6",
                "replace_existing": True,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        kwargs = execute.call_args.kwargs
        self.assertEqual(kwargs["fixed_ip_address"], "10.0.0.6")
        self.assertTrue(kwargs["replace_existing"])

    def test_fixed_ip_address_not_on_port_is_rejected(self, execute):
        self._set_fixed_ips("10.0.0.5")
        response = self.client.post(
            self.url, {"port": self.port_url, "fixed_ip_address": "10.0.0.99"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10.0.0.99", str(response.data["fixed_ip_address"]))
        execute.assert_not_called()

    def test_ipv6_fixed_ip_address_is_rejected(self, execute):
        self._set_fixed_ips("10.0.0.5", "2001:db8::5")
        response = self.client.post(
            self.url, {"port": self.port_url, "fixed_ip_address": "2001:db8::5"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("fixed_ip_address", response.data)
        execute.assert_not_called()

    def test_port_with_several_ipv4_fixed_ips_needs_fixed_ip_address(self, execute):
        self._set_fixed_ips("10.0.0.5", "10.0.0.6", "2001:db8::5")
        response = self.client.post(self.url, {"port": self.port_url})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = str(response.data["fixed_ip_address"])
        self.assertIn("choose one of: 10.0.0.5, 10.0.0.6.", message)
        execute.assert_not_called()

    def test_one_ipv4_and_one_ipv6_fixed_ip_needs_no_choice(self, execute):
        self._set_fixed_ips("10.0.0.5", "2001:db8::5")
        response = self.client.post(self.url, {"port": self.port_url})
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_occupied_fixed_ip_is_rejected_without_replace_existing(self, execute):
        self._set_fixed_ips("10.0.0.5")
        self._other_floating_ip("203.0.113.20")
        response = self.client.post(self.url, {"port": self.port_url})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("203.0.113.20", str(response.data["replace_existing"]))
        execute.assert_not_called()

    def test_occupied_fixed_ip_is_named_by_its_mapped_public_address(self, execute):
        self._set_fixed_ips("10.0.0.5")
        other = self._other_floating_ip("198.51.100.20")
        models.FloatingIP.objects.filter(pk=other.pk).update(
            external_address="203.0.113.20"
        )
        response = self.client.post(self.url, {"port": self.port_url})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "198.51.100.20 (203.0.113.20)", str(response.data["replace_existing"])
        )
        execute.assert_not_called()

    def test_occupied_fixed_ip_is_accepted_with_replace_existing(self, execute):
        self._set_fixed_ips("10.0.0.5")
        self._other_floating_ip("203.0.113.20")
        response = self.client.post(
            self.url, {"port": self.port_url, "replace_existing": True}
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_replacing_a_floating_ip_that_is_not_ok_is_rejected(self, execute):
        self._set_fixed_ips("10.0.0.5")
        other = self._other_floating_ip("203.0.113.20")
        other.state = CoreStates.UPDATING
        other.save()
        response = self.client.post(
            self.url, {"port": self.port_url, "replace_existing": True}
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        execute.assert_not_called()

    def test_floating_ip_on_multi_ip_port_is_left_to_neutron(self, execute):
        """Which fixed IP the other floating IP holds is not recorded locally."""
        self._set_fixed_ips("10.0.0.5", "10.0.0.6")
        self._other_floating_ip("203.0.113.20")
        response = self.client.post(
            self.url, {"port": self.port_url, "fixed_ip_address": "10.0.0.6"}
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_attaching_to_the_port_it_is_already_on_is_rejected(self, execute):
        self._set_fixed_ips("10.0.0.5")
        self.ip.port = self.port
        self.ip.save()
        response = self.client.post(
            self.url, {"port": self.port_url, "replace_existing": True}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already attached", str(response.data["port"]))
        execute.assert_not_called()

    def test_moving_to_another_fixed_ip_of_the_same_port_is_allowed(self, execute):
        self._set_fixed_ips("10.0.0.5", "10.0.0.6")
        self.ip.port = self.port
        self.ip.save()
        response = self.client.post(
            self.url, {"port": self.port_url, "fixed_ip_address": "10.0.0.6"}
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_busy_floating_ip_on_multi_ip_port_blocks_replacement(self, execute):
        """Which floating IP would be replaced is not known locally on a
        multi-IP port, so none of them may be mid-operation."""
        self._set_fixed_ips("10.0.0.5", "10.0.0.6")
        busy = self._other_floating_ip("203.0.113.20")
        models.FloatingIP.objects.filter(pk=busy.pk).update(state=CoreStates.UPDATING)
        response = self.client.post(
            self.url,
            {
                "port": self.port_url,
                "fixed_ip_address": "10.0.0.6",
                "replace_existing": True,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        execute.assert_not_called()


@mock.patch("waldur_openstack.executors.FloatingIPAttachExecutor.execute")
class FloatingIPAttachAccessTest(test.APITestCase):
    """A tenant's ports and floating IPs can belong to different projects. The
    caller must be able to act on the target port, and on every floating IP a
    replacement would detach, not only on the floating IP being moved."""

    def setUp(self) -> None:
        self.fixture = fixtures.OpenStackFixture()
        self.port = self.fixture.port
        self.port.fixed_ips = [
            {"ip_address": "10.0.0.5", "subnet_id": "subnet-backend-id"}
        ]
        self.port.save()
        self.project_b = structure_factories.ProjectFactory(
            customer=self.fixture.customer
        )
        self.admin_b = structure_factories.UserFactory()
        self.project_b.add_user(self.admin_b, ProjectRole.ADMIN)

    def _floating_ip(self, project, address, port=None):
        return factories.FloatingIPFactory(
            service_settings=self.fixture.settings,
            project=project,
            tenant=self.fixture.tenant,
            address=address,
            port=port,
            state=CoreStates.OK,
        )

    def _attach(self, floating_ip, **data):
        url = factories.FloatingIPFactory.get_url(floating_ip, action="attach_to_port")
        return self.client.post(
            url, {"port": factories.PortFactory.get_url(self.port), **data}
        )

    def test_port_of_another_project_is_refused_without_leaking_its_floating_ip(
        self, execute
    ):
        self._floating_ip(self.fixture.project, "203.0.113.20", port=self.port)
        own = self._floating_ip(self.project_b, "198.51.100.7")
        self.client.force_authenticate(self.admin_b)

        for data in ({}, {"replace_existing": True}):
            response = self._attach(own, **data)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertNotIn("203.0.113.20", str(response.data))
            self.assertNotIn("10.0.0.5", str(response.data))
        execute.assert_not_called()

    def test_floating_ip_of_another_project_on_the_port_is_not_replaced(self, execute):
        self._floating_ip(self.project_b, "203.0.113.20", port=self.port)
        own = self._floating_ip(self.fixture.project, "198.51.100.7")
        self.client.force_authenticate(self.fixture.admin)

        response = self._attach(own, replace_existing=True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        execute.assert_not_called()

    def test_project_admin_replaces_a_floating_ip_of_their_own_project(self, execute):
        self._floating_ip(self.fixture.project, "203.0.113.20", port=self.port)
        own = self._floating_ip(self.fixture.project, "198.51.100.7")
        self.client.force_authenticate(self.fixture.admin)

        response = self._attach(own, replace_existing=True)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_admin_of_the_instance_project_uses_its_port(self, execute):
        """A pull gives the port the tenant's project; the VM it belongs to is
        in another project of the same organization."""
        self.port.instance = factories.InstanceFactory(
            project=self.project_b, tenant=self.fixture.tenant, state=CoreStates.OK
        )
        self.port.save()
        own = self._floating_ip(self.project_b, "198.51.100.7")
        self.client.force_authenticate(self.admin_b)

        response = self._attach(own)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_instance_project_admin_cannot_replace_the_tenant_project_floating_ip(
        self, execute
    ):
        self.port.instance = factories.InstanceFactory(
            project=self.project_b, tenant=self.fixture.tenant, state=CoreStates.OK
        )
        self.port.save()
        self._floating_ip(self.fixture.project, "203.0.113.20", port=self.port)
        own = self._floating_ip(self.project_b, "198.51.100.7")
        self.client.force_authenticate(self.admin_b)

        response = self._attach(own, replace_existing=True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        execute.assert_not_called()

    def test_customer_owner_replaces_across_the_organization(self, execute):
        self._floating_ip(self.project_b, "203.0.113.20", port=self.port)
        own = self._floating_ip(self.fixture.project, "198.51.100.7")
        self.client.force_authenticate(self.fixture.owner)

        response = self._attach(own, replace_existing=True)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        execute.assert_called_once()

    def test_replacing_on_a_port_with_unknown_fixed_ips_is_refused(self, execute):
        self.port.fixed_ips = []
        self.port.save()
        own = self._floating_ip(self.fixture.project, "198.51.100.7")
        self.client.force_authenticate(self.fixture.admin)

        response = self._attach(own, replace_existing=True)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("fixed_ip_address", response.data)
        execute.assert_not_called()


class FloatingIPDetachTest(BaseFloatingIPTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = factories.FloatingIPFactory.get_url(
            self.ip, action="detach_from_port"
        )
        self.ip.port = self.port
        self.ip.save()

    def test_floating_ip_detach(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_floating_ip_detaching_for_ip_with_not_ok_state(self):
        self.ip.state = CoreStates.ERRED
        self.ip.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.FloatingIPDetachExecutor.execute")
    def test_floating_ip_detaching_triggers_executor(
        self, detach_ip_executor_action_mock
    ):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        detach_ip_executor_action_mock.assert_called_once()

    def test_floating_ip_detaching_without_port(self):
        self.ip.port = None
        self.ip.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not attached to any port", response.data["port"])


class FloatingIPUpdateTest(BaseFloatingIPTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = factories.FloatingIPFactory.get_url(
            self.ip, action="update_description"
        )
        self.description = "new description"
        self.payload = {"description": self.description}

    def test_floating_ip_description_update(self):
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.ip.refresh_from_db()
        self.assertEqual(self.ip.description, self.description)

    @mock.patch("waldur_openstack.executors.FloatingIPUpdateExecutor.execute")
    def test_floating_ip_description_update_triggers_executor(
        self, detach_ip_executor_action_mock
    ):
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        detach_ip_executor_action_mock.assert_called_once()

    def test_floating_ip_description_update_for_ip_with_not_ok_state(self):
        self.ip.state = CoreStates.ERRED
        self.ip.save()
        response = self.client.post(self.url, self.payload)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)


class OpenStackFloatingIPGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.client.force_authenticate(self.fixture.staff)

    def test_instance_information_is_returned_for_associated_floating_ip(self):
        self.fixture.floating_ip.runtime_state = "ACTIVE"
        self.fixture.floating_ip.port = self.fixture.port
        self.fixture.floating_ip.save()

        response = self.client.get(factories.FloatingIPFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["instance_uuid"], self.fixture.instance.uuid)
        self.assertEqual(response.data[0]["instance_name"], self.fixture.instance.name)
        self.assertIn(self.fixture.instance.uuid.hex, response.data[0]["instance_url"])

    def test_instance_information_is_empty_if_floating_ip_service_property_is_missing(
        self,
    ):
        factories.FloatingIPFactory()

        response = self.client.get(factories.FloatingIPFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(response.data[0]["instance_uuid"])
        self.assertIsNone(response.data[0]["instance_name"])
        self.assertIsNone(response.data[0]["instance_url"])
