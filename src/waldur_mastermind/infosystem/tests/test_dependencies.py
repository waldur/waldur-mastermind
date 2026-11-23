from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core.models import Feature
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import bindings, dependencies, enums, models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack.models import SecurityGroupRule
from waldur_openstack.tests import factories as openstack_factories

from . import factories
from .test_infosystems import InfosystemTestBase

LIST_URL = reverse("infosystem-dependency-list")


def detail_url(dependency):
    return reverse("infosystem-dependency-detail", kwargs={"uuid": dependency.uuid.hex})


class DependencyTestBase(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.infosystem = factories.InfosystemFactory(customer=self.customer)
        self.api = self.component("api")
        self.db = self.component("db")
        self.worker = self.component("worker")

    def component(self, name, infosystem=None):
        return factories.ComponentFactory(
            infosystem=infosystem or self.infosystem,
            name=name,
            selector={"type": "manual"},
        )

    def edge(self, source, target, **kwargs):
        kwargs.setdefault("confirmed", True)
        return models.Dependency.objects.create(
            infosystem=source.infosystem,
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
        self.assertEqual(str(response.data["infosystem"]), self.infosystem.uuid.hex)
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

    def test_components_of_two_infosystems_are_refused(self):
        other = self.component(
            "elsewhere", factories.InfosystemFactory(customer=self.customer)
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

    def test_list_filters_by_infosystem(self):
        self.edge(self.api, self.db)
        other = factories.InfosystemFactory(customer=self.customer)
        self.edge(self.component("a", other), self.component("b", other))
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            LIST_URL, {"infosystem_uuid": self.infosystem.uuid.hex}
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
            factories.InfosystemFactory.get_url() + "detect_dependencies/",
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
            dependencies.find_cycle(self.infosystem.pk, self.worker, self.api)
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


class SecurityGroupDetectionTest(DependencyTestBase):
    """api and worker reach db on 5432: api through its security group, the
    worker through a rule for its address. A load balancer reaches api on
    443."""

    def setUp(self):
        super().setUp()
        self.lb = self.component("lb")
        self.tenant = openstack_factories.TenantFactory(project=self.project)
        self.settings = self.tenant.service_settings
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.customer, type="OpenStack.Instance"
        )
        self.groups = {
            name: openstack_factories.SecurityGroupFactory(
                name=f"{name}-sg",
                tenant=self.tenant,
                service_settings=self.settings,
                project=self.project,
            )
            for name in ("api", "db", "worker", "lb")
        }
        self.rule("db", 5432, remote_group=self.groups["api"])
        self.rule("db", 5432, cidr="10.0.0.7/32")
        self.rule("api", 443, remote_group=self.groups["lb"])
        # Not a dependency: open to all, any port, egress, or a wide range.
        self.rule("db", 22, cidr="0.0.0.0/0")
        self.rule("db", None, remote_group=self.groups["worker"], protocol="")
        self.rule(
            "api",
            8080,
            remote_group=self.groups["db"],
            direction=SecurityGroupRule.EGRESS,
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

    def rule(self, group, port, to_port=None, protocol="tcp", **kwargs):
        kwargs.setdefault("cidr", None)
        return openstack_factories.SecurityGroupRuleFactory(
            security_group=self.groups[group],
            protocol=protocol,
            from_port=port,
            to_port=to_port if to_port is not None else port,
            **kwargs,
        )

    def instance_resource(self, name, ip):
        instance = openstack_factories.InstanceFactory(
            name=f"{name}-1",
            tenant=self.tenant,
            service_settings=self.settings,
            project=self.project,
        )
        if name == "worker":
            # Through its port, not the instance itself.
            port = self.port(instance, ip)
            port.security_groups.add(self.groups[name])
        else:
            instance.security_groups.add(self.groups[name])
            self.port(instance, ip)
        return marketplace_factories.ResourceFactory(
            name=f"{name}-1",
            project=self.project,
            offering=self.offering,
            scope=instance,
            state=ResourceStates.OK,
        )

    def port(self, instance, ip):
        return openstack_factories.PortFactory(
            instance=instance,
            tenant=self.tenant,
            service_settings=self.settings,
            project=self.project,
            fixed_ips=[{"ip_address": ip, "subnet_id": "subnet"}],
        )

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
            factories.InfosystemFactory.get_url(self.infosystem)
            + "detect_dependencies/"
        )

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
            factories.InfosystemFactory.get_url(self.infosystem)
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
            factories.InfosystemFactory.get_url() + "detect_dependencies/",
            payload,
            format="json",
        )

    def test_proposed_components_before_the_infosystem_exists(self):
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
