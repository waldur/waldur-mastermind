import itertools
from unittest import skip
from unittest.mock import patch

from ddt import data, ddt
from django.conf import settings
from django.utils.crypto import get_random_string
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_core.core.tests.helpers import present
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.common import utils as common_utils
from waldur_mastermind.marketplace_openstack import views as marketplace_views
from waldur_openstack import executors, models, serializers, tasks
from waldur_openstack.enums import EtherTypes
from waldur_openstack.tests.helpers import override_openstack_settings

from . import factories, fixtures


@override_openstack_settings(TENANT_CREDENTIALS_VISIBLE=True)
class BaseTenantActionsTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.fixture.settings.shared = True
        self.fixture.settings.save()


class TenantGetTest(BaseTenantActionsTest):
    def setUp(self):
        super().setUp()
        self.fixture.settings.backend_url = "https://waldur.com/"
        self.fixture.settings.save()

    @override_openstack_settings(TENANT_CREDENTIALS_VISIBLE=False)
    def test_user_name_and_password_and_access_url_are_not_returned_if_credentials_are_not_visible(
        self,
    ):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(factories.TenantFactory.get_url(self.fixture.tenant))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("user_username", response.data)
        self.assertNotIn("user_password", response.data)
        self.assertNotIn("access_url", response.data)

    def test_user_name_and_password_and_access_url_are_returned_if_credentials_are_visible(
        self,
    ):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(factories.TenantFactory.get_url(self.fixture.tenant))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.fixture.tenant.user_username, response.data["user_username"]
        )
        self.assertEqual(
            self.fixture.tenant.user_password, response.data["user_password"]
        )
        self.assertEqual(
            self.fixture.tenant.get_access_url(), response.data["access_url"]
        )


@ddt
class TenantCreateTest(BaseTenantActionsTest):
    def setUp(self):
        super().setUp()
        self.valid_data = {
            "name": "Test tenant",
            "service_settings": factories.SettingsFactory.get_url(
                self.fixture.settings
            ),
            "project": structure_factories.ProjectFactory.get_url(self.fixture.project),
        }
        self.url = factories.TenantFactory.get_list_url()
        self.fixture.settings.backend_url = "https://waldur.com/"
        self.fixture.settings.shared = False
        self.fixture.settings.save()

    def create_tenant_request(self, user, payload):
        """Helper method to create tenant using marketplace viewset"""
        view = marketplace_views.MarketplaceTenantViewSet.as_view({"post": "create"})
        return common_utils.create_request(view, user, payload)

    @data("admin", "manager", "staff", "owner", "member")
    def test_authorized_user_can_create_tenant(self, user):
        response = self.create_tenant_request(
            getattr(self.fixture, user), self.valid_data
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            models.Tenant.objects.filter(name=self.valid_data["name"]).exists()
        )

    @data("user")
    def test_unathorized_user_cannot_create_tenant(self, user):
        response = self.create_tenant_request(
            getattr(self.fixture, user), self.valid_data
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            models.Tenant.objects.filter(name=self.valid_data["name"]).exists()
        )

    def test_cannot_create_tenant_with_service_settings_username(self):
        self.fixture.settings.username = "admin"
        self.fixture.settings.save()
        self.assert_can_not_create_tenant(
            "user_username",
            {"user_username": self.fixture.settings.username},
        )

    def test_cannot_create_tenant_with_blacklisted_username(self):
        self.fixture.settings.options["blacklisted_usernames"] = ["admin"]
        self.assert_can_not_create_tenant("user_username", {"user_username": "admin"})

    def test_cannot_create_tenant_with_duplicated_username(self):
        self.fixture.tenant.user_username = "username"
        self.fixture.tenant.save()

        self.assert_can_not_create_tenant(
            "user_username", {"user_username": self.fixture.tenant.user_username}
        )

    def test_cannot_create_tenant_with_duplicated_tenant_name_in_same_project(self):
        self.assert_can_not_create_tenant(
            "name",
            {
                "name": self.fixture.tenant.name,
                "service_settings": factories.SettingsFactory.get_url(
                    self.fixture.settings
                ),
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
            },
        )

    empty_domains = list(
        itertools.combinations_with_replacement((None, "", "default"), 2)
    )

    @data(("same", "same"), *empty_domains)
    def test_can_not_create_tenant_with_same_tenant_name_in_other_service_with_same_or_empty_domain(
        self, pair
    ):
        (domain1, domain2) = pair
        self.fixture.settings.domain = domain1
        self.fixture.settings.save()

        other_fixture = fixtures.OpenStackFixture()
        service_settings = other_fixture.settings
        service_settings.backend_url = self.fixture.settings.backend_url
        service_settings.domain = domain2
        service_settings.save()

        self.assert_can_not_create_tenant(
            "name",
            {
                "name": self.fixture.tenant.name,
                "service_settings": factories.SettingsFactory.get_url(
                    other_fixture.settings
                ),
                "project": structure_factories.ProjectFactory.get_url(
                    other_fixture.project
                ),
            },
        )

    def test_can_create_tenant_with_same_tenant_name_in_other_service_with_same_url_but_other_domain(
        self,
    ):
        self.fixture.settings.domain = "first"
        self.fixture.settings.save()

        other_fixture = fixtures.OpenStackFixture()
        service_settings = other_fixture.settings
        service_settings.backend_url = self.fixture.settings.backend_url
        service_settings.domain = "second"
        service_settings.save()

        self.assert_can_create_tenant(
            {
                "name": self.fixture.tenant.name,
                "service_settings": factories.SettingsFactory.get_url(
                    other_fixture.settings
                ),
                "project": structure_factories.ProjectFactory.get_url(
                    other_fixture.project
                ),
            }
        )

    def assert_can_create_tenant(self, payload):
        response = self.create_tenant(payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def assert_can_not_create_tenant(self, error_field, payload):
        response = self.create_tenant(payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(error_field in response.data)

    def create_tenant(self, payload):
        payload.setdefault("name", "Test tenant")
        payload.setdefault(
            "service_settings",
            factories.SettingsFactory.get_url(self.fixture.settings),
        )
        payload.setdefault(
            "project",
            structure_factories.ProjectFactory.get_url(self.fixture.project),
        )
        return self.create_tenant_request(self.fixture.staff, payload)

    @override_openstack_settings(TENANT_CREDENTIALS_VISIBLE=False)
    def test_user_name_and_password_are_autogenerated_if_credentials_are_not_visible(
        self,
    ):
        payload = self.valid_data.copy()
        payload["user_username"] = "random"
        payload["user_password"] = "12345678secret"

        response = self.create_tenant_request(self.fixture.staff, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        tenant = models.Tenant.objects.get(name=payload["name"])
        self.assertIsNotNone(tenant.user_username)
        self.assertIsNotNone(tenant.user_password)
        self.assertNotEqual(tenant.user_username, payload["user_username"])
        self.assertNotEqual(tenant.user_password, payload["user_password"])

    def test_user_can_set_username_if_autogeneration_is_disabled(self):
        payload = self.valid_data.copy()
        payload["user_username"] = "random"

        response = self.create_tenant_request(self.fixture.staff, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        tenant = models.Tenant.objects.get(name=payload["name"])
        self.assertIsNotNone(tenant.user_username)
        self.assertIsNotNone(tenant.user_password)
        self.assertEqual(tenant.user_username, payload["user_username"])

    @override_openstack_settings(
        DEFAULT_SECURITY_GROUPS=(
            {
                "name": "allow-all",
                "description": "Security group for any access",
                "rules": (
                    {
                        "protocol": "icmp",
                        "cidr": "0.0.0.0/0",
                        "icmp_type": -1,
                        "icmp_code": -1,
                    },
                    {
                        "protocol": "tcp",
                        "cidr": "0.0.0.0/0",
                        "from_port": 1,
                        "to_port": 65535,
                    },
                ),
            },
            {
                "name": "ssh",
                "description": "Security group for secure shell access",
                "rules": (
                    {
                        "protocol": "tcp",
                        "cidr": "0.0.0.0/0",
                        "from_port": 22,
                        "to_port": 22,
                    },
                ),
            },
        )
    )
    def test_default_security_groups_are_created(self):
        expected_security_groups = settings.WALDUR_OPENSTACK["DEFAULT_SECURITY_GROUPS"]

        response = self.create_tenant_request(self.fixture.staff, self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        tenant = models.Tenant.objects.get(name=self.valid_data["name"])
        self.assertEqual(len(expected_security_groups), tenant.security_groups.count())
        allow_all = expected_security_groups[0]
        tenant_sg = tenant.security_groups.get(name="allow-all")
        expected_icmp_rule = [
            rule for rule in allow_all["rules"] if rule["protocol"] == "icmp"
        ][0]
        icmp_rule = tenant_sg.rules.get(protocol="icmp")
        self.assertEqual(expected_icmp_rule["icmp_type"], icmp_rule.from_port)
        self.assertEqual(expected_icmp_rule["icmp_code"], icmp_rule.to_port)

    @override_openstack_settings(
        DEFAULT_SECURITY_GROUPS=(
            {
                "description": "Security group for any access",
                "rules": (
                    {
                        "protocol": "icmp",
                        "cidr": "0.0.0.0/0",
                        "icmp_type": -1,
                        "icmp_code": -1,
                    },
                    {
                        "protocol": "tcp",
                        "cidr": "0.0.0.0/0",
                        "from_port": 1,
                        "to_port": 65535,
                    },
                ),
            },
        )
    )
    def test_tenant_is_not_created_if_configured_security_groups_have_no_name(self):
        response = self.create_tenant_request(self.fixture.staff, self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_openstack_settings(
        DEFAULT_SECURITY_GROUPS=(
            {
                "name": "allow-all",
                "description": "Security group for any access",
            },
        )
    )
    def test_tenant_is_not_created_if_configured_security_groups_rules_are_not_present(
        self,
    ):
        response = self.create_tenant_request(self.fixture.staff, self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def create_tenant_with_default_security_groups(self, **extra):
        response = self.create_tenant_request(
            self.fixture.staff, {**self.valid_data, **extra}
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return models.Tenant.objects.get(name=self.valid_data["name"])

    def create_external_subnet(self, cidr, ip_version, network=None):
        if network is None:
            network = factories.ExternalNetworkFactory(settings=self.fixture.settings)
        return factories.ExternalSubnetFactory(
            network=network, cidr=cidr, gateway_ip=None, ip_version=ip_version
        )

    def use_external_network(self, network):
        self.fixture.settings.options["external_network_id"] = network.backend_id
        self.fixture.settings.save()

    def assert_default_security_groups_are_ipv4_only(self, tenant):
        for name in ("ssh", "ping", "rdp", "web"):
            rules = tenant.security_groups.get(name=name).rules.all()
            self.assertTrue(rules.exists(), name)
            self.assertEqual(
                {(rule.ethertype, rule.cidr) for rule in rules},
                {(EtherTypes.IPV4, "0.0.0.0/0")},
                name,
            )

    def test_default_security_groups_are_ipv4_only_in_ipv4_only_cloud(self):
        self.create_external_subnet("203.0.113.0/24", 4)

        tenant = self.create_tenant_with_default_security_groups()

        self.assert_default_security_groups_are_ipv4_only(tenant)

    def test_default_security_groups_are_ipv4_only_if_external_subnets_are_unknown(
        self,
    ):
        tenant = self.create_tenant_with_default_security_groups()

        self.assert_default_security_groups_are_ipv4_only(tenant)

    def test_ipv6_on_another_external_network_does_not_open_ipv6(self):
        used = self.create_external_subnet("203.0.113.0/24", 4).network
        self.create_external_subnet("2001:db8::/64", 6)
        self.use_external_network(used)

        tenant = self.create_tenant_with_default_security_groups()

        self.assert_default_security_groups_are_ipv4_only(tenant)

    def test_default_security_groups_have_ipv6_twins_if_external_network_has_ipv6(
        self,
    ):
        network = self.create_external_subnet("203.0.113.0/24", 4).network
        self.create_external_subnet("2001:db8::/64", 6, network=network)
        self.use_external_network(network)

        tenant = self.create_tenant_with_default_security_groups()

        self.assert_default_security_groups_have_ipv6_twins(tenant)

    def test_default_security_groups_have_ipv6_twins_if_tenant_subnet_is_ipv6(self):
        self.create_external_subnet("203.0.113.0/24", 4)

        tenant = self.create_tenant_with_default_security_groups(
            subnet_cidr="fd00:42::/64"
        )

        self.assert_default_security_groups_have_ipv6_twins(tenant)

    def test_explicit_security_groups_are_created_as_requested_in_ipv4_only_cloud(
        self,
    ):
        self.create_external_subnet("203.0.113.0/24", 4)
        ssh = {"protocol": "tcp", "from_port": 22, "to_port": 22}

        tenant = self.create_tenant_with_default_security_groups(
            security_groups=[
                {
                    "name": "ssh",
                    "rules": [
                        {**ssh, "ethertype": "IPv4", "cidr": "0.0.0.0/0"},
                        {**ssh, "ethertype": "IPv6", "cidr": "::/0"},
                    ],
                }
            ]
        )

        self.assertEqual(
            {
                (rule.ethertype, rule.cidr)
                for rule in tenant.security_groups.get(name="ssh").rules.all()
            },
            {
                (EtherTypes.IPV4, "0.0.0.0/0"),
                (EtherTypes.IPV6, "::/0"),
            },
        )

    def assert_default_security_groups_have_ipv6_twins(self, tenant):
        # ICMPv6 is its own IP protocol; every other protocol is shared.
        ipv6_protocol_for = {"icmp": "58"}
        for name in ("ssh", "ping", "rdp", "web"):
            rules = list(tenant.security_groups.get(name=name).rules.all())
            ipv4 = {
                (rule.protocol, rule.from_port, rule.to_port)
                for rule in rules
                if rule.ethertype == EtherTypes.IPV4 and rule.cidr == "0.0.0.0/0"
            }
            ipv6 = {
                (rule.protocol, rule.from_port, rule.to_port)
                for rule in rules
                if rule.ethertype == EtherTypes.IPV6 and rule.cidr == "::/0"
            }
            self.assertTrue(ipv4, name)
            self.assertEqual(len(ipv4) + len(ipv6), len(rules), name)
            self.assertEqual(
                {
                    (ipv6_protocol_for.get(protocol, protocol), from_port, to_port)
                    for protocol, from_port, to_port in ipv4
                },
                ipv6,
                name,
            )
            for rule in rules:
                serializers.validate_security_group_rule(
                    {
                        "ethertype": rule.ethertype,
                        "protocol": rule.protocol,
                        "from_port": rule.from_port,
                        "to_port": rule.to_port,
                        "cidr": rule.cidr,
                    }
                )

    def test_tenant_is_created_with_custom_security_groups(self):
        payload = self.valid_data.copy()
        payload["security_groups"] = [
            {
                "name": "web",
                "description": "Web server",
                "rules": [
                    {
                        "protocol": "tcp",
                        "from_port": 80,
                        "to_port": 80,
                        "cidr": "0.0.0.0/0",
                    }
                ],
            }
        ]

        response = self.create_tenant_request(self.fixture.staff, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        tenant = models.Tenant.objects.get(name=payload["name"])
        self.assertEqual(tenant.security_groups.count(), 1)
        sg = tenant.security_groups.first()
        assert sg is not None
        self.assertEqual(sg.name, "web")
        self.assertEqual(sg.rules.count(), 1)
        rule = sg.rules.first()
        assert rule is not None
        self.assertEqual(rule.from_port, 80)

    @override_openstack_settings(DEFAULT_SECURITY_GROUPS=[{"name": "default-sg"}])
    def test_default_security_groups_are_not_created_if_custom_are_provided(self):
        payload = self.valid_data.copy()
        payload["security_groups"] = [{"name": "web"}]

        response = self.create_tenant_request(self.fixture.staff, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        tenant = models.Tenant.objects.get(name=payload["name"])
        self.assertEqual(tenant.security_groups.count(), 1)
        self.assertEqual(present(tenant.security_groups.first()).name, "web")
        self.assertFalse(tenant.security_groups.filter(name="default-sg").exists())

    def test_tenant_is_not_created_if_custom_security_group_names_are_not_unique(self):
        payload = self.valid_data.copy()
        payload["security_groups"] = [{"name": "web"}, {"name": "web"}]

        response = self.create_tenant_request(self.fixture.staff, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("security_groups", response.data)

    def test_tenant_is_not_created_if_custom_security_group_name_is_default(self):
        payload = self.valid_data.copy()
        payload["security_groups"] = [{"name": "default"}]

        response = self.create_tenant_request(self.fixture.staff, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("security_groups", response.data)

    @skip("not stable")
    def test_task_id(self):
        response = self.create_tenant_request(self.fixture.staff, self.valid_data)
        self.assertTrue(
            is_uuid_like(models.Tenant.objects.get(uuid=response.data["uuid"]).task_id)
        )

    def test_tenant_creation_with_subnet_cidr_creates_correct_allocation_pools(self):
        valid_data = self.valid_data
        valid_data["subnet_cidr"] = "192.168.42.0/29"

        response = self.create_tenant_request(self.fixture.staff, self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            models.Tenant.objects.filter(name=self.valid_data["name"]).exists()
        )
        tenant = models.Tenant.objects.get(name=self.valid_data["name"])
        subnet = models.SubNet.objects.get(tenant=tenant)
        self.assertFalse(subnet.allocation_pools)

    def _set_default_nameservers(self, nameservers):
        self.fixture.settings.options["dns_nameservers"] = nameservers
        self.fixture.settings.save()

    def test_an_ipv6_subnet_cidr_creates_an_ipv6_slaac_default_subnet(self):
        self._set_default_nameservers(["8.8.8.8", "2001:4860:4860::8888"])
        payload = {**self.valid_data, "subnet_cidr": "2001:db8:b1::/64"}

        response = self.create_tenant_request(self.fixture.staff, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        subnet = models.SubNet.objects.get(tenant__uuid=response.data["uuid"])
        self.assertEqual(subnet.cidr, "2001:db8:b1::/64")
        self.assertEqual(subnet.ip_version, 6)
        self.assertEqual(subnet.ipv6_ra_mode, "slaac")
        self.assertEqual(subnet.ipv6_address_mode, "slaac")
        self.assertEqual(subnet.dns_nameservers, ["2001:4860:4860::8888"])

    def test_the_default_ipv4_subnet_is_unchanged(self):
        self._set_default_nameservers(["8.8.8.8", "2001:4860:4860::8888"])

        response = self.create_tenant_request(self.fixture.staff, self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        subnet = models.SubNet.objects.get(tenant__uuid=response.data["uuid"])
        self.assertEqual(subnet.cidr, "192.168.42.0/24")
        self.assertEqual(subnet.ip_version, 4)
        self.assertIsNone(subnet.ipv6_ra_mode)
        self.assertIsNone(subnet.ipv6_address_mode)
        self.assertEqual(subnet.dns_nameservers, ["8.8.8.8"])

    @data(
        "2001:db8:b1::/56",
        "2001:db8:b1::/80",
        "2001:db8:b1::",
        "192.168.42.0",
        "not-a-network",
        "192.168.42.0/33",
    )
    def test_a_subnet_cidr_neutron_would_refuse_is_rejected(self, subnet_cidr):
        payload = {**self.valid_data, "subnet_cidr": subnet_cidr}

        response = self.create_tenant_request(self.fixture.staff, payload)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("subnet_cidr", response.data)
        self.assertFalse(models.Tenant.objects.filter(name=payload["name"]).exists())


@ddt
class TenantUpdateTest(BaseTenantActionsTest):
    def test_user_cannot_update_username_even_if_credentials_autogeneration_is_disabled(
        self,
    ):
        self.client.force_authenticate(self.fixture.staff)
        payload = dict(name=self.fixture.tenant.name, user_username="new_username")

        response = self.client.put(self.get_url(), payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotEqual(response.data["user_username"], payload["user_username"])

    def test_cannot_update_tenant_with_duplicated_tenant_name(self):
        other_tenant = factories.TenantFactory(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )
        payload = dict(name=other_tenant.name)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.put(self.get_url(), payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(models.Tenant.objects.filter(name=payload["name"]).count(), 1)

    @data(
        ("patch", True),
        ("patch", False),
        ("put", True),
        ("put", False),
    )
    def test_rename_keeps_the_default_router_setting(self, args):
        method, value = args
        self.tenant.skip_creation_of_default_router = value
        self.tenant.save()
        self.client.force_authenticate(self.fixture.staff)
        response = getattr(self.client, method)(
            self.get_url(), {"name": "new name", "description": ""}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIs(response.data["skip_creation_of_default_router"], value)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.name, "new name")
        self.assertIs(self.tenant.skip_creation_of_default_router, value)

    @data("patch", "put")
    def test_security_groups_are_ignored(self, method):
        self.client.force_authenticate(self.fixture.staff)
        groups = set(self.fixture.tenant.security_groups.values_list("name", flat=True))
        response = getattr(self.client, method)(
            self.get_url(),
            {"name": "new name", "security_groups": [{"name": "web", "rules": []}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.fixture.tenant.refresh_from_db()
        self.assertEqual(self.fixture.tenant.name, "new name")
        self.assertEqual(
            set(self.fixture.tenant.security_groups.values_list("name", flat=True)),
            groups,
        )

    @data("staff", "admin", "manager", "owner")
    def test_if_authorized_user_can_update_tenant(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.patch(self.get_url(), dict(name="new valid tenant name"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def get_url(self):
        return factories.TenantFactory.get_url(self.fixture.tenant)


@patch("waldur_openstack.executors.TenantPushQuotasExecutor.execute")
class TenantQuotasTest(BaseTenantActionsTest):
    def test_non_staff_user_cannot_set_tenant_quotas(self, mocked_task):
        self.client.force_authenticate(user=structure_factories.UserFactory())
        response = self.client.post(self.get_url())

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(mocked_task.called)

    def test_service_manager_can_set_tenant_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.service_manager)
        quotas_data = {"security_group_count": 100, "security_group_rule_count": 100}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_staff_can_set_tenant_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"security_group_count": 100, "security_group_rule_count": 100}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_staff_can_set_neutron_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {
            "floating_ip_count": 10,
            "network_count": 5,
            "subnet_count": 20,
            "port_count": 100,
        }
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_service_manager_can_set_neutron_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.service_manager)
        quotas_data = {
            "floating_ip_count": 10,
            "network_count": 5,
            "subnet_count": 20,
            "port_count": 100,
        }
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_neutron_quotas_allow_zero(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"floating_ip_count": 0}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_neutron_quotas_allow_unlimited(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"floating_ip_count": -1}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_neutron_quotas_reject_below_minus_one(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"floating_ip_count": -2}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(mocked_task.called)

    def test_staff_can_set_volume_type_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"gigabytes_ssd": 500, "gigabytes___DEFAULT__": 1000}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_service_manager_can_set_volume_type_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.service_manager)
        quotas_data = {"gigabytes_ssd": 200}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_volume_type_quota_allows_zero(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"gigabytes_ssd": 0}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_volume_type_quota_allows_unlimited(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"gigabytes_ssd": -1}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, quotas=quotas_data)

    def test_volume_type_quota_rejects_below_minus_one(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"gigabytes_ssd": -2}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(mocked_task.called)

    def test_volume_type_quota_rejects_non_integer(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"gigabytes_ssd": "not-a-number"}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(mocked_task.called)

    def test_unknown_keys_not_starting_with_gigabytes_are_ignored(self, mocked_task):
        # Unknown quota names that are not gigabytes_* must not break the request;
        # the serializer silently drops them (DRF default for undeclared fields).
        self.client.force_authenticate(self.fixture.staff)
        quotas_data = {"instances": 10, "unknown_quota": 999}
        response = self.client.post(self.get_url(), data=quotas_data)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        # unknown_quota is stripped by the serializer
        mocked_task.assert_called_once_with(self.tenant, quotas={"instances": 10})

    def get_url(self):
        return factories.TenantFactory.get_url(self.tenant, "set_quotas")


@patch("waldur_openstack.executors.TenantPullExecutor.execute")
class TenantPullTest(BaseTenantActionsTest):
    def test_staff_can_pull_tenant(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.get_url())
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant)

    def test_it_should_not_be_possible_to_pull_tenant_without_backend_id(
        self, mocked_task
    ):
        # Arrange
        self.tenant.backend_id = ""
        self.tenant.save()

        # Act
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.get_url())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(0, mocked_task.call_count)

    def get_url(self):
        return factories.TenantFactory.get_url(self.tenant, "pull")


@patch("waldur_openstack.executors.TenantPullQuotasExecutor.execute")
class TenantPullQuotasTest(BaseTenantActionsTest):
    def test_staff_can_pull_tenant_quotas(self, mocked_task):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.get_url())
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant)

    def get_url(self):
        return factories.TenantFactory.get_url(self.tenant, "pull_quotas")


@ddt
@patch("waldur_openstack.executors.TenantDeleteExecutor.execute")
class TenantDeleteTest(BaseTenantActionsTest):
    def delete_tenant(self, user):
        """Helper method to delete tenant using marketplace viewset"""
        view = marketplace_views.MarketplaceTenantViewSet.as_view({"delete": "destroy"})
        return common_utils.delete_request(view, user, uuid=self.tenant.uuid.hex)

    @data("staff", "owner", "admin", "manager")
    def test_can_delete_tenant_from_private_settings(self, user, mocked_task):
        self.fixture.settings.shared = False
        self.fixture.settings.save()

        response = self.delete_tenant(getattr(self.fixture, user))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, is_async=True, force=False)

    @data("admin", "manager")
    def test_cannot_delete_tenant_from_shared_settings(self, user, mocked_task):
        self.fixture.settings.shared = True
        self.fixture.settings.save()

        response = self.delete_tenant(getattr(self.fixture, user))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(mocked_task.call_count, 0)

    def test_manager_can_delete_tenant_from_shared_settings_with_permission_from_settings(
        self, mocked_task
    ):
        # Arrange
        ProjectRole.MANAGER.add_permission(PermissionEnum.APPROVE_ORDER)
        self.fixture.settings.shared = True
        self.fixture.settings.save()

        # Act
        response = self.delete_tenant(self.fixture.manager)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, is_async=True, force=False)

    def test_admin_can_delete_tenant_from_shared_settings_with_permission_from_settings(
        self, mocked_task
    ):
        # Arrange
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_ORDER)
        self.fixture.settings.shared = True
        self.fixture.settings.save()

        # Act
        response = self.delete_tenant(self.fixture.admin)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, is_async=True, force=False)

    @data("global_support")
    def test_cannot_delete_tenant(self, user, mocked_task):
        response = self.delete_tenant(getattr(self.fixture, user))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(mocked_task.call_count, 0)

    def test_user_can_delete_tenant_if_project_has_been_soft_deleted(self, mocked_task):
        self.fixture.settings.shared = False
        self.fixture.settings.save()

        self.fixture.project.is_removed = True
        self.fixture.project.save()

        response = self.delete_tenant(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_task.assert_called_once_with(self.tenant, is_async=True, force=False)


@patch("waldur_openstack.executors.FloatingIPCreateExecutor.execute")
class TenantCreateFloatingIPTest(BaseTenantActionsTest):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.owner)
        self.url = factories.TenantFactory.get_url(self.tenant, "create_floating_ip")

    def test_that_floating_ip_count_quota_increases_when_floating_ip_is_created(
        self, mocked_task
    ):
        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.tenant.floating_ips.count(), 1)
        self.assertTrue(mocked_task.called)

    def test_that_floating_ip_count_quota_exceeds_limit_if_too_many_ips_are_created(
        self, mocked_task
    ):
        self.tenant.set_quota_limit("floating_ip_count", 0)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.tenant.floating_ips.count(), 0)
        self.assertFalse(mocked_task.called)

    def test_user_cannot_create_floating_ip_if_external_network_is_not_defined_for_tenant(
        self, mocked_task
    ):
        self.tenant.external_network_id = ""
        self.tenant.save()
        # Also clear from service settings to ensure validation works
        self.tenant.service_settings.options = {}
        self.tenant.service_settings.save()

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self.tenant.floating_ips.count(), 0)
        self.assertFalse(mocked_task.called)

    def test_create_floating_ip_with_router_passes_serialized_router_to_task(
        self, mocked_task
    ):
        router = factories.RouterFactory(tenant=self.tenant)
        router_url = factories.RouterFactory.get_url(router)

        response = self.client.post(self.url, {"router": router_url})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mocked_task.assert_called_once()

        call_args = mocked_task.call_args
        executor_kwargs = call_args[1]

        self.assertIn("router", executor_kwargs)
        self.assertEqual(executor_kwargs["router"], router)

    def test_create_floating_ip_with_router_on_non_shared_external_is_denied(
        self, mocked_task
    ):
        # WAL-9991: project admin (consumer-side, not a customer owner) must not
        # be able to indirectly target a provider-internal pool by picking a
        # router whose gateway points at a non-shared external network.
        private_net = factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id="private-ext-fip",
            is_shared=False,
        )
        router = factories.RouterFactory(
            tenant=self.tenant,
            external_network_id=private_net.backend_id,
            external_network_ref=private_net,
        )
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(
            self.url,
            {"router": factories.RouterFactory.get_url(router)},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("router", response.data)
        mocked_task.assert_not_called()

    def test_create_floating_ip_with_router_on_shared_external_is_allowed(
        self, mocked_task
    ):
        shared_net = factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id="shared-ext-fip",
            is_shared=True,
        )
        router = factories.RouterFactory(
            tenant=self.tenant,
            external_network_id=shared_net.backend_id,
            external_network_ref=shared_net,
        )
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(
            self.url,
            {"router": factories.RouterFactory.get_url(router)},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()

    def _use_imported_external_network(self, *ip_versions):
        network = factories.ExternalNetworkFactory(settings=self.fixture.settings)
        for ip_version in ip_versions:
            if ip_version == 6:
                factories.ExternalSubnetFactory(
                    network=network,
                    ip_version=6,
                    cidr="2001:db8::/64",
                    gateway_ip="2001:db8::1",
                )
            else:
                factories.ExternalSubnetFactory(network=network, ip_version=4)
        self.tenant.external_network_id = network.backend_id
        self.tenant.external_network_ref = network
        self.tenant.save()
        return network

    def test_floating_ip_is_refused_when_external_network_has_no_ipv4_subnet(
        self, mocked_task
    ):
        self._use_imported_external_network(6)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("IPv6", str(response.data))
        self.assertEqual(self.tenant.floating_ips.count(), 0)
        mocked_task.assert_not_called()

    def test_floating_ip_is_allowed_when_external_network_has_ipv4_subnet(
        self, mocked_task
    ):
        self._use_imported_external_network(4)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()

    def test_floating_ip_is_allowed_when_external_network_is_dual_stack(
        self, mocked_task
    ):
        self._use_imported_external_network(4, 6)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()

    def test_floating_ip_is_allowed_when_external_network_subnets_are_unknown(
        self, mocked_task
    ):
        self._use_imported_external_network()

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()

    def test_floating_ip_is_allowed_when_external_network_is_not_imported(
        self, mocked_task
    ):
        self.tenant.external_network_id = "not-imported-external-network"
        self.tenant.external_network_ref = None
        self.tenant.save()

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()

    def test_create_floating_ip_with_router_on_non_shared_external_allowed_for_staff(
        self, mocked_task
    ):
        private_net = factories.ExternalNetworkFactory(
            settings=self.fixture.settings,
            backend_id="private-ext-fip-staff",
            is_shared=False,
        )
        router = factories.RouterFactory(
            tenant=self.tenant,
            external_network_id=private_net.backend_id,
            external_network_ref=private_net,
        )
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            self.url,
            {"router": factories.RouterFactory.get_url(router)},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mocked_task.assert_called_once()


@patch("waldur_openstack.executors.NetworkCreateExecutor.execute")
class TenantCreateNetworkTest(BaseTenantActionsTest):
    quota_name = "network_count"

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.owner)
        self.url = factories.TenantFactory.get_url(self.tenant, "create_network")
        self.request_data = {"name": "test_network_name"}

    def test_that_network_quota_is_increased_when_network_is_created(self, mocked_task):
        response = self.client.post(self.url, self.request_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.tenant.networks.count(), 1)
        self.assertEqual(self.tenant.get_quota_usage(self.quota_name), 1)
        self.assertTrue(mocked_task.called)

    def test_that_network_is_not_created_when_quota_exceeds_set_limit(
        self, mocked_task
    ):
        self.tenant.set_quota_limit(self.quota_name, 0)
        response = self.client.post(self.url, self.request_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.tenant.networks.count(), 0)
        self.assertEqual(self.tenant.get_quota_usage(self.quota_name), 0)
        self.assertFalse(mocked_task.called)


@ddt
class TenantChangePasswordTest(BaseTenantActionsTest):
    def setUp(self):
        super().setUp()
        self.tenant = self.fixture.tenant
        self.url = factories.TenantFactory.get_url(
            self.tenant, action="change_password"
        )
        self.new_password = get_random_string(10)

    @data("owner", "staff", "admin", "manager")
    def test_user_can_change_tenant_user_password(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))

        response = self.client.post(self.url, {"user_password": self.new_password})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.user_password, self.new_password)

    @data("global_support", "customer_support", "member")
    def test_user_cannot_change_tenant_user_password(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))

        response = self.client.post(self.url, {"user_password": self.new_password})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_user_cannot_set_password_if_it_consists_only_with_digits(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, {"user_password": 682992000})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_set_password_with_length_less_than_8_characters(self):
        request_data = {"user_password": get_random_string(7)}

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, request_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_set_password_if_it_matches_to_the_old_one(self):
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            self.url, {"user_password": self.fixture.tenant.user_password}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_change_password_if_tenant_is_not_in_OK_state(self):
        self.tenant.state = CoreStates.ERRED
        self.tenant.save()

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.url, {"user_password": self.fixture.tenant.user_password}
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_user_can_set_an_empty_password(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, {"user_password": ""})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)


@ddt
class TenantExecutorTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.network = self.fixture.network
        self.subnet = self.fixture.subnet
        self.subnet.network = self.network
        self.subnet.save()

        self.service_settings = self.fixture.settings
        self.service_settings.options = {"external_network_id": "external_network_id"}
        self.service_settings.save()

    def test_if_skip_connection_extnet_is_true_task_does_not_exists(self):
        chain = executors.TenantCreateExecutor.get_task_signature(
            self.tenant, "openstack.tenant:1", skip_connection_extnet=True
        )
        self.assertEqual(
            len(
                [
                    t.args
                    for t in chain.tasks
                    if "connect_tenant_to_external_network" in t.args
                ]
            ),
            0,
        )

    def test_if_skip_connection_extnet_is_false_task_exists(self):
        chain = executors.TenantCreateExecutor.get_task_signature(
            self.tenant, "openstack.tenant:1", skip_connection_extnet=False
        )
        self.assertEqual(
            len(
                [
                    t.args
                    for t in chain.tasks
                    if "connect_tenant_to_external_network" in t.args
                ]
            ),
            1,
        )


class TenantTasksTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant

    def test_mark_as_erred_old_tenants_in_deleting_state(self):
        with freeze_time("2022-01-01"):
            self.tenant.state = CoreStates.DELETING
            self.tenant.save()
            tasks.mark_as_erred_old_tenants_in_deleting_state()
            self.tenant.refresh_from_db()
            self.assertEqual(self.tenant.state, CoreStates.DELETING)

        with freeze_time("2022-01-02"):
            tasks.mark_as_erred_old_tenants_in_deleting_state()
            self.tenant.refresh_from_db()
            self.assertEqual(self.tenant.state, CoreStates.ERRED)

    def test_mark_stuck_updating_tenants_as_erred(self):
        with freeze_time("2025-01-01"):
            self.tenant.schedule_updating()
            self.tenant.save()
            self.tenant.begin_updating()
            self.tenant.save()
            tasks.mark_stuck_updating_tenants_as_erred()
            self.tenant.refresh_from_db()
            self.assertEqual(self.tenant.state, CoreStates.UPDATING)

        with freeze_time("2025-01-02"):
            tasks.mark_stuck_updating_tenants_as_erred()
            self.tenant.refresh_from_db()
            self.assertEqual(self.tenant.state, CoreStates.ERRED)


class TenantDisabledActionsTest(test.APITestCase):
    """Tests to verify that create and destroy actions are disabled for the tenant endpoint."""

    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.client.force_authenticate(self.fixture.staff)

    def test_tenant_create_action_is_not_allowed(self):
        url = factories.TenantFactory.get_list_url()
        data = {
            "name": "Test tenant",
            "service_settings": factories.SettingsFactory.get_url(
                self.fixture.settings
            ),
            "project": structure_factories.ProjectFactory.get_url(self.fixture.project),
        }

        response = self.client.post(url, data)

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_tenant_destroy_action_is_not_allowed(self):
        url = factories.TenantFactory.get_url(self.fixture.tenant)

        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
