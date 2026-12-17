from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import bindings, discovery, enums
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack.tests import factories as openstack_factories

from . import factories


class DiscoveryTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_INFOSYSTEM)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        category = marketplace_factories.CategoryFactory(title="Databases")
        self.vm = marketplace_factories.OfferingFactory(name="Virtual machine")
        self.db = marketplace_factories.OfferingFactory(
            name="Managed PostgreSQL", category=category
        )
        for name in ("etax-web-1", "etax-web-2", "etax-web-3", "etax-web-test"):
            self.resource(self.vm, name)
        self.resource(self.db, "etax-db")

    def resource(self, offering, name, project=None, state=ResourceStates.OK):
        return marketplace_factories.ResourceFactory(
            offering=offering,
            plan=marketplace_factories.PlanFactory(offering=offering),
            project=project or self.project,
            name=name,
            state=state,
        )

    def suggestions(self, project=None):
        result = discovery.discover(self.customer, project)
        return {s["name"]: s for s in result["suggestions"]}, result["held"]

    def test_numbered_resources_become_one_component(self):
        found, _ = self.suggestions()
        web = found["etax-web"]
        self.assertEqual(web["expected_min"], 3)
        self.assertEqual(web["role"], enums.ComponentRoles.WEB)
        self.assertEqual(len(web["resources"]), 3)

    def test_a_pattern_that_would_take_other_resources_is_not_suggested(self):
        # "etax-web-*" would also pick etax-web-test, so the pattern is not
        # offered; a manual component is.
        found, _ = self.suggestions()
        self.assertEqual(found["etax-web"]["selector"], {"type": "manual"})
        self.assertEqual(
            found["etax-web-test"]["selector"]["name_glob"], "etax-web-test"
        )

    def test_clean_pattern_is_suggested_when_unambiguous(self):
        vm2 = marketplace_factories.OfferingFactory(name="Virtual machine")
        for name in ("api-1", "api-2"):
            self.resource(vm2, name)
        found, _ = self.suggestions()
        self.assertEqual(
            found["api"]["selector"],
            {"type": "resource", "offering_uuid": vm2.uuid.hex, "name_glob": "api*"},
        )

    def test_role_from_the_offering(self):
        found, _ = self.suggestions()
        self.assertEqual(found["etax-db"]["role"], enums.ComponentRoles.DATABASE)

    def test_held_resources_are_listed_with_their_holder(self):
        holder = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(
                customer=self.customer, name="Tax"
            ),
            name="db",
            selector={"type": "manual"},
        )
        resource = self.resource(self.db, "shared-db")
        bindings.bind(holder, resource, enums.BindingOrigins.MANUAL)
        found, held = self.suggestions()
        self.assertNotIn("shared-db", found)
        self.assertEqual(
            [(h["name"], h["environment_name"]) for h in held], [("shared-db", "Tax")]
        )

    def test_project_scope_and_unbound_states(self):
        other = structure_factories.ProjectFactory(customer=self.customer)
        self.resource(self.vm, "elsewhere", project=other)
        self.resource(self.vm, "gone", state=ResourceStates.TERMINATED)
        found, _ = self.suggestions(self.project)
        self.assertNotIn("elsewhere", found)
        self.assertNotIn("gone", found)
        found, _ = self.suggestions()
        self.assertIn("elsewhere", found)

    def test_endpoints_and_permissions(self):
        url = factories.InfosystemEnvironmentFactory.get_url() + "discover/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url, {"customer": self.customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["suggestions"])

        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(url, {"customer": self.customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, project=self.project
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(environment)
            + "discover_components/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_project_of_another_organization_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "discover/",
            {
                "customer": self.customer.uuid.hex,
                "project": structure_factories.ProjectFactory().uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_limited_to_chosen_resources(self):
        vm2 = marketplace_factories.OfferingFactory(name="Virtual machine")
        api_1 = self.resource(vm2, "api-1")
        api_2 = self.resource(vm2, "api-2")
        self.resource(vm2, "api-3")
        db = discovery.discover(self.customer, resource_uuids=[api_1.uuid.hex])
        self.assertEqual(
            [s["name"] for s in db["suggestions"]], ["api"], db["suggestions"]
        )
        # "api*" would also take api-3, which was not chosen.
        self.assertEqual(db["suggestions"][0]["selector"], {"type": "manual"})

        url = factories.InfosystemEnvironmentFactory.get_url() + "discover/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "resources": [api_1.uuid.hex, api_2.uuid.hex],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [len(s["resources"]) for s in response.data["suggestions"]], [2]
        )

    def test_chosen_tenant_is_a_container(self):
        tenant_offering = marketplace_factories.OfferingFactory(type="OpenStack.Tenant")
        chosen = self.resource(tenant_offering, "registry-prod")
        self.resource(tenant_offering, "registry-staging")
        result = discovery.discover(self.customer, resource_uuids=[chosen.uuid.hex])
        self.assertEqual(result["suggestions"], [])
        self.assertEqual([c["name"] for c in result["containers"]], ["registry-prod"])

    def test_tenants_and_clusters_are_containers_not_suggestions(self):
        tenant_offering = marketplace_factories.OfferingFactory(
            name="OpenStack tenant", type="OpenStack.Tenant"
        )
        cluster_offering = marketplace_factories.OfferingFactory(
            name="Kubernetes", type="Marketplace.Rancher"
        )
        self.resource(tenant_offering, "registry-prod")
        self.resource(cluster_offering, "apps-cluster")
        found, _ = self.suggestions()
        self.assertNotIn("registry-prod", found)
        self.assertNotIn("apps-cluster", found)
        result = discovery.discover(self.customer)
        self.assertEqual(
            sorted(
                (c["name"], c["offering_name"], c["offering_type"], c["project_name"])
                for c in result["containers"]
            ),
            [
                (
                    "apps-cluster",
                    "Kubernetes",
                    "Marketplace.Rancher",
                    self.project.name,
                ),
                (
                    "registry-prod",
                    "OpenStack tenant",
                    "OpenStack.Tenant",
                    self.project.name,
                ),
            ],
        )

    def test_a_bound_tenant_is_held_not_a_container(self):
        tenant_offering = marketplace_factories.OfferingFactory(type="OpenStack.Tenant")
        tenant = self.resource(tenant_offering, "registry-prod")
        holder = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer),
            name="network",
            selector={"type": "manual"},
        )
        bindings.bind(holder, tenant, enums.BindingOrigins.MANUAL)
        result = discovery.discover(self.customer)
        self.assertEqual(result["containers"], [])
        self.assertEqual([h["name"] for h in result["held"]], ["registry-prod"])

    def test_containers_are_in_the_response(self):
        self.resource(
            marketplace_factories.OfferingFactory(type="OpenStack.Tenant"), "t1"
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "discover/",
            {"customer": self.customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([c["name"] for c in response.data["containers"]], ["t1"])

    def staging_and_production(self):
        self.project.name = "Population registry (production)"
        self.project.save()
        staging = structure_factories.ProjectFactory(
            customer=self.customer, name="Population registry (staging)"
        )
        prod_vm = marketplace_factories.OfferingFactory(name="VM in prod")
        staging_vm = marketplace_factories.OfferingFactory(name="VM in staging")
        for name in ("registry-web-1", "registry-web-2"):
            self.resource(prod_vm, name)
        self.resource(staging_vm, "registry-web-1", project=staging)
        return staging

    def test_same_stem_in_two_projects_is_named_after_the_project(self):
        self.staging_and_production()
        found, _ = self.suggestions()
        self.assertIn("registry-web (Population registry (production))", found)
        self.assertIn("registry-web (Population registry (staging))", found)
        self.assertNotIn("registry-web", found)
        self.assertNotIn("registry-web 2", found)

    def test_project_scope_keeps_the_plain_name(self):
        staging = self.staging_and_production()
        found, _ = self.suggestions(staging)
        self.assertEqual(list(found), ["registry-web"])

    def test_taken_name_takes_the_project_then_a_number(self):
        self.staging_and_production()
        taken = {
            "registry-web (Population registry (staging))",
            "etax-db",
        }
        result = discovery.discover(self.customer, taken_names=taken)
        names = {s["name"] for s in result["suggestions"]}
        self.assertIn("registry-web (Population registry (staging)) 2", names)
        self.assertIn("registry-web (Population registry (production))", names)
        # A stem of one project only: the project, then no number needed.
        self.assertIn(f"etax-db ({self.project.name})", names)

    def test_same_stem_in_one_project_on_two_offerings_is_numbered(self):
        other_vm = marketplace_factories.OfferingFactory(name="Other VM")
        self.resource(other_vm, "etax-db")
        found, _ = self.suggestions()
        self.assertIn("etax-db", found)
        self.assertIn("etax-db 2", found)


class OpenStackDiscoveryTest(test.APITestCase):
    """Discovery of an OpenStack tenant: volumes come with their instances,
    and roles are read from names and security-group rules."""

    def setUp(self):
        factories.enable_environments()
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.tenant = openstack_factories.TenantFactory(project=self.project)
        self.vm = marketplace_factories.OfferingFactory(
            name="Lab cloud", type="OpenStack.Instance"
        )
        self.volumes = marketplace_factories.OfferingFactory(
            name="Lab cloud", type="OpenStack.Volume"
        )

    def instance(self, name, rules=()):
        """An instance holding one security group with the rules
        (port, cidr) or (port, remote group name)."""
        instance = openstack_factories.InstanceFactory(
            name=name, tenant=self.tenant, project=self.project
        )
        if rules:
            group = openstack_factories.SecurityGroupFactory(
                name=f"{name}-sg", tenant=self.tenant, project=self.project
            )
            group.rules.all().delete()
            for port, remote in rules:
                openstack_factories.SecurityGroupRuleFactory(
                    security_group=group,
                    direction="ingress",
                    protocol="tcp",
                    from_port=port,
                    to_port=port,
                    cidr=remote if "/" in remote else None,
                    remote_group=None
                    if "/" in remote
                    else openstack_factories.SecurityGroupFactory(
                        name=remote, tenant=self.tenant, project=self.project
                    ),
                )
            instance.security_groups.add(group)
        self.resource(self.vm, name, instance)
        return instance

    def volume(self, name, instance=None):
        volume = openstack_factories.VolumeFactory(
            name=name, tenant=self.tenant, project=self.project, instance=instance
        )
        self.resource(self.volumes, name, volume)
        return volume

    def resource(self, offering, name, scope):
        return marketplace_factories.ResourceFactory(
            offering=offering,
            plan=marketplace_factories.PlanFactory(offering=offering),
            project=self.project,
            name=name,
            state=ResourceStates.OK,
            scope=scope,
        )

    def suggestions(self):
        result = discovery.discover(self.customer, self.project)
        return {s["name"]: s for s in result["suggestions"]}

    def test_volumes_attached_to_an_instance_come_with_it(self):
        db = self.instance("db-1")
        self.volume("", db)  # a boot volume: unnamed
        self.volume("db-1-data", db)
        self.volume("scratch")
        found = self.suggestions()
        self.assertEqual(set(found), {"db", "scratch"})
        self.assertEqual([r["name"] for r in found["db"]["resources"]], ["db-1"])

    def test_roles_from_the_resource_names(self):
        self.instance("bastion")
        self.instance("jump-1")
        self.instance("www-1")
        found = self.suggestions()
        self.assertEqual(found["bastion"]["role"], enums.ComponentRoles.ACCESS)
        self.assertEqual(found["jump"]["role"], enums.ComponentRoles.ACCESS)
        self.assertEqual(found["www"]["role"], enums.ComponentRoles.WEB)

    def test_roles_from_the_security_group_rules(self):
        self.instance("node-a-1", [(443, "0.0.0.0/0"), (22, "other")])
        self.instance("node-b-1", [(22, "0.0.0.0/0")])
        self.instance("node-c-1", [(5432, "app")])
        self.instance("node-d-1", [(6379, "app")])
        self.instance("node-e-1", [(8080, "web")])
        found = self.suggestions()
        self.assertEqual(found["node-a"]["role"], enums.ComponentRoles.WEB)
        self.assertEqual(found["node-b"]["role"], enums.ComponentRoles.ACCESS)
        self.assertEqual(found["node-c"]["role"], enums.ComponentRoles.DATABASE)
        self.assertEqual(found["node-d"]["role"], enums.ComponentRoles.CACHE)
        self.assertEqual(found["node-e"]["role"], enums.ComponentRoles.APPLICATION)

    def test_a_name_wins_over_the_rules(self):
        # A database also reachable over ssh from anywhere is still the database.
        self.instance("postgres-1", [(22, "0.0.0.0/0")])
        self.assertEqual(
            self.suggestions()["postgres"]["role"], enums.ComponentRoles.DATABASE
        )
