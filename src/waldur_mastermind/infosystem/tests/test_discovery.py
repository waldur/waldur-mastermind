from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import bindings, discovery, enums
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class DiscoveryTest(test.APITestCase):
    def setUp(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": True}
        )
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
        self.assertEqual(web["role"], enums.ComponentRoles.APPLICATION)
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
            infosystem=factories.InfosystemFactory(customer=self.customer, name="Tax"),
            name="db",
            selector={"type": "manual"},
        )
        resource = self.resource(self.db, "shared-db")
        bindings.bind(holder, resource, enums.BindingOrigins.MANUAL)
        found, held = self.suggestions()
        self.assertNotIn("shared-db", found)
        self.assertEqual(
            [(h["name"], h["infosystem_name"]) for h in held], [("shared-db", "Tax")]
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
        url = factories.InfosystemFactory.get_url() + "discover/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url, {"customer": self.customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["suggestions"])

        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(url, {"customer": self.customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        infosystem = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemFactory.get_url(infosystem) + "discover_components/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_project_of_another_organization_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemFactory.get_url() + "discover/",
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

        url = factories.InfosystemFactory.get_url() + "discover/"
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
