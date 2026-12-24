from typing import Any
from unittest import mock

from django.db.models import RestrictedError
from keystoneauth1 import exceptions as keystone_exceptions
from openstack import exceptions as openstack_exceptions
from rest_framework import status, test

from waldur_core.core import tasks as core_tasks
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_openstack import executors, models
from waldur_openstack.backend import OpenStackBackend
from waldur_openstack.exceptions import OpenStackBackendError
from waldur_openstack.octavia import OctaviaClient

from . import factories, fixtures


class BaseLoadBalancerTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.OpenStackFixture()
        self.client.force_authenticate(user=self.fixture.owner)


class LoadBalancerListTest(BaseLoadBalancerTest):
    def test_list_load_balancers(self):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.get(factories.LoadBalancerFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], lb.name)
        self.assertEqual(
            response.data[0]["vip_subnet"],
            factories.SubNetFactory.get_url(lb.vip_subnet),
        )


class LoadBalancerCreateTest(BaseLoadBalancerTest):
    @mock.patch("waldur_openstack.executors.LoadBalancerCreateExecutor.execute")
    def test_create_load_balancer(self, mock_execute):
        valid_data = {
            "name": "Test LB",
            "tenant": factories.TenantFactory.get_url(self.fixture.tenant),
            "vip_subnet": factories.SubNetFactory.get_url(self.fixture.subnet),
        }
        response = self.client.post(
            factories.LoadBalancerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    def test_create_requires_vip_subnet(self):
        valid_data = {
            "name": "Test LB",
            "tenant": factories.TenantFactory.get_url(self.fixture.tenant),
        }
        response = self.client.post(
            factories.LoadBalancerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class LoadBalancerDeleteTest(BaseLoadBalancerTest):
    @mock.patch("waldur_openstack.executors.LoadBalancerDeleteExecutor.execute")
    def test_delete_load_balancer(self, mock_execute):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.delete(factories.LoadBalancerFactory.get_url(lb))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()


class LoadBalancerUnlinkTest(BaseLoadBalancerTest):
    def setUp(self):
        super().setUp()
        self.lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        self.url = factories.LoadBalancerFactory.get_url(self.lb, action="unlink")

    @mock.patch("waldur_openstack.executors.LoadBalancerDeleteExecutor.execute")
    def test_staff_unlink_deletes_from_db_without_executor(self, mock_delete_execute):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.LoadBalancer.objects.filter(pk=self.lb.pk).exists())
        mock_delete_execute.assert_not_called()

    def test_non_staff_cannot_unlink(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(models.LoadBalancer.objects.filter(pk=self.lb.pk).exists())


class LoadBalancerUpdateTest(BaseLoadBalancerTest):
    @mock.patch("waldur_openstack.executors.LoadBalancerUpdateExecutor.execute")
    def test_update_load_balancer_name(self, mock_execute):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.patch(
            factories.LoadBalancerFactory.get_url(lb),
            {"name": "Updated LB Name"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute.assert_called_once()


class LoadBalancerAttachFloatingIPTest(BaseLoadBalancerTest):
    @mock.patch(
        "waldur_openstack.executors.LoadBalancerAttachFloatingIPExecutor.execute"
    )
    def test_attach_floating_ip(self, mock_execute):
        vip_port = factories.PortFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="vip_port_123",
        )
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_port=vip_port,
            state=CoreStates.OK,
        )
        fip = factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.post(
            factories.LoadBalancerFactory.get_url(lb, "attach_floating_ip"),
            {"floating_ip": factories.FloatingIPFactory.get_url(fip)},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_attach_fails_when_no_vip_port(self):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_port=None,
            state=CoreStates.OK,
        )
        fip = factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.post(
            factories.LoadBalancerFactory.get_url(lb, "attach_floating_ip"),
            {"floating_ip": factories.FloatingIPFactory.get_url(fip)},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("VIP port", str(response.data))


class LoadBalancerDetachFloatingIPTest(BaseLoadBalancerTest):
    @mock.patch(
        "waldur_openstack.executors.LoadBalancerDetachFloatingIPExecutor.execute"
    )
    def test_detach_floating_ip(self, mock_execute):
        fip = factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            attached_floating_ip=fip,
            state=CoreStates.OK,
        )
        response = self.client.post(
            factories.LoadBalancerFactory.get_url(lb, "detach_floating_ip"),
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_detach_fails_when_no_floating_ip(self):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        response = self.client.post(
            factories.LoadBalancerFactory.get_url(lb, "detach_floating_ip"),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no floating IP", str(response.data))


class LoadBalancerSetSecurityGroupsTest(BaseLoadBalancerTest):
    def setUp(self):
        super().setUp()
        self.vip_port = factories.PortFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="vip_port_123",
        )
        self.lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_port=self.vip_port,
            state=CoreStates.OK,
        )
        self.sg = factories.SecurityGroupFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        self.url = factories.LoadBalancerFactory.get_url(self.lb, "set_security_groups")

    @mock.patch(
        "waldur_openstack.executors.LoadBalancerSetSecurityGroupsExecutor.execute"
    )
    def test_set_security_groups(self, mock_execute):
        response = self.client.post(
            self.url,
            {"security_groups": [factories.SecurityGroupFactory.get_url(self.sg)]},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_set_security_groups_fails_when_no_vip_port(self):
        self.lb.vip_port = None
        self.lb.save()
        response = self.client.post(
            self.url,
            {"security_groups": [factories.SecurityGroupFactory.get_url(self.sg)]},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("VIP port", str(response.data))

    def test_set_security_groups_fails_when_different_tenant(self):
        other_tenant = factories.TenantFactory(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )
        other_sg = factories.SecurityGroupFactory(
            tenant=other_tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.post(
            self.url,
            {"security_groups": [factories.SecurityGroupFactory.get_url(other_sg)]},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("same tenant", str(response.data))

    @mock.patch(
        "waldur_openstack.executors.LoadBalancerSetSecurityGroupsExecutor.execute"
    )
    def test_set_empty_security_groups_clears_them(self, mock_execute):
        response = self.client.post(
            self.url,
            {"security_groups": []},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_set_security_groups_fails_when_lb_not_ok(self):
        self.lb.state = CoreStates.CREATING
        self.lb.save()
        response = self.client.post(
            self.url,
            {"security_groups": [factories.SecurityGroupFactory.get_url(self.sg)]},
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_load_balancer_response_includes_vip_security_groups(self):
        # Directly set SGs on the port M2M to simulate what the backend does
        self.vip_port.security_groups.add(self.sg)
        response = self.client.get(factories.LoadBalancerFactory.get_url(self.lb))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["vip_security_groups"]), 1)
        self.assertEqual(
            response.data["vip_security_groups"][0]["uuid"],
            str(self.sg.uuid),
        )

    def test_load_balancer_response_vip_security_groups_empty_when_no_port(self):
        self.lb.vip_port = None
        self.lb.save()
        response = self.client.get(factories.LoadBalancerFactory.get_url(self.lb))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["vip_security_groups"], [])


class BasePoolTest(BaseLoadBalancerTest):
    def setUp(self) -> None:
        super().setUp()
        self.load_balancer = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="lb_backend_123",
            state=CoreStates.OK,
        )


class PoolListTest(BasePoolTest):
    def test_list_pools(self):
        pool = factories.PoolFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.get(factories.PoolFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], pool.name)
        self.assertEqual(response.data[0]["protocol"], pool.protocol)


class PoolCreateTest(BasePoolTest):
    @mock.patch("waldur_openstack.executors.PoolCreateExecutor.execute")
    def test_create_pool(self, mock_execute):
        valid_data = {
            "name": "Test Pool",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
        }
        response = self.client.post(factories.PoolFactory.get_list_url(), valid_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.PoolCreateExecutor.execute")
    def test_create_pool_with_source_ip_port_algorithm_succeeds(self, mock_execute):
        valid_data = {
            "name": "Test Pool",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "lb_algorithm": "SOURCE_IP_PORT",
        }
        response = self.client.post(factories.PoolFactory.get_list_url(), valid_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    def test_create_pool_with_unsupported_algorithm_for_ovn_provider_fails(self):
        valid_data = {
            "name": "Test Pool",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "lb_algorithm": "ROUND_ROBIN",
        }
        response = self.client.post(factories.PoolFactory.get_list_url(), valid_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("lb_algorithm", response.data)

    def test_create_fails_when_load_balancer_not_provisioned(self):
        self.load_balancer.backend_id = None
        self.load_balancer.save()
        valid_data = {
            "name": "Test Pool",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
        }
        response = self.client.post(factories.PoolFactory.get_list_url(), valid_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be provisioned", str(response.data))


class PoolDeleteTest(BasePoolTest):
    @mock.patch("waldur_openstack.executors.PoolDeleteExecutor.execute")
    def test_delete_pool(self, mock_execute):
        pool = factories.PoolFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.delete(factories.PoolFactory.get_url(pool))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()


class PoolUpdateTest(BasePoolTest):
    @mock.patch("waldur_openstack.executors.PoolUpdateExecutor.execute")
    def test_update_pool_name(self, mock_execute):
        pool = factories.PoolFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.patch(
            factories.PoolFactory.get_url(pool),
            {"name": "Updated Pool Name"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute.assert_called_once()


class BasePoolMemberTest(BaseLoadBalancerTest):
    def setUp(self) -> None:
        super().setUp()
        self.pool = factories.PoolFactory(
            load_balancer=factories.LoadBalancerFactory(
                tenant=self.fixture.tenant,
                project=self.fixture.project,
                service_settings=self.fixture.settings,
                backend_id="lb_backend_123",
                state=CoreStates.OK,
            ),
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="pool_backend_123",
            state=CoreStates.OK,
        )


class PoolMemberListTest(BasePoolMemberTest):
    def test_list_pool_members(self):
        member = factories.PoolMemberFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.get(factories.PoolMemberFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], member.name)
        self.assertEqual(response.data[0]["address"], str(member.address))
        self.assertEqual(response.data[0]["protocol_port"], member.protocol_port)


class PoolMemberCreateTest(BasePoolMemberTest):
    @mock.patch("waldur_openstack.executors.PoolMemberCreateExecutor.execute")
    def test_create_pool_member(self, mock_execute):
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "address": "192.168.1.10",
            "protocol_port": 80,
            "subnet": factories.SubNetFactory.get_url(self.fixture.subnet),
        }
        response = self.client.post(
            factories.PoolMemberFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    def test_create_fails_when_pool_not_provisioned(self):
        self.pool.backend_id = None
        self.pool.save()
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "address": "192.168.1.10",
            "protocol_port": 80,
            "subnet": factories.SubNetFactory.get_url(self.fixture.subnet),
        }
        response = self.client.post(
            factories.PoolMemberFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be provisioned", str(response.data))

    def test_create_requires_subnet(self):
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "address": "192.168.1.10",
            "protocol_port": 80,
        }
        response = self.client.post(
            factories.PoolMemberFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_rejects_subnet_from_other_tenant(self):
        other_tenant = factories.TenantFactory(service_settings=self.fixture.settings)
        foreign_network = factories.NetworkFactory(
            tenant=other_tenant,
            project=other_tenant.project,
            service_settings=self.fixture.settings,
        )
        foreign_subnet = factories.SubNetFactory(
            network=foreign_network,
            tenant=other_tenant,
            project=other_tenant.project,
            service_settings=self.fixture.settings,
            backend_id="foreign_subnet_backend_id",
        )
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "address": "192.168.1.10",
            "protocol_port": 80,
            "subnet": factories.SubNetFactory.get_url(foreign_subnet),
        }
        response = self.client.post(
            factories.PoolMemberFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class PoolMemberDeleteTest(BasePoolMemberTest):
    @mock.patch("waldur_openstack.executors.PoolMemberDeleteExecutor.execute")
    def test_delete_pool_member(self, mock_execute):
        member = factories.PoolMemberFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.delete(factories.PoolMemberFactory.get_url(member))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()


class PoolMemberUpdateTest(BasePoolMemberTest):
    @mock.patch("waldur_openstack.executors.PoolMemberUpdateExecutor.execute")
    def test_update_pool_member_name(self, mock_execute):
        member = factories.PoolMemberFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.patch(
            factories.PoolMemberFactory.get_url(member),
            {"name": "Updated Member Name"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute.assert_called_once()


class BaseHealthMonitorTest(BaseLoadBalancerTest):
    def setUp(self) -> None:
        super().setUp()
        self.pool = factories.PoolFactory(
            load_balancer=factories.LoadBalancerFactory(
                tenant=self.fixture.tenant,
                project=self.fixture.project,
                service_settings=self.fixture.settings,
                backend_id="lb_backend_123",
                state=CoreStates.OK,
            ),
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="pool_backend_123",
            state=CoreStates.OK,
        )


class HealthMonitorListTest(BaseHealthMonitorTest):
    def test_list_health_monitors(self):
        hm = factories.HealthMonitorFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.get(factories.HealthMonitorFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], hm.name)
        self.assertEqual(response.data[0]["type"], hm.monitor_type)
        self.assertEqual(response.data[0]["delay"], hm.delay)


class HealthMonitorCreateTest(BaseHealthMonitorTest):
    @mock.patch("waldur_openstack.executors.HealthMonitorCreateExecutor.execute")
    def test_create_health_monitor(self, mock_execute):
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "type": "TCP",
            "delay": 10,
            "timeout": 5,
            "max_retries": 3,
        }
        response = self.client.post(
            factories.HealthMonitorFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    def test_create_fails_when_pool_not_provisioned(self):
        self.pool.backend_id = None
        self.pool.save()
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "type": "TCP",
            "delay": 10,
            "timeout": 5,
            "max_retries": 3,
        }
        response = self.client.post(
            factories.HealthMonitorFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be provisioned", str(response.data))

    def test_create_fails_when_pool_already_has_health_monitor(self):
        factories.HealthMonitorFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        valid_data = {
            "pool": factories.PoolFactory.get_url(self.pool),
            "type": "TCP",
            "delay": 10,
            "timeout": 5,
            "max_retries": 3,
        }
        response = self.client.post(
            factories.HealthMonitorFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already exists", str(response.data))


class HealthMonitorDeleteTest(BaseHealthMonitorTest):
    @mock.patch("waldur_openstack.executors.HealthMonitorDeleteExecutor.execute")
    def test_delete_health_monitor(self, mock_execute):
        hm = factories.HealthMonitorFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.delete(factories.HealthMonitorFactory.get_url(hm))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()


class HealthMonitorUpdateTest(BaseHealthMonitorTest):
    @mock.patch("waldur_openstack.executors.HealthMonitorUpdateExecutor.execute")
    def test_update_health_monitor_delay(self, mock_execute):
        hm = factories.HealthMonitorFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.patch(
            factories.HealthMonitorFactory.get_url(hm),
            {"delay": 15},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute.assert_called_once()


class BaseListenerTest(BaseLoadBalancerTest):
    def setUp(self) -> None:
        super().setUp()
        self.load_balancer = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="lb_backend_123",
            state=CoreStates.OK,
        )


class ListenerListTest(BaseListenerTest):
    def test_list_listeners(self):
        listener = factories.ListenerFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.get(factories.ListenerFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], listener.name)
        self.assertEqual(response.data[0]["protocol"], listener.protocol)
        self.assertEqual(response.data[0]["protocol_port"], listener.protocol_port)


class ListenerCreateTest(BaseListenerTest):
    @mock.patch("waldur_openstack.executors.ListenerCreateExecutor.execute")
    def test_create_listener(self, mock_execute):
        valid_data = {
            "name": "Test Listener",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "protocol_port": 80,
        }
        response = self.client.post(
            factories.ListenerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_execute.assert_called_once()

    def test_create_fails_when_load_balancer_not_provisioned(self):
        self.load_balancer.backend_id = None
        self.load_balancer.save()
        valid_data = {
            "name": "Test Listener",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "protocol_port": 80,
        }
        response = self.client.post(
            factories.ListenerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be provisioned", str(response.data))

    def test_create_listener_with_default_pool(self):
        pool = factories.PoolFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        valid_data = {
            "name": "Listener With Pool",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "protocol_port": 8080,
            "default_pool": factories.PoolFactory.get_url(pool),
        }
        response = self.client.post(
            factories.ListenerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        listener = models.Listener.objects.get(name="Listener With Pool")
        self.assertEqual(listener.default_pool_id, pool.id)

    def test_create_listener_rejects_default_pool_from_other_load_balancer(self):
        other_lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="lb_backend_other",
            state=CoreStates.OK,
        )
        foreign_pool = factories.PoolFactory(
            load_balancer=other_lb,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        valid_data = {
            "name": "Bad Pool Ref",
            "load_balancer": factories.LoadBalancerFactory.get_url(self.load_balancer),
            "protocol": "TCP",
            "protocol_port": 80,
            "default_pool": factories.PoolFactory.get_url(foreign_pool),
        }
        response = self.client.post(
            factories.ListenerFactory.get_list_url(), valid_data
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("same load balancer", str(response.data))


class ListenerDeleteTest(BaseListenerTest):
    @mock.patch("waldur_openstack.executors.ListenerDeleteExecutor.execute")
    def test_delete_listener(self, mock_execute):
        listener = factories.ListenerFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.delete(factories.ListenerFactory.get_url(listener))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()


class ListenerUpdateTest(BaseListenerTest):
    @mock.patch("waldur_openstack.executors.ListenerUpdateExecutor.execute")
    def test_update_listener_name(self, mock_execute):
        listener = factories.ListenerFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        response = self.client.patch(
            factories.ListenerFactory.get_url(listener),
            {"name": "Updated Listener Name"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute.assert_called_once()


class LoadBalancerPullTest(BaseLoadBalancerTest):
    def setUp(self):
        super().setUp()
        self.lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        self.url = factories.LoadBalancerFactory.get_url(self.lb, action="pull")

    @mock.patch("waldur_openstack.executors.LoadBalancerPullExecutor.execute")
    def test_pull_load_balancer_in_ok_state(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.LoadBalancerPullExecutor.execute")
    def test_pull_load_balancer_in_erred_state(self, mock_execute):
        self.lb.state = CoreStates.ERRED
        self.lb.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_pull_load_balancer_in_updating_state_is_rejected(self):
        self.lb.state = CoreStates.UPDATING
        self.lb.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_pull_load_balancer_in_creating_state_is_rejected(self):
        self.lb.state = CoreStates.CREATING
        self.lb.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)


class PoolPullTest(BasePoolTest):
    def setUp(self):
        super().setUp()
        self.pool = factories.PoolFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        self.url = factories.PoolFactory.get_url(self.pool, action="pull")

    @mock.patch("waldur_openstack.executors.PoolPullExecutor.execute")
    def test_pull_pool_in_ok_state(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.PoolPullExecutor.execute")
    def test_pull_pool_in_erred_state(self, mock_execute):
        self.pool.state = CoreStates.ERRED
        self.pool.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_pull_pool_in_updating_state_is_rejected(self):
        self.pool.state = CoreStates.UPDATING
        self.pool.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.PoolPullExecutor.execute")
    def test_pull_pool_passes_load_balancer_to_executor(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        _, kwargs = mock_execute.call_args
        self.assertIn("serialized_load_balancer", kwargs)


class ListenerPullTest(BaseListenerTest):
    def setUp(self):
        super().setUp()
        self.listener = factories.ListenerFactory(
            load_balancer=self.load_balancer,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        self.url = factories.ListenerFactory.get_url(self.listener, action="pull")

    @mock.patch("waldur_openstack.executors.ListenerPullExecutor.execute")
    def test_pull_listener_in_ok_state(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.ListenerPullExecutor.execute")
    def test_pull_listener_in_erred_state(self, mock_execute):
        self.listener.state = CoreStates.ERRED
        self.listener.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_pull_listener_in_updating_state_is_rejected(self):
        self.listener.state = CoreStates.UPDATING
        self.listener.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.ListenerPullExecutor.execute")
    def test_pull_listener_passes_load_balancer_and_tenant_to_executor(
        self, mock_execute
    ):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        _, kwargs = mock_execute.call_args
        self.assertIn("serialized_load_balancer", kwargs)
        self.assertIn("serialized_tenant", kwargs)


class PoolMemberPullTest(BasePoolMemberTest):
    def setUp(self):
        super().setUp()
        self.member = factories.PoolMemberFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        self.url = factories.PoolMemberFactory.get_url(self.member, action="pull")

    @mock.patch("waldur_openstack.executors.PoolMemberPullExecutor.execute")
    def test_pull_pool_member_in_ok_state(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.PoolMemberPullExecutor.execute")
    def test_pull_pool_member_in_erred_state(self, mock_execute):
        self.member.state = CoreStates.ERRED
        self.member.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_pull_pool_member_in_updating_state_is_rejected(self):
        self.member.state = CoreStates.UPDATING
        self.member.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.PoolMemberPullExecutor.execute")
    def test_pull_pool_member_passes_pool_and_load_balancer_to_executor(
        self, mock_execute
    ):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        _, kwargs = mock_execute.call_args
        self.assertIn("serialized_pool", kwargs)
        self.assertIn("serialized_load_balancer", kwargs)


class HealthMonitorPullTest(BaseHealthMonitorTest):
    def setUp(self):
        super().setUp()
        self.hm = factories.HealthMonitorFactory(
            pool=self.pool,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            state=CoreStates.OK,
        )
        self.url = factories.HealthMonitorFactory.get_url(self.hm, action="pull")

    @mock.patch("waldur_openstack.executors.HealthMonitorPullExecutor.execute")
    def test_pull_health_monitor_in_ok_state(self, mock_execute):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    @mock.patch("waldur_openstack.executors.HealthMonitorPullExecutor.execute")
    def test_pull_health_monitor_in_erred_state(self, mock_execute):
        self.hm.state = CoreStates.ERRED
        self.hm.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_pull_health_monitor_in_updating_state_is_rejected(self):
        self.hm.state = CoreStates.UPDATING
        self.hm.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @mock.patch("waldur_openstack.executors.HealthMonitorPullExecutor.execute")
    def test_pull_health_monitor_passes_pool_and_load_balancer_to_executor(
        self, mock_execute
    ):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        _, kwargs = mock_execute.call_args
        self.assertIn("serialized_pool", kwargs)
        self.assertIn("serialized_load_balancer", kwargs)


class OctaviaAvailabilityGuardTest(test.APITestCase):
    """Test that OctaviaClient raises a clear error when Octavia is not available."""

    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant

    @mock.patch.object(OctaviaClient, "_get_connection")
    def test_connection_raises_when_octavia_not_available(self, mock_conn):
        mock_conn.return_value.session.get_endpoint.return_value = None
        client = OctaviaClient(self.tenant)
        with self.assertRaises(OpenStackBackendError) as ctx:
            _ = client.connection
        self.assertIn("not available", str(ctx.exception))

    @mock.patch.object(OctaviaClient, "_get_connection")
    def test_connection_succeeds_when_octavia_available(self, mock_conn):
        mock_conn.return_value.session.get_endpoint.return_value = (
            "https://octavia.example.com"
        )
        mock_conn.return_value.load_balancer = mock.MagicMock()
        client = OctaviaClient(self.tenant)
        self.assertIsNotNone(client.connection)

    @mock.patch.object(OctaviaClient, "_get_connection")
    def test_catalog_lookup_uses_connection_interface_and_region(self, mock_conn):
        conn = mock_conn.return_value
        conn.config.get_interface.return_value = "internal"
        conn.config.get_region_name.return_value = "RegionTwo"
        conn.session.get_endpoint.return_value = "https://octavia.example.com"
        self.assertTrue(OctaviaClient(self.tenant).is_available())
        conn.session.get_endpoint.assert_called_once_with(
            service_type="load-balancer",
            interface="internal",
            region_name="RegionTwo",
        )

    @mock.patch.object(OctaviaClient, "_get_connection")
    def test_missing_catalog_entry_is_not_available(self, mock_conn):
        mock_conn.return_value.session.get_endpoint.side_effect = (
            keystone_exceptions.EndpointNotFound()
        )
        self.assertFalse(OctaviaClient(self.tenant).is_available())
        mock_conn.return_value.has_service.assert_not_called()

    @mock.patch.object(OctaviaClient, "_get_connection")
    def test_create_load_balancer_fails_when_octavia_not_available(self, mock_conn):
        mock_conn.return_value.session.get_endpoint.return_value = None
        client = OctaviaClient(self.tenant)
        lb = factories.LoadBalancerFactory(
            tenant=self.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        with self.assertRaises(OpenStackBackendError):
            client.create_load_balancer(lb)

    @mock.patch("waldur_openstack.octavia.Connection")
    @mock.patch("waldur_openstack.octavia.create_session")
    def test_get_connection_builds_from_session_not_global_verify(
        self, mock_create_session, mock_connection
    ):
        # Regression guard for issue #66 Defect 2: the Octavia connection must be
        # built from an explicit keystoneauth session (create_session), never via
        # openstack_sdk.connect(verify=...) whose _OpenStackCloudMixin installs a
        # process-global InsecureRequestWarning filter that silences the warning
        # for the whole worker.
        self.tenant.backend_id = "tenant-backend-id"
        self.tenant.save()
        client = OctaviaClient(self.tenant)

        connection = client._get_connection()

        credentials = mock_create_session.call_args.args[0]
        self.assertEqual(credentials["project_id"], "tenant-backend-id")
        self.assertNotIn("project_name", credentials)
        self.assertIs(
            mock_connection.call_args.kwargs["session"],
            mock_create_session.return_value,
        )
        self.assertIs(connection, mock_connection.return_value)


class LoadBalancerVipAddressFamilyTest(BaseLoadBalancerTest):
    def setUp(self):
        super().setUp()
        self.ipv4_subnet = self.fixture.subnet
        self.ipv4_subnet.cidr = "192.168.42.0/24"
        self.ipv4_subnet.ip_version = 4
        self.ipv4_subnet.save()
        self.ipv6_subnet = factories.SubNetFactory(
            network=self.fixture.network,
            tenant=self.fixture.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            state=CoreStates.OK,
            backend_id="ipv6_subnet_backend_id",
            cidr="2001:db8:42::/64",
            ip_version=6,
        )

    @mock.patch("waldur_openstack.executors.LoadBalancerCreateExecutor.execute")
    def _create(self, subnet, vip_address, mock_execute):
        payload = {
            "name": "Test LB",
            "tenant": factories.TenantFactory.get_url(self.fixture.tenant),
            "vip_subnet": factories.SubNetFactory.get_url(subnet),
        }
        if vip_address is not None:
            payload["vip_address"] = vip_address
        return self.client.post(factories.LoadBalancerFactory.get_list_url(), payload)

    def test_ipv6_vip_on_ipv6_subnet_is_accepted_and_stored(self):
        response = self._create(self.ipv6_subnet, "2001:db8:42::10")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        lb = models.LoadBalancer.objects.get(name="Test LB")
        self.assertEqual(lb.vip_address, "2001:db8:42::10")

    def test_ipv4_vip_on_ipv4_subnet_is_accepted_and_stored(self):
        response = self._create(self.ipv4_subnet, "192.168.42.10")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        lb = models.LoadBalancer.objects.get(name="Test LB")
        self.assertEqual(lb.vip_address, "192.168.42.10")

    def test_vip_address_is_optional_on_ipv6_subnet(self):
        response = self._create(self.ipv6_subnet, None)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        lb = models.LoadBalancer.objects.get(name="Test LB")
        self.assertIsNone(lb.vip_address)

    def test_ipv4_vip_on_ipv6_subnet_is_refused(self):
        response = self._create(self.ipv6_subnet, "192.168.42.10")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("vip_address", response.data)

    def test_ipv6_vip_on_ipv4_subnet_is_refused(self):
        response = self._create(self.ipv4_subnet, "2001:db8:42::10")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("vip_address", response.data)

    def test_ipv6_vip_outside_subnet_is_refused(self):
        response = self._create(self.ipv6_subnet, "2001:db8:99::10")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("vip_address", response.data)

    def test_ipv4_vip_outside_subnet_is_refused(self):
        response = self._create(self.ipv4_subnet, "10.0.0.10")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("vip_address", response.data)

    def test_model_accepts_ipv6_vip_address(self):
        lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        field: Any = models.LoadBalancer._meta.get_field("vip_address")
        self.assertEqual(field.clean("2001:db8:42::10", lb), "2001:db8:42::10")
        self.assertEqual(field.clean("192.168.42.10", lb), "192.168.42.10")


class OctaviaLoadBalancerVipAddressTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.subnet = factories.SubNetFactory(
            network=self.fixture.network,
            tenant=self.fixture.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            backend_id="ipv6_subnet_backend_id",
            cidr="2001:db8:42::/64",
            ip_version=6,
        )
        self.lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_subnet=self.subnet,
        )
        self.backend_lb = mock.Mock(
            id=self.lb.backend_id,
            vip_address="2001:db8:42::10",
            vip_port_id=None,
            provisioning_status="ACTIVE",
            operating_status="ONLINE",
            provider="ovn",
        )
        patcher = mock.patch.object(
            OctaviaClient, "connection", new_callable=mock.PropertyMock
        )
        self.connection = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.connection.create_load_balancer.return_value = self.backend_lb
        self.connection.wait_for_load_balancer.return_value = self.backend_lb
        self.connection.get_load_balancer.return_value = self.backend_lb

    def test_requested_vip_address_is_sent_to_octavia(self):
        self.lb.vip_address = "2001:db8:42::10"
        self.lb.save()

        OctaviaClient(self.fixture.tenant).create_load_balancer(self.lb)

        kwargs = self.connection.create_load_balancer.call_args.kwargs
        self.assertEqual(kwargs["vip_address"], "2001:db8:42::10")
        self.assertEqual(kwargs["vip_subnet_id"], "ipv6_subnet_backend_id")

    def test_vip_address_is_left_to_octavia_when_not_requested(self):
        OctaviaClient(self.fixture.tenant).create_load_balancer(self.lb)

        kwargs = self.connection.create_load_balancer.call_args.kwargs
        self.assertNotIn("vip_address", kwargs)
        self.lb.refresh_from_db()
        self.assertEqual(self.lb.vip_address, "2001:db8:42::10")

    def test_pull_stores_ipv6_vip_address(self):
        OctaviaClient(self.fixture.tenant).pull_load_balancer(self.lb)

        self.lb.refresh_from_db()
        self.assertEqual(self.lb.vip_address, "2001:db8:42::10")
        self.assertEqual(self.lb.provisioning_status, "ACTIVE")


class LoadBalancerAttachFloatingIPAddressFamilyTest(BaseLoadBalancerTest):
    """Floating IPs are IPv4; Neutron can only associate one with a port that
    has an IPv4 address."""

    def setUp(self):
        super().setUp()
        self.vip_port = factories.PortFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            backend_id="vip_port_123",
            fixed_ips=[{"ip_address": "2001:db8:42::10", "subnet_id": "v6"}],
        )
        self.lb = factories.LoadBalancerFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_port=self.vip_port,
            vip_address="2001:db8:42::10",
            state=CoreStates.OK,
        )
        self.fip = factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )

    @mock.patch(
        "waldur_openstack.executors.LoadBalancerAttachFloatingIPExecutor.execute"
    )
    def _attach(self, mock_execute):
        response = self.client.post(
            factories.LoadBalancerFactory.get_url(self.lb, "attach_floating_ip"),
            {"floating_ip": factories.FloatingIPFactory.get_url(self.fip)},
        )
        return response, mock_execute

    def test_ipv6_only_vip_is_refused(self):
        response, mock_execute = self._attach()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no IPv4 address", str(response.data))
        mock_execute.assert_not_called()

    def test_vip_port_with_an_ipv4_address_is_accepted(self):
        self.vip_port.fixed_ips = [
            {"ip_address": "192.168.42.10", "subnet_id": "v4"},
            {"ip_address": "2001:db8:42::10", "subnet_id": "v6"},
        ]
        self.vip_port.save()

        response, mock_execute = self._attach()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_execute.assert_called_once()

    def test_vip_address_decides_when_the_port_has_no_fixed_ips(self):
        self.vip_port.fixed_ips = []
        self.vip_port.save()

        response, mock_execute = self._attach()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_execute.assert_not_called()


class PoolMemberAddressTest(BasePoolMemberTest):
    def setUp(self):
        super().setUp()
        self.ipv4_subnet = self.fixture.subnet
        self.ipv4_subnet.cidr = "192.168.1.0/24"
        self.ipv4_subnet.save()
        self.ipv6_subnet = factories.SubNetFactory(
            network=self.fixture.network,
            tenant=self.fixture.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            state=CoreStates.OK,
            backend_id="ipv6_subnet_backend_id",
            cidr="2001:db8:42::/64",
            ip_version=6,
        )

    @mock.patch("waldur_openstack.executors.PoolMemberCreateExecutor.execute")
    def _create(self, address, subnet, mock_execute):
        return self.client.post(
            factories.PoolMemberFactory.get_list_url(),
            {
                "pool": factories.PoolFactory.get_url(self.pool),
                "address": address,
                "protocol_port": 80,
                "subnet": factories.SubNetFactory.get_url(subnet),
            },
        )

    def test_ipv4_member_inside_its_subnet_is_accepted(self):
        response = self._create("192.168.1.10", self.ipv4_subnet)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_ipv6_member_inside_its_subnet_is_accepted(self):
        response = self._create("2001:db8:42::10", self.ipv6_subnet)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_member_outside_its_subnet_is_refused(self):
        response = self._create("10.0.0.10", self.ipv4_subnet)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("address", response.data)

    def test_ipv6_member_on_an_ipv4_subnet_is_refused(self):
        response = self._create("2001:db8:42::10", self.ipv4_subnet)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("address", response.data)

    def test_ipv4_member_on_an_ipv6_subnet_is_refused(self):
        response = self._create("192.168.1.10", self.ipv6_subnet)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("address", response.data)

    def test_member_on_a_subnet_without_a_known_cidr_is_not_checked(self):
        self.ipv4_subnet.cidr = ""
        self.ipv4_subnet.save()

        response = self._create("10.0.0.10", self.ipv4_subnet)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def _set_vip(self, vip_address, provider="ovn"):
        load_balancer = self.pool.load_balancer
        load_balancer.vip_address = vip_address
        load_balancer.provider = provider
        load_balancer.save()

    def test_ovn_member_of_the_other_family_than_the_vip_is_refused(self):
        self._set_vip("192.168.1.5")

        response = self._create("2001:db8:42::10", self.ipv6_subnet)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("mixing IP versions", str(response.data["address"]))

    def test_ovn_member_of_the_vip_family_is_accepted(self):
        self._set_vip("2001:db8:42::5")

        response = self._create("2001:db8:42::10", self.ipv6_subnet)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_other_providers_may_mix_ip_versions(self):
        self._set_vip("192.168.1.5", provider="amphora")

        response = self._create("2001:db8:42::10", self.ipv6_subnet)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class TenantLoadBalancersCleanupTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.load_balancer = factories.LoadBalancerFactory(
            tenant=self.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            vip_subnet=self.fixture.subnet,
            backend_id="lb_backend_id",
        )
        self.pool = factories.PoolFactory(load_balancer=self.load_balancer)
        factories.ListenerFactory(
            load_balancer=self.load_balancer, default_pool=self.pool
        )
        factories.HealthMonitorFactory(pool=self.pool)
        factories.PoolMemberFactory(pool=self.pool, subnet=self.fixture.subnet)
        self.backend = OpenStackBackend(self.fixture.settings)

        connection_patcher = mock.patch.object(
            OctaviaClient, "connection", new_callable=mock.PropertyMock
        )
        self.connection = connection_patcher.start().return_value
        self.addCleanup(connection_patcher.stop)
        availability_patcher = mock.patch.object(
            OctaviaClient, "is_available", return_value=True
        )
        self.mock_is_available = availability_patcher.start()
        self.addCleanup(availability_patcher.stop)

    def set_backend_load_balancers(self, *statuses):
        self.connection.load_balancers.return_value = [
            mock.Mock(id="lb_%s" % status.lower(), provisioning_status=status)
            for status in statuses
        ]

    def test_load_balancers_are_cleaned_up_before_networks(self):
        signature = executors.TenantDeleteExecutor.get_task_signature(
            self.tenant, core_utils.serialize_instance(self.tenant)
        )
        methods = [
            task.kwargs.get("backend_method") or task.kwargs.get("backend_check_method")
            for task in signature.tasks
        ]
        self.assertEqual(
            methods[1:6],
            [
                "are_tenant_load_balancers_settled",
                "delete_tenant_load_balancers",
                "are_all_tenant_load_balancers_deleted",
                "pull_tenant_load_balancers",
                "delete_tenant_floating_ips",
            ],
        )

    def test_failed_termination_saves_the_reason_on_the_tenant(self):
        serialized_tenant = core_utils.serialize_instance(self.tenant)

        signature = executors.TenantDeleteExecutor.get_failure_signature(
            self.tenant, serialized_tenant
        )

        self.assertEqual(signature.task, core_tasks.ErrorStateTransitionTask.name)
        self.assertFalse(signature.immutable)

    def test_forced_termination_still_deletes_the_tenant_row_on_failure(self):
        serialized_tenant = core_utils.serialize_instance(self.tenant)

        signature = executors.TenantDeleteExecutor.get_failure_signature(
            self.tenant, serialized_tenant, force=True
        )

        self.assertEqual(signature.task, core_tasks.DeletionTask.name)

    def test_load_balancers_being_created_or_updated_are_not_settled(self):
        self.set_backend_load_balancers("ACTIVE", "PENDING_CREATE")
        self.assertFalse(self.backend.are_tenant_load_balancers_settled(self.tenant))

        self.set_backend_load_balancers("ERROR", "PENDING_UPDATE")
        self.assertFalse(self.backend.are_tenant_load_balancers_settled(self.tenant))

    def test_load_balancers_are_settled_once_nothing_is_changing_them(self):
        self.set_backend_load_balancers("ACTIVE", "ERROR", "PENDING_DELETE")

        self.assertTrue(self.backend.are_tenant_load_balancers_settled(self.tenant))

    def test_settled_load_balancers_are_deleted_with_cascade(self):
        self.set_backend_load_balancers(
            "ACTIVE", "ERROR", "PENDING_CREATE", "PENDING_UPDATE", "PENDING_DELETE"
        )

        self.backend.delete_tenant_load_balancers(self.tenant)

        self.connection.load_balancers.assert_called_once_with(
            project_id=self.tenant.backend_id
        )
        self.assertEqual(
            self.connection.delete_load_balancer.call_args_list,
            [
                mock.call("lb_active", ignore_missing=True, cascade=True),
                mock.call("lb_error", ignore_missing=True, cascade=True),
            ],
        )

    def test_poll_deletes_load_balancer_once_it_settles(self):
        self.set_backend_load_balancers("PENDING_UPDATE")
        self.assertFalse(
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)
        )
        self.connection.delete_load_balancer.assert_not_called()

        self.set_backend_load_balancers("ACTIVE")
        self.assertFalse(
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)
        )
        self.connection.delete_load_balancer.assert_called_once_with(
            "lb_active", ignore_missing=True, cascade=True
        )

        self.set_backend_load_balancers()
        self.assertTrue(self.backend.are_all_tenant_load_balancers_deleted(self.tenant))

    def test_load_balancer_in_error_fails_the_poll(self):
        self.set_backend_load_balancers("PENDING_DELETE", "ERROR")

        with self.assertRaises(OpenStackBackendError):
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)

    def test_conflict_on_delete_is_left_to_the_poll(self):
        self.set_backend_load_balancers("ACTIVE")
        self.connection.delete_load_balancer.side_effect = (
            openstack_exceptions.ConflictException()
        )

        self.backend.delete_tenant_load_balancers(self.tenant)
        self.assertFalse(
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)
        )

        self.assertEqual(self.connection.delete_load_balancer.call_count, 2)

    def test_octavia_errors_are_raised_as_backend_errors(self):
        self.set_backend_load_balancers("ACTIVE")
        self.connection.delete_load_balancer.side_effect = (
            openstack_exceptions.BadRequestException()
        )
        with self.assertRaises(OpenStackBackendError):
            self.backend.delete_tenant_load_balancers(self.tenant)

        self.connection.load_balancers.side_effect = (
            keystone_exceptions.ConnectFailure()
        )
        with self.assertRaises(OpenStackBackendError):
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)

    def test_cleanup_fails_when_octavia_is_not_available_for_known_load_balancers(
        self,
    ):
        self.mock_is_available.return_value = False
        # The real property refuses the call when Octavia is not in the catalog.
        self.connection.load_balancers.side_effect = OpenStackBackendError(
            "Octavia load-balancer service is not available"
        )

        with self.assertRaises(OpenStackBackendError):
            self.backend.are_tenant_load_balancers_settled(self.tenant)
        with self.assertRaises(OpenStackBackendError):
            self.backend.delete_tenant_load_balancers(self.tenant)
        with self.assertRaises(OpenStackBackendError):
            self.backend.are_all_tenant_load_balancers_deleted(self.tenant)

    def test_cleanup_is_skipped_when_octavia_is_not_available_for_unknown_ones(
        self,
    ):
        self.mock_is_available.return_value = False
        # Never provisioned, so there is nothing to delete in Octavia.
        self.load_balancer.backend_id = None
        self.load_balancer.save()

        self.assertTrue(self.backend.are_tenant_load_balancers_settled(self.tenant))
        self.backend.delete_tenant_load_balancers(self.tenant)

        self.assertTrue(self.backend.are_all_tenant_load_balancers_deleted(self.tenant))
        self.connection.load_balancers.assert_not_called()

    def test_pull_after_cleanup_frees_the_subnet_of_pool_members(self):
        self.set_backend_load_balancers()

        self.backend.pull_tenant_load_balancers(self.tenant)

        self.assertFalse(models.PoolMember.objects.exists())
        self.fixture.subnet.delete()
        self.assertFalse(
            models.SubNet.objects.filter(pk=self.fixture.subnet.pk).exists()
        )

    def test_tenant_row_is_deleted_with_load_balancers(self):
        self.tenant.delete()

        self.assertFalse(models.Tenant.objects.filter(pk=self.tenant.pk).exists())
        for model in (
            models.LoadBalancer,
            models.Listener,
            models.Pool,
            models.PoolMember,
            models.HealthMonitor,
        ):
            self.assertFalse(model.objects.exists())

    def test_subnet_of_pool_member_cannot_be_deleted_alone(self):
        with self.assertRaises(RestrictedError):
            self.fixture.subnet.delete()

    def test_unlinking_subnet_of_pool_member_is_a_conflict(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.SubNetFactory.get_url(self.fixture.subnet, action="unlink")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(
            models.SubNet.objects.filter(pk=self.fixture.subnet.pk).exists()
        )

    def test_unlinking_subnet_of_several_pool_members_is_a_conflict(self):
        factories.PoolMemberFactory(pool=self.pool, subnet=self.fixture.subnet)
        self.client.force_authenticate(self.fixture.staff)
        url = factories.SubNetFactory.get_url(self.fixture.subnet, action="unlink")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            str(response.data["detail"]),
            "Cannot delete Subnet with existing pool members",
        )
