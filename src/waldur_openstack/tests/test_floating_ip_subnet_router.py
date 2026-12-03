"""Floating IPs come from the uplink of the router on the port's subnet.

A tenant stores one external network, but a subnet can sit on several routers
with different uplinks: an internal router on the subnet's gateway IP with the
internet uplink, and a second router on another address with a point-to-point
uplink. When the tenant's stored network is the point-to-point one, a floating
IP taken from it either fails once that pool runs out or answers on an address
the instance cannot reply from, since its default route goes through the other
router.
"""

from unittest import mock

from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_openstack import models
from waldur_openstack.backend import OpenStackBackend
from waldur_openstack.serializers import _connect_floating_ip_to_instance
from waldur_openstack.utils import (
    get_designated_external_network,
    get_subnet_external_network_id,
)

from . import factories, fixtures

GATEWAY_IP = "192.168.10.1"
SIDE_ROUTER_IP = "192.168.10.10"
INTERNET_NETWORK_ID = "0e5a8b7e-1d6c-4a3f-9b2e-000000000001"
P2P_NETWORK_ID = "0e5a8b7e-1d6c-4a3f-9b2e-000000000002"
OTHER_NETWORK_ID = "0e5a8b7e-1d6c-4a3f-9b2e-000000000003"


class SubnetOnTwoRoutersMixin:
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.external_network_ref = None
        self.tenant.save()

        self.subnet = self.fixture.subnet
        self.subnet.backend_id = "subnet-backend-id"
        self.subnet.gateway_ip = GATEWAY_IP
        self.subnet.save()

        # The side router sorts first by backend id, so neither the order of a
        # listing nor the lowest id can be what picks the gateway router.
        self.side_router = self._router("a-side-router", P2P_NETWORK_ID, SIDE_ROUTER_IP)
        self.main_router = self._router(
            "b-main-router", INTERNET_NETWORK_ID, GATEWAY_IP
        )

        self.instance = self.fixture.instance
        self.instance_port = factories.PortFactory(
            instance=self.instance,
            subnet=self.subnet,
            network=self.fixture.network,
            tenant=self.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )

    def _router(self, backend_id, external_network_id, ip_address):
        router = factories.RouterFactory(
            tenant=self.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            backend_id=backend_id,
            external_network_id=external_network_id,
        )
        port = factories.PortFactory(
            tenant=self.tenant,
            network=self.fixture.network,
            subnet=self.subnet,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            device_owner="network:router_interface",
            device_id=backend_id,
            fixed_ips=[{"subnet_id": self.subnet.backend_id, "ip_address": ip_address}],
        )
        router.ports.add(port)
        return router

    def _free_floating_ip(self, network_id):
        return factories.FloatingIPFactory(
            tenant=self.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            backend_network_id=network_id,
            state=CoreStates.OK,
        )


class ResolveSubnetExternalNetworkTest(SubnetOnTwoRoutersMixin, test.APITestCase):
    def test_the_router_on_the_gateway_ip_decides(self):
        self.assertEqual(
            get_subnet_external_network_id(self.subnet, self.tenant),
            INTERNET_NETWORK_ID,
        )

    def test_without_a_gateway_router_the_tenant_network_is_kept_when_reachable(self):
        self.subnet.gateway_ip = None
        self.subnet.save()

        self.assertEqual(
            get_subnet_external_network_id(self.subnet, self.tenant), P2P_NETWORK_ID
        )

    def test_without_a_gateway_router_the_recorded_router_is_next(self):
        self.subnet.gateway_ip = None
        self.subnet.router = self.main_router
        self.subnet.save()
        self.tenant.external_network_id = OTHER_NETWORK_ID
        self.tenant.save()

        self.assertEqual(
            get_subnet_external_network_id(self.subnet, self.tenant),
            INTERNET_NETWORK_ID,
        )

    def test_a_subnet_on_no_router_uses_the_tenant_network(self):
        models.Router.objects.filter(tenant=self.tenant).delete()

        self.assertEqual(
            get_subnet_external_network_id(self.subnet, self.tenant), P2P_NETWORK_ID
        )

    def test_routers_without_an_uplink_do_not_count(self):
        models.Router.objects.filter(tenant=self.tenant).update(external_network_id="")

        self.assertEqual(
            get_subnet_external_network_id(self.subnet, self.tenant), P2P_NETWORK_ID
        )


class ConnectFloatingIPTest(SubnetOnTwoRoutersMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id=INTERNET_NETWORK_ID,
            is_shared=True,
        )

    def test_a_new_floating_ip_is_on_the_gateway_routers_uplink(self):
        floating_ip = _connect_floating_ip_to_instance(None, self.subnet, self.instance)

        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)
        self.assertEqual(floating_ip.backend_id, "")

    def test_a_free_floating_ip_on_that_uplink_is_reused(self):
        free = self._free_floating_ip(INTERNET_NETWORK_ID)

        floating_ip = _connect_floating_ip_to_instance(None, self.subnet, self.instance)

        self.assertEqual(floating_ip, free)

    def test_a_free_floating_ip_on_the_tenant_network_is_not_reused(self):
        on_p2p = self._free_floating_ip(P2P_NETWORK_ID)

        floating_ip = _connect_floating_ip_to_instance(None, self.subnet, self.instance)

        self.assertNotEqual(floating_ip, on_p2p)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)


class UpdateInstanceFloatingIPsTest(SubnetOnTwoRoutersMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        # The internet uplink is offered to consumers; the tenant's own network
        # needs no such row, the provider assigned it.
        self.internet_network = factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id=INTERNET_NETWORK_ID,
            is_shared=True,
        )
        self.client.force_authenticate(self.fixture.admin)
        self.url = factories.InstanceFactory.get_url(
            self.instance, action="update_floating_ips"
        )
        self.subnet_url = factories.SubNetFactory.get_url(self.subnet)

    def _post(self, **floating_ip):
        return self.client.post(
            self.url,
            {"floating_ips": [{"subnet": self.subnet_url, **floating_ip}]},
        )

    def test_a_new_floating_ip_is_requested_from_the_gateway_routers_uplink(self):
        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_a_floating_ip_on_either_routers_uplink_is_accepted(self):
        on_p2p = self._free_floating_ip(P2P_NETWORK_ID)

        response = self._post(url=factories.FloatingIPFactory.get_url(on_p2p))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def test_whether_an_existing_floating_ip_is_reachable_is_left_to_neutron(self):
        """Waldur's router gateways are only as fresh as the last pull, so a
        gateway changed outside Waldur must not block a valid association."""
        elsewhere = self._free_floating_ip(OTHER_NETWORK_ID)

        response = self._post(url=factories.FloatingIPFactory.get_url(elsewhere))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def test_a_provider_internal_uplink_is_not_reached_through_the_subnet(self):
        """A consumer cannot choose a non-shared pool explicitly, so attaching a
        subnet to a router with such an uplink must not reach it either."""
        self.internet_network.is_shared = False
        self.internet_network.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_a_non_shared_uplink_that_is_the_clouds_default_is_used(self):
        """External networks are usually not shared in Neutron -- sharing
        would let every project put ports on them -- so the provider's default
        counts as designated."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_a_non_shared_uplink_that_is_the_organizations_default_is_used(self):
        self.internet_network.is_shared = False
        self.internet_network.save()
        factories.CustomerOpenStackFactory(
            settings=self.fixture.settings,
            customer=self.fixture.customer,
            external_network_id=INTERNET_NETWORK_ID,
        )

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_a_non_shared_uplink_that_is_no_default_is_still_skipped(self):
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.fixture.settings.options["external_network_id"] = OTHER_NETWORK_ID
        self.fixture.settings.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_the_organizations_default_replaces_the_clouds(self):
        """A provider that moved an organization to another network keeps it
        off the cloud's default pool."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        # The tenant's own network by catalog reference: a legacy id alone
        # loses to the cloud default's catalog row in get_external_network.
        self.tenant.external_network_ref = factories.ExternalNetworkFactory(
            settings=self.fixture.settings, backend_id=P2P_NETWORK_ID, is_shared=False
        )
        self.tenant.save()
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()
        factories.CustomerOpenStackFactory(
            settings=self.fixture.settings,
            customer=self.fixture.customer,
            external_network_id=OTHER_NETWORK_ID,
        )

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_an_organizations_legacy_default_replaces_the_clouds_too(self):
        """Even when the tenant has only a legacy id and the cloud's default is
        in the catalog -- where get_external_network would fall through to
        the cloud's -- the organization's override keeps it off that pool."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()
        factories.CustomerOpenStackFactory(
            settings=self.fixture.settings,
            customer=self.fixture.customer,
            external_network_id=OTHER_NETWORK_ID,
        )

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_a_tenant_pinned_to_its_own_network_may_use_the_clouds_default(self):
        """The layout this was built for: the tenant is bound to the
        point-to-point network, and the router on the subnet's gateway
        uplinks to the cloud's default, the provider's general pool."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.tenant.external_network_ref = factories.ExternalNetworkFactory(
            settings=self.fixture.settings, backend_id=P2P_NETWORK_ID, is_shared=False
        )
        self.tenant.save()
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_the_organizations_catalog_reference_wins_over_its_legacy_id(self):
        self.internet_network.is_shared = False
        self.internet_network.save()
        factories.CustomerOpenStackFactory(
            settings=self.fixture.settings,
            customer=self.fixture.customer,
            external_network_id=OTHER_NETWORK_ID,
            external_network_ref=self.internet_network,
        )

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_a_consumer_can_name_the_clouds_default_even_if_not_shared(self):
        """Whatever the automatic choice may use, naming it is allowed too."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()

        response = self._post(external_network=INTERNET_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def test_the_automatic_choice_does_not_depend_on_who_asks(self):
        """A marketplace order is validated as the consumer and executed as
        whoever approves it, so staff get the same automatic choice."""
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.client.force_authenticate(self.fixture.staff)

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_staff_can_name_a_provider_internal_uplink(self):
        self.internet_network.is_shared = False
        self.internet_network.save()
        self.client.force_authenticate(self.fixture.staff)

        response = self._post(external_network=INTERNET_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_an_existing_floating_ip_needs_no_external_network(self):
        self.tenant.external_network_id = ""
        self.tenant.save()
        self.fixture.settings.options.pop("external_network_id", None)
        self.fixture.settings.save()
        models.Router.objects.filter(tenant=self.tenant).update(external_network_id="")
        existing = self._free_floating_ip(P2P_NETWORK_ID)

        response = self._post(url=factories.FloatingIPFactory.get_url(existing))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        existing.refresh_from_db()
        self.assertEqual(existing.port, self.instance_port)

    def test_a_blank_external_network_means_none_chosen(self):
        response = self._post(external_network="")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_the_tenant_needs_no_external_network_of_its_own(self):
        self.tenant.external_network_id = ""
        self.tenant.save()
        self.fixture.settings.options.pop("external_network_id", None)
        self.fixture.settings.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def _shared_external_network(self, backend_id):
        return factories.ExternalNetworkFactory(
            settings=self.fixture.settings, backend_id=backend_id, is_shared=True
        )

    def test_the_caller_can_choose_the_side_routers_uplink(self):
        self._shared_external_network(P2P_NETWORK_ID)

        response = self._post(external_network=P2P_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        floating_ip = models.FloatingIP.objects.get(port=self.instance_port)
        self.assertEqual(floating_ip.backend_network_id, P2P_NETWORK_ID)

    def test_a_network_no_router_of_the_subnet_reaches_cannot_be_chosen(self):
        self._shared_external_network(OTHER_NETWORK_ID)

        response = self._post(external_network=OTHER_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("floating_ips", response.data)

    def test_a_provider_internal_uplink_cannot_be_chosen_by_a_consumer(self):
        self.internet_network.is_shared = False
        self.internet_network.save()

        response = self._post(external_network=INTERNET_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not available to you", str(response.data))

    def test_the_tenants_own_network_can_be_chosen_even_if_not_shared(self):
        """The provider assigned it; the automatic choice uses it too."""
        factories.ExternalNetworkFactory(
            settings=self.fixture.settings, backend_id=P2P_NETWORK_ID, is_shared=False
        )

        response = self._post(external_network=P2P_NETWORK_ID)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def test_a_network_cannot_be_chosen_for_an_existing_floating_ip(self):
        self._shared_external_network(P2P_NETWORK_ID)
        on_p2p = self._free_floating_ip(P2P_NETWORK_ID)

        response = self._post(
            url=factories.FloatingIPFactory.get_url(on_p2p),
            external_network=P2P_NETWORK_ID,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@mock.patch("waldur_openstack.executors.FloatingIPCreateExecutor.execute")
class TenantCreateFloatingIPWithRouterTest(SubnetOnTwoRoutersMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id=INTERNET_NETWORK_ID,
            is_shared=True,
        )
        self.client.force_authenticate(self.fixture.owner)
        self.url = factories.TenantFactory.get_url(self.tenant, "create_floating_ip")

    def test_the_floating_ip_is_on_the_routers_uplink(self, executor):
        response = self.client.post(
            self.url, {"router": factories.RouterFactory.get_url(self.main_router)}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        floating_ip = models.FloatingIP.objects.get(uuid=response.data["uuid"])
        self.assertEqual(floating_ip.backend_network_id, INTERNET_NETWORK_ID)

    def test_the_tenant_network_is_left_alone(self, executor):
        self.client.post(
            self.url, {"router": factories.RouterFactory.get_url(self.main_router)}
        )

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, P2P_NETWORK_ID)

    def test_a_router_on_the_tenants_own_non_shared_network_is_accepted(self, executor):
        """The provider assigned that network to the tenant."""
        factories.ExternalNetworkFactory(
            settings=self.fixture.settings, backend_id=P2P_NETWORK_ID, is_shared=False
        )
        self.client.force_authenticate(self.fixture.admin)

        response = self.client.post(
            self.url, {"router": factories.RouterFactory.get_url(self.side_router)}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_without_a_router_the_tenant_network_is_used_as_before(self, executor):
        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        floating_ip = models.FloatingIP.objects.get(uuid=response.data["uuid"])
        self.assertEqual(floating_ip.backend_network_id, "")


@mock.patch("waldur_openstack.backend.get_tenant_session")
@mock.patch("waldur_openstack.backend.get_neutron_client")
class BackendCreateFloatingIPTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.save()
        self.backend = OpenStackBackend(self.tenant.service_settings)

    def _create(self, get_client, backend_network_id):
        floating_ip = factories.FloatingIPFactory(
            tenant=self.tenant, backend_id="", backend_network_id=backend_network_id
        )
        client = get_client.return_value
        client.create_floatingip.side_effect = lambda body: {
            "floatingip": {
                "id": "fip-backend-id",
                "status": "DOWN",
                "floating_ip_address": "203.0.113.5",
                "floating_network_id": body["floatingip"]["floating_network_id"],
            }
        }
        self.backend.create_floating_ip(floating_ip)
        return client.create_floatingip.call_args[0][0]["floatingip"]

    def test_the_network_chosen_at_request_time_is_allocated_from(
        self, get_client, get_session
    ):
        body = self._create(get_client, INTERNET_NETWORK_ID)

        self.assertEqual(body["floating_network_id"], INTERNET_NETWORK_ID)

    def test_without_one_the_tenant_network_is_used(self, get_client, get_session):
        body = self._create(get_client, "")

        self.assertEqual(body["floating_network_id"], P2P_NETWORK_ID)


@mock.patch("waldur_openstack.backend.get_tenant_session")
@mock.patch("waldur_openstack.backend.get_neutron_client")
class DetectExternalNetworkWithTwoRoutersTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.tenant.external_network_id = ""
        self.tenant.external_network_ref = None
        self.tenant.save()
        self.subnet = self.fixture.subnet
        self.subnet.backend_id = "subnet-backend-id"
        self.subnet.gateway_ip = GATEWAY_IP
        self.subnet.save()
        self.backend = OpenStackBackend(self.tenant.service_settings)

    def _interface(self, router_id, ip_address):
        return {
            "device_id": router_id,
            "device_owner": "network:router_interface",
            "fixed_ips": [
                {"subnet_id": self.subnet.backend_id, "ip_address": ip_address}
            ],
        }

    def test_the_router_on_a_subnet_gateway_wins_over_listing_order(
        self, get_client, get_session
    ):
        client = get_client.return_value
        client.list_routers.return_value = {
            "routers": [
                {
                    "id": "side-router",
                    "external_gateway_info": {"network_id": P2P_NETWORK_ID},
                },
                {
                    "id": "main-router",
                    "external_gateway_info": {"network_id": INTERNET_NETWORK_ID},
                },
            ]
        }
        ports = {
            "side-router": [self._interface("side-router", SIDE_ROUTER_IP)],
            "main-router": [self._interface("main-router", GATEWAY_IP)],
        }
        client.list_ports.side_effect = lambda device_id, **kwargs: {
            "ports": ports[device_id]
        }

        self.backend.detect_external_network(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, INTERNET_NETWORK_ID)

    def _two_routers(self, client):
        client.list_routers.return_value = {
            "routers": [
                {
                    "id": "side-router",
                    "external_gateway_info": {"network_id": P2P_NETWORK_ID},
                },
                {
                    "id": "main-router",
                    "external_gateway_info": {"network_id": INTERNET_NETWORK_ID},
                },
            ]
        }
        ports = {
            "side-router": [self._interface("side-router", SIDE_ROUTER_IP)],
            "main-router": [self._interface("main-router", GATEWAY_IP)],
        }
        client.list_ports.side_effect = lambda device_id, **kwargs: {
            "ports": ports[device_id]
        }

    def test_a_stored_network_still_on_a_router_is_kept_by_a_pull(
        self, get_client, get_session
    ):
        """With several routers the stored one may have been chosen on purpose."""
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.save()
        self._two_routers(get_client.return_value)

        self.backend.detect_external_network(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, P2P_NETWORK_ID)

    def test_the_admin_action_replaces_it_with_the_gateway_routers_uplink(
        self, get_client, get_session
    ):
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.save()
        self._two_routers(get_client.return_value)

        self.backend.detect_external_network(self.tenant, force=True)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, INTERNET_NETWORK_ID)

    def test_a_stored_network_no_router_uses_any_more_is_replaced(
        self, get_client, get_session
    ):
        self.tenant.external_network_id = OTHER_NETWORK_ID
        self.tenant.save()
        self._two_routers(get_client.return_value)

        self.backend.detect_external_network(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, INTERNET_NETWORK_ID)

    def test_a_kept_network_gets_its_catalog_reference(self, get_client, get_session):
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.save()
        p2p = factories.ExternalNetworkFactory(
            settings=self.tenant.service_settings, backend_id=P2P_NETWORK_ID
        )
        self._two_routers(get_client.return_value)

        self.backend.detect_external_network(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_ref, p2p)

    def test_replacing_the_network_drops_a_stale_catalog_reference(
        self, get_client, get_session
    ):
        """get_external_network_id reads the reference first, so leaving the
        old one would keep the old network in use."""
        p2p = factories.ExternalNetworkFactory(
            settings=self.tenant.service_settings, backend_id=P2P_NETWORK_ID
        )
        self.tenant.external_network_id = P2P_NETWORK_ID
        self.tenant.external_network_ref = p2p
        self.tenant.save()
        self._two_routers(get_client.return_value)

        self.backend.detect_external_network(self.tenant, force=True)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, INTERNET_NETWORK_ID)
        self.assertIsNone(self.tenant.external_network_ref)

    def test_a_router_without_an_uplink_is_skipped(self, get_client, get_session):
        client = get_client.return_value
        client.list_routers.return_value = {
            "routers": [
                {"id": "no-uplink", "external_gateway_info": None},
                {
                    "id": "main-router",
                    "external_gateway_info": {"network_id": INTERNET_NETWORK_ID},
                },
            ]
        }

        self.backend.detect_external_network(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.external_network_id, INTERNET_NETWORK_ID)


class TenantDefaultExternalNetworkFieldTest(test.APITestCase):
    """The tenant shows which provider default makes a non-shared router
    uplink usable for automatic floating IPs."""

    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.fixture.settings.options["external_network_id"] = INTERNET_NETWORK_ID
        self.fixture.settings.save()
        self.client.force_authenticate(self.fixture.owner)
        self.url = factories.TenantFactory.get_url(self.tenant)

    def _get(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return (
            response.data["default_external_network_id"],
            response.data["default_external_network_source"],
        )

    def test_the_clouds_default(self):
        self.assertEqual(self._get(), (INTERNET_NETWORK_ID, "cloud"))

    def test_the_organizations_default_replaces_it(self):
        factories.CustomerOpenStackFactory(
            settings=self.fixture.settings,
            customer=self.fixture.customer,
            external_network_id=P2P_NETWORK_ID,
        )

        self.assertEqual(self._get(), (P2P_NETWORK_ID, "organization"))

    def test_a_list_resolves_it_once_per_organization_and_cloud(self):
        for _ in range(3):
            factories.TenantFactory(
                service_settings=self.fixture.settings, project=self.fixture.project
            )
        url = factories.TenantFactory.get_list_url()

        with mock.patch(
            "waldur_openstack.serializers.get_designated_external_network",
            wraps=get_designated_external_network,
        ) as resolve:
            response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 4)
        self.assertEqual(resolve.call_count, 1)
        values = {
            (t["default_external_network_id"], t["default_external_network_source"])
            for t in response.data
        }
        self.assertEqual(values, {(INTERNET_NETWORK_ID, "cloud")})

    def test_neither(self):
        self.fixture.settings.options.pop("external_network_id")
        self.fixture.settings.save()

        self.assertEqual(self._get(), (None, None))
