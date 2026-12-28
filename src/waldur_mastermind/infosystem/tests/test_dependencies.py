from typing import Any

from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core.models import Feature
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import bindings, dependencies, enums, models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack.enums import SecurityGroupRuleDirections
from waldur_openstack.models import SecurityGroupRule
from waldur_openstack.tests import factories as openstack_factories

from . import factories
from .test_environments import InfosystemEnvironmentTestBase

LIST_URL = reverse("infosystem-dependency-list")


def detail_url(dependency):
    return reverse("infosystem-dependency-detail", kwargs={"uuid": dependency.uuid.hex})


class DependencyTestBase(InfosystemEnvironmentTestBase):
    def setUp(self):
        super().setUp()
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer
        )
        self.api = self.component("api")
        self.db = self.component("db")
        self.worker = self.component("worker")

    def component(self, name, environment=None):
        return factories.ComponentFactory(
            environment=environment or self.environment,
            name=name,
            selector={"type": "manual"},
        )

    def edge(self, source, target, **kwargs):
        kwargs.setdefault("confirmed", True)
        return models.Dependency.objects.create(
            environment=source.environment,
            from_component=source,
            to_component=target,
            **kwargs,
        )

    def post(self, source, target, user=None, **data):
        self.client.force_authenticate(user or self.fixture.owner)
        return self.client.post(
            LIST_URL,
            {
                "from_component": source.uuid.hex,
                "to_component": target.uuid.hex,
                **data,
            },
        )


class DependencyCrudTest(DependencyTestBase):
    def test_owner_adds_a_confirmed_dependency(self):
        response = self.post(self.api, self.db, port=5432, protocol="tcp")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["origin"], "user")
        self.assertTrue(response.data["confirmed"])
        self.assertEqual(response.data["type"], "depends_on")
        self.assertEqual(response.data["criticality"], "hard")
        self.assertEqual(str(response.data["environment"]), self.environment.uuid.hex)
        self.assertEqual(response.data["from_component_name"], "api")

    def test_owner_changes_and_deletes_a_dependency(self):
        dependency = self.edge(self.api, self.db, confirmed=False)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            detail_url(dependency),
            {"confirmed": True, "criticality": "soft", "type": "connects_to"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        dependency.refresh_from_db()
        self.assertTrue(dependency.confirmed)
        self.assertEqual(dependency.criticality, "soft")
        self.assertEqual(dependency.type, "connects_to")

        response = self.client.delete(detail_url(dependency))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.Dependency.objects.exists())

    def test_unknown_type_and_criticality_are_refused(self):
        response = self.post(self.api, self.db, type="needs")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("type", response.data)
        response = self.post(self.api, self.db, criticality="medium")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("criticality", response.data)

    def test_self_edge_and_duplicate_are_refused(self):
        response = self.post(self.api, self.api)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.edge(self.api, self.db, port=5432)
        response = self.post(self.api, self.db, port=5432)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Another port is another edge.
        response = self.post(self.api, self.db, port=6432)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_edge_without_port_is_unique_too(self):
        self.edge(self.api, self.db)
        response = self.post(self.api, self.db)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_components_of_two_environments_are_refused(self):
        other = self.component(
            "elsewhere", factories.InfosystemEnvironmentFactory(customer=self.customer)
        )
        response = self.post(self.api, other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_member_cannot_add_or_change(self):
        response = self.post(self.api, self.db, user=self.fixture.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        dependency = self.edge(self.api, self.db)
        self.client.force_authenticate(self.fixture.member)
        response = self.client.patch(detail_url(dependency), {"criticality": "soft"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_list_filters_by_environment(self):
        self.edge(self.api, self.db)
        other = factories.InfosystemEnvironmentFactory(customer=self.customer)
        self.edge(self.component("a", other), self.component("b", other))
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            LIST_URL, {"environment_uuid": self.environment.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(d["from_component_name"], d["to_component_name"]) for d in response.data],
            [("api", "db")],
        )

    def test_routes_are_hidden_while_the_feature_is_off(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": False}
        )
        dependency = self.edge(self.api, self.db)
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(
            self.client.get(LIST_URL).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.get(detail_url(dependency)).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "detect_dependencies/",
            {"customer": self.customer.uuid.hex, "components": []},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class DependencyCycleTest(DependencyTestBase):
    def setUp(self):
        super().setUp()
        # api → db → worker
        self.edge(self.api, self.db)
        self.edge(self.db, self.worker)

    def test_closing_a_cycle_is_refused_and_named(self):
        response = self.post(self.worker, self.api)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["cycle"], ["worker", "api", "db", "worker"])
        self.assertIn("worker → api → db → worker", str(response.data))

    def test_suggestions_and_information_edges_do_not_count(self):
        response = self.post(self.worker, self.api, confirmed=False)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.post(self.worker, self.api, port=80, type="connects_to")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_confirming_a_suggestion_that_closes_a_cycle_is_refused(self):
        suggestion = self.edge(
            self.worker,
            self.api,
            confirmed=False,
            origin=enums.DependencyOrigins.DETECTED,
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(detail_url(suggestion), {"confirmed": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["cycle"], ["worker", "api", "db", "worker"])
        # As information only, it may stay.
        response = self.client.patch(
            detail_url(suggestion), {"confirmed": True, "type": "connects_to"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_find_cycle_ignores_dismissed_edges(self):
        models.Dependency.objects.filter(from_component=self.db).update(dismissed=True)
        self.assertIsNone(
            dependencies.find_cycle(self.environment.pk, self.worker, self.api)
        )


class DependencyVisibilityTest(DependencyTestBase):
    """A member of project A sees an edge only when both ends connect to
    their projects alone."""

    def setUp(self):
        super().setUp()
        self.project_b = structure_factories.ProjectFactory(customer=self.customer)
        for component, project in (
            (self.api, self.project),
            (self.db, self.project),
            (self.worker, self.project_b),
        ):
            bindings.bind(
                component,
                marketplace_factories.ResourceFactory(
                    project=project, state=ResourceStates.OK
                ),
                enums.BindingOrigins.MANUAL,
            )
        self.visible = self.edge(self.api, self.db)
        self.hidden = self.edge(self.worker, self.db)

    def test_project_member_sees_edges_between_their_components_only(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(LIST_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([d["uuid"] for d in response.data], [self.visible.uuid.hex])
        self.assertEqual(
            self.client.get(detail_url(self.hidden)).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_owner_sees_every_edge(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(LIST_URL)
        self.assertEqual(len(response.data), 2)

    def test_stranger_sees_none(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(LIST_URL)
        self.assertEqual(response.data, [])


class SecurityGroupTestBase(DependencyTestBase):
    groups: dict[str, Any]

    def setUp(self):
        super().setUp()
        self.tenant = openstack_factories.TenantFactory(project=self.project)
        self.service_settings = self.tenant.service_settings
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.customer, type="OpenStack.Instance"
        )
        self.network, self.subnet = self.make_network(self.tenant, "10.0.0.0/24")

    def make_network(self, tenant, cidr, router=None):
        network = openstack_factories.NetworkFactory(
            tenant=tenant,
            service_settings=tenant.service_settings,
            project=tenant.project,
        )
        subnet = openstack_factories.SubNetFactory(
            network=network,
            tenant=tenant,
            service_settings=tenant.service_settings,
            project=tenant.project,
            cidr=cidr,
            router=router,
        )
        return network, subnet

    def group(self, name, tenant):
        return openstack_factories.SecurityGroupFactory(
            name=f"{name}-sg",
            tenant=tenant,
            service_settings=tenant.service_settings,
            project=tenant.project,
        )

    def rule(self, group, port, to_port=None, protocol="tcp", **kwargs):
        kwargs.setdefault("cidr", None)
        if isinstance(group, str):
            group = self.groups[group]
        return openstack_factories.SecurityGroupRuleFactory(
            security_group=group,
            protocol=protocol,
            from_port=port,
            to_port=to_port if to_port is not None else port,
            **kwargs,
        )

    def allow_all_egress(self, group):
        """The rule OpenStack gives every new group."""
        return self.rule(
            group,
            None,
            protocol="",
            to_port=None,
            direction=SecurityGroupRuleDirections.EGRESS,
            ethertype="IPv4",
        )

    def instance_resource(
        self, name, ip, group=None, tenant=None, subnet=None, **port_kwargs
    ):
        tenant = tenant or self.tenant
        group = group or self.groups[name]
        instance = openstack_factories.InstanceFactory(
            name=f"{name}-1",
            tenant=tenant,
            service_settings=tenant.service_settings,
            project=self.project,
        )
        if name == "worker":
            # Through its port, not the instance itself.
            port = self.port(instance, ip, subnet, **port_kwargs)
            port.security_groups.add(group)
        else:
            instance.security_groups.add(group)
            self.port(instance, ip, subnet, **port_kwargs)
        return marketplace_factories.ResourceFactory(
            name=f"{name}-1",
            project=self.project,
            offering=self.offering,
            scope=instance,
            state=ResourceStates.OK,
        )

    def port(self, instance, ip, subnet=None, **kwargs):
        subnet = subnet or self.subnet
        return openstack_factories.PortFactory(
            instance=instance,
            tenant=instance.tenant,
            service_settings=instance.service_settings,
            project=self.project,
            network=subnet.network,
            subnet=subnet,
            fixed_ips=[{"ip_address": ip, "subnet_id": subnet.backend_id}],
            **kwargs,
        )

    def detect_proposed(self, components):
        """The stateless detection over {name: [resources]}."""
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "detect_dependencies/",
            {
                "customer": self.customer.uuid.hex,
                "components": [
                    {"name": name, "resources": [r.uuid.hex for r in resources]}
                    for name, resources in components.items()
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def edges_of(self, data):
        return [
            (d["from_component"], d["to_component"], d["port"])
            for d in data["dependencies"]
        ]


class SecurityGroupScenario(SecurityGroupTestBase):
    """api and worker reach db on 5432: api through its security group, the
    worker through a rule for its address. A load balancer reaches api on
    443."""

    def setUp(self):
        super().setUp()
        self.lb = self.component("lb")
        self.groups = {
            name: self.group(name, self.tenant)
            for name in ("api", "db", "worker", "lb")
        }
        self.rule("db", 5432, remote_group=self.groups["api"])
        self.rule("db", 5432, cidr="10.0.0.7/32")
        self.rule("api", 443, remote_group=self.groups["lb"])
        # Not a dependency: open to all, any port, egress, or a wide range.
        self.rule("db", 22, cidr="0.0.0.0/0")
        self.rule("db", None, remote_group=self.groups["worker"], protocol="")
        self.allow_all_egress("api")
        self.rule(
            "api",
            8080,
            remote_group=self.groups["db"],
            direction=SecurityGroupRuleDirections.EGRESS,
        )
        self.rule("api", 1, to_port=65535, remote_group=self.groups["worker"])
        # A group that allows itself, as "default" does.
        self.rule("worker", 9000, remote_group=self.groups["worker"])

        self.resources = {
            name: self.instance_resource(name, ip)
            for name, ip in (
                ("api", "10.0.0.5"),
                ("db", "10.0.0.6"),
                ("worker", "10.0.0.7"),
                ("lb", "10.0.0.8"),
            )
        }

    def bind_all(self):
        for name, resource in self.resources.items():
            bindings.bind(getattr(self, name), resource, enums.BindingOrigins.MANUAL)

    def summary(self, edges):
        return sorted(
            (d["from_component_name"], d["to_component_name"], d["port"]) for d in edges
        )

    def detect(self):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "detect_dependencies/"
        )


class SecurityGroupDetectionTest(SecurityGroupScenario):
    """Detection over the scenario's rules."""

    def test_edges_from_remote_groups_and_addresses(self):
        self.bind_all()
        response = self.detect()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.summary(response.data["created"]),
            [("api", "db", 5432), ("lb", "api", 443), ("worker", "db", 5432)],
        )
        dependency = models.Dependency.objects.get(
            from_component=self.api, to_component=self.db
        )
        self.assertEqual(dependency.origin, "detected")
        self.assertFalse(dependency.confirmed)
        self.assertEqual(dependency.protocol, "tcp")
        self.assertEqual(dependency.detail["source"], "security_groups")
        self.assertEqual(dependency.detail["rules"][0]["remote_group"], "api-sg")
        worker = models.Dependency.objects.get(from_component=self.worker)
        self.assertEqual(worker.detail["rules"][0]["cidr"], "10.0.0.7/32")

    def test_detecting_again_adds_nothing_and_keeps_dismissed_edges(self):
        self.bind_all()
        self.detect()
        models.Dependency.objects.filter(from_component=self.lb).update(dismissed=True)
        models.Dependency.objects.filter(from_component=self.api).update(
            confirmed=True, criticality="soft"
        )
        response = self.detect()
        self.assertEqual(response.data["created"], [])
        self.assertEqual(models.Dependency.objects.count(), 3)
        self.assertTrue(models.Dependency.objects.get(from_component=self.lb).dismissed)
        api = models.Dependency.objects.get(from_component=self.api)
        self.assertTrue(api.confirmed)
        self.assertEqual(api.criticality, "soft")

    def test_unbound_components_give_no_edges(self):
        response = self.detect()
        self.assertEqual(response.data["created"], [])

    def test_project_member_cannot_detect(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "detect_dependencies/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def proposed(self, user=None, **data):
        self.client.force_authenticate(user or self.fixture.owner)
        payload = {
            "customer": self.customer.uuid.hex,
            "components": [
                {"name": "web tier", "resources": [self.resources["api"].uuid.hex]},
                {
                    "name": "database",
                    "resources": [self.resources["db"].uuid.hex],
                },
                {
                    "name": "jobs",
                    "resources": [
                        self.resources["worker"].uuid.hex,
                        self.resources["lb"].uuid.hex,
                    ],
                },
            ],
        }
        payload.update(data)
        return self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "detect_dependencies/",
            payload,
            format="json",
        )

    def test_proposed_components_before_the_environment_exists(self):
        response = self.proposed()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            sorted(
                (d["from_component"], d["to_component"], d["port"])
                for d in response.data["dependencies"]
            ),
            [
                ("jobs", "database", 5432),
                ("jobs", "web tier", 443),
                ("web tier", "database", 5432),
            ],
        )
        self.assertEqual(response.data["dependencies"][0]["type"], "depends_on")
        self.assertFalse(models.Dependency.objects.exists())

    def test_proposed_resources_of_another_organization_are_refused(self):
        stranger = marketplace_factories.ResourceFactory()
        response = self.proposed(
            components=[{"name": "x", "resources": [stranger.uuid.hex]}]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.proposed(
            components=[
                {"name": "x", "resources": [self.resources["api"].uuid.hex]},
                {"name": "y", "resources": [self.resources["api"].uuid.hex]},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_member_cannot_detect_proposed(self):
        response = self.proposed(user=self.fixture.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class NetworkReachabilityTest(SecurityGroupTestBase):
    """An edge needs a network path between the two ports, an egress rule of
    the source that lets the traffic out, and ports filtered by groups."""

    def setUp(self):
        super().setUp()
        self.app_sg = self.group("app", self.tenant)
        self.db_sg = self.group("db", self.tenant)
        self.rule(self.db_sg, 5432, remote_group=self.app_sg)
        self.allow_all_egress(self.app_sg)

    def pair(self, app_subnet=None, db_subnet=None, **app_port):
        app = self.instance_resource(
            "app", "10.0.0.5", self.app_sg, subnet=app_subnet, **app_port
        )
        db = self.instance_resource("db", "10.0.1.6", self.db_sg, subnet=db_subnet)
        return self.detect_proposed({"app": [app], "db": [db]})

    def test_same_network_gives_an_edge_and_names_it(self):
        data = self.pair()
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        edge = data["dependencies"][0]
        self.assertEqual(edge["confidence"], "high")
        self.assertEqual(
            edge["detail"]["via"],
            {"network": self.network.name, "subnet": self.subnet.name},
        )
        self.assertEqual(edge["detail"]["rules"][0]["egress"], "default")
        self.assertEqual(data["hints"], [])

    def test_two_subnets_of_one_network_are_reachable(self):
        other = openstack_factories.SubNetFactory(
            network=self.network,
            tenant=self.tenant,
            service_settings=self.service_settings,
            project=self.project,
            cidr="10.0.1.0/24",
        )
        data = self.pair(db_subnet=other)
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(
            data["dependencies"][0]["detail"]["via"], {"network": self.network.name}
        )

    def test_networks_without_a_router_give_no_edge_but_a_hint(self):
        _network, other = self.make_network(self.tenant, "10.0.1.0/24")
        data = self.pair(db_subnet=other)
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(
            [
                (h["from_component"], h["to_component"], h["port"], h["reason"])
                for h in data["hints"]
            ],
            [("app", "db", 5432, "no shared network or router")],
        )
        self.assertEqual(data["hints"][0]["confidence"], "low")

    def test_subnets_joined_by_a_router_give_an_edge(self):
        router = openstack_factories.RouterFactory(
            tenant=self.tenant, project=self.project, name="core"
        )
        self.subnet.router = router
        self.subnet.save()
        _network, other = self.make_network(self.tenant, "10.0.1.0/24", router=router)
        data = self.pair(db_subnet=other)
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(
            data["dependencies"][0]["detail"]["via"],
            {"router": "core", "subnet": self.subnet.name, "to_subnet": other.name},
        )

    def test_router_interface_ports_join_subnets_too(self):
        router = openstack_factories.RouterFactory(
            tenant=self.tenant, project=self.project, name="edge"
        )
        _network, other = self.make_network(self.tenant, "10.0.1.0/24")
        for subnet, ip in ((self.subnet, "10.0.0.1"), (other, "10.0.1.1")):
            interface = openstack_factories.PortFactory(
                tenant=self.tenant,
                service_settings=self.service_settings,
                project=self.project,
                network=subnet.network,
                subnet=subnet,
                device_owner="network:router_interface",
                device_id=router.backend_id,
                fixed_ips=[{"ip_address": ip, "subnet_id": subnet.backend_id}],
            )
            router.ports.add(interface)
        data = self.pair(db_subnet=other)
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(data["dependencies"][0]["detail"]["via"]["router"], "edge")

    def test_a_protocol_given_by_number_is_read_by_name(self):
        SecurityGroupRule.objects.filter(
            security_group=self.db_sg, direction=SecurityGroupRuleDirections.INGRESS
        ).update(protocol="6")
        data = self.pair()
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(data["dependencies"][0]["protocol"], "tcp")

    def test_tcp_and_udp_on_one_port_give_one_edge_on_either(self):
        self.rule(self.db_sg, 5432, protocol="udp", remote_group=self.app_sg)
        data = self.pair()
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertIsNone(data["dependencies"][0]["protocol"])
        self.assertEqual(
            sorted(r["protocol"] for r in data["dependencies"][0]["detail"]["rules"]),
            ["tcp", "udp"],
        )

    def test_an_ipv6_rule_gives_no_edge_between_ipv4_ports(self):
        SecurityGroupRule.objects.filter(
            security_group=self.db_sg, direction=SecurityGroupRuleDirections.INGRESS
        ).update(ethertype="IPv6")
        data = self.pair()
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(data["hints"], [])

    def test_restricted_egress_blocks_the_edge(self):
        models_rule = SecurityGroupRule.objects.get(
            security_group=self.app_sg, direction=SecurityGroupRuleDirections.EGRESS
        )
        models_rule.delete()
        self.rule(
            self.app_sg,
            443,
            cidr="0.0.0.0/0",
            direction=SecurityGroupRuleDirections.EGRESS,
        )
        data = self.pair()
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(
            [h["reason"] for h in data["hints"]],
            ["the egress rules of the source do not admit it"],
        )

    def test_egress_rule_for_the_target_group_admits_the_edge(self):
        SecurityGroupRule.objects.filter(
            security_group=self.app_sg, direction=SecurityGroupRuleDirections.EGRESS
        ).delete()
        self.rule(
            self.app_sg,
            5432,
            remote_group=self.db_sg,
            direction=SecurityGroupRuleDirections.EGRESS,
        )
        data = self.pair()
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(
            data["dependencies"][0]["detail"]["rules"][0]["egress"]["remote_group"],
            "db-sg",
        )

    def test_port_without_port_security_gives_no_edge(self):
        data = self.pair(port_security_enabled=False)
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(
            data["unfiltered_ports"],
            [
                {
                    "component": "app",
                    "instance": "app-1",
                    "port": data["unfiltered_ports"][0]["port"],
                    "ips": ["10.0.0.5"],
                }
            ],
        )

    def test_any_protocol_from_another_group_is_a_hint_without_port(self):
        SecurityGroupRule.objects.filter(security_group=self.db_sg).delete()
        self.rule(self.db_sg, None, remote_group=self.app_sg, protocol="")
        data = self.pair()
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(
            [
                (h["from_component"], h["to_component"], h["port"])
                for h in data["hints"]
            ],
            [("app", "db", None)],
        )


class CidrRuleScopeTest(SecurityGroupTestBase):
    """A CIDR rule matches addresses the target can reach, and a rule for a
    whole range is a weak hint, not a set of confident edges."""

    def setUp(self):
        super().setUp()
        self.db_sg = self.group("db", self.tenant)
        self.app_sg = self.group("app", self.tenant)
        self.allow_all_egress(self.app_sg)

    def test_overlapping_ranges_of_two_tenants_give_no_cross_tenant_edge(self):
        self.rule(self.db_sg, 5432, cidr="10.0.0.5/32")
        db = self.instance_resource("db", "10.0.0.6", self.db_sg)
        other_tenant = openstack_factories.TenantFactory(project=self.project)
        _network, other_subnet = self.make_network(other_tenant, "10.0.0.0/24")
        other_sg = self.group("app", other_tenant)
        app = self.instance_resource(
            "app", "10.0.0.5", other_sg, tenant=other_tenant, subnet=other_subnet
        )
        data = self.detect_proposed({"app": [app], "db": [db]})
        self.assertEqual(data["dependencies"], [])
        self.assertEqual(data["hints"], [])

    def test_specific_address_in_the_same_subnet_gives_a_confident_edge(self):
        self.rule(self.db_sg, 5432, cidr="10.0.0.5/32")
        db = self.instance_resource("db", "10.0.0.6", self.db_sg)
        app = self.instance_resource("app", "10.0.0.5", self.app_sg)
        data = self.detect_proposed({"app": [app], "db": [db]})
        self.assertEqual(self.edges_of(data), [("app", "db", 5432)])
        self.assertEqual(data["dependencies"][0]["confidence"], "high")
        self.assertEqual(data["broad_rules"], [])

    def components(self, count):
        """db, and count components on the subnet, the first of them with a
        remote-group rule of its own."""
        self.rule(self.db_sg, 5432, cidr="10.0.0.0/24")
        self.rule(self.db_sg, 5432, remote_group=self.app_sg)
        components = {"db": [self.instance_resource("db", "10.0.0.2", self.db_sg)]}
        for index in range(count):
            group = self.app_sg if index == 0 else self.group(f"c{index}", self.tenant)
            if index:
                self.allow_all_egress(group)
            components[f"c{index}"] = [
                self.instance_resource(f"c{index}", f"10.0.0.{10 + index}", group)
            ]
        return components

    def test_subnet_wide_rule_gives_low_confidence_edges_ranked_last(self):
        data = self.detect_proposed(self.components(3))
        self.assertEqual(
            [(d["from_component"], d["confidence"]) for d in data["dependencies"]],
            [("c0", "high"), ("c1", "low"), ("c2", "low")],
        )
        low = data["dependencies"][1]["detail"]
        self.assertEqual(low["confidence"], "low")
        self.assertEqual(low["reason"], "rule admits the whole subnet/range")
        self.assertEqual(
            data["broad_rules"],
            [
                {
                    "to_component": "db",
                    "port": 5432,
                    "protocol": "tcp",
                    "cidr": "10.0.0.0/24",
                    "security_group": "db-sg",
                    "sources_count": 3,
                    "summarized": False,
                }
            ],
        )

    def test_rule_admitting_many_components_is_only_summarized(self):
        data = self.detect_proposed(self.components(7))
        # Only the remote-group edge; the range is one summarized hint.
        self.assertEqual(self.edges_of(data), [("c0", "db", 5432)])
        self.assertEqual(data["dependencies"][0]["confidence"], "high")
        self.assertEqual(len(data["broad_rules"]), 1)
        self.assertEqual(data["broad_rules"][0]["sources_count"], 7)
        self.assertTrue(data["broad_rules"][0]["summarized"])

    def test_stored_detection_skips_summarized_rules(self):
        components = self.components(7)
        for name, resources in components.items():
            component = self.db if name == "db" else self.component(name)
            bindings.bind(component, resources[0], enums.BindingOrigins.MANUAL)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "detect_dependencies/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [
                (d["from_component_name"], d["to_component_name"])
                for d in response.data["created"]
            ],
            [("c0", "db")],
        )
        self.assertTrue(response.data["broad_rules"][0]["summarized"])
        self.assertEqual(models.Dependency.objects.count(), 1)
