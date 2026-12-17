from rest_framework import status

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_environments import InfosystemEnvironmentTestBase

HIDDEN = (
    "description",
    "selector",
    "expected_min",
    "expected_max",
    "intended_plan",
    "declared",
    "live_bindings_count",
)


class ComponentDetailsBase(InfosystemEnvironmentTestBase):
    """An organization-wide infosystem whose components connect to project A,
    to project B, or to both. The project-level user is a member of A."""

    def setUp(self):
        super().setUp()
        self.project_a = self.project
        self.project_b = structure_factories.ProjectFactory(customer=self.customer)
        self.user = self.fixture.member
        # Resources first, so that nothing binds them on its own.
        self.resource_a = marketplace_factories.ResourceFactory(
            project=self.project_a, name="web-a"
        )
        self.resource_b = marketplace_factories.ResourceFactory(
            project=self.project_b, name="db-b"
        )
        self.mixed_a = marketplace_factories.ResourceFactory(
            project=self.project_a, name="cache-a"
        )
        self.mixed_b = marketplace_factories.ResourceFactory(
            project=self.project_b, name="cache-b"
        )
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer
        )
        self.in_a = self.component(
            "in A",
            {"type": "resource", "project_uuid": self.project_a.uuid.hex},
            [self.resource_a],
        )
        self.in_b = self.component(
            "in B",
            {
                "type": "resource",
                "project_uuid": self.project_b.uuid.hex,
                "name_glob": "db-*",
            },
            [self.resource_b],
            description="Database of project B",
        )
        self.mixed = self.component(
            "mixed",
            {"type": "resource", "name_glob": "cache-*"},
            [self.mixed_a, self.mixed_b],
        )
        self.not_bound_yet = self.component(
            "not bound yet",
            {"type": "resource", "project_uuid": self.project_a.uuid.hex},
            [],
        )
        self.planned = factories.ComponentFactory(
            environment=self.environment,
            name="planned",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=marketplace_factories.PlanFactory(),
        )
        self.external = factories.ComponentFactory(
            environment=self.environment,
            name="external",
            kind=enums.ComponentKinds.EXTERNAL,
            declared={"availability": "99.9"},
        )

    def component(self, name, selector, resources, **kwargs):
        component = factories.ComponentFactory(
            environment=self.environment,
            name=name,
            selector=selector,
            expected_min=1,
            expected_max=3,
            **kwargs,
        )
        for resource in resources:
            factories.BindingFactory(
                component=component,
                resource=resource,
                resource_uuid=resource.uuid.hex,
                resource_name=resource.name,
            )
        return component

    def listed(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ComponentFactory.get_url(),
            {"environment_uuid": self.environment.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["name"]: item for item in response.data}


class ProjectLevelUserTest(ComponentDetailsBase):
    def assert_limited(self, item):
        self.assertTrue(item["details_hidden"])
        for field in HIDDEN:
            self.assertIsNone(item[field], field)
        # What stays: enough to name the component.
        for field in ("uuid", "name", "kind", "role", "environment"):
            self.assertIsNotNone(item[field], field)

    def test_list_limits_components_that_reach_other_projects(self):
        items = self.listed(self.user)
        self.assertEqual(len(items), 6)
        for name in ("in B", "mixed"):
            self.assert_limited(items[name])
        for name in ("in A", "not bound yet", "planned", "external"):
            self.assertFalse(items[name]["details_hidden"], name)
        self.assertEqual(
            items["in A"]["selector"]["project_uuid"], self.project_a.uuid.hex
        )
        self.assertEqual(items["in A"]["live_bindings_count"], 1)
        self.assertEqual(items["in A"]["expected_min"], 1)
        self.assertEqual(items["not bound yet"]["live_bindings_count"], 0)
        self.assertEqual(items["external"]["declared"], {"availability": "99.9"})
        self.assertIsNotNone(items["planned"]["intended_plan"])

    def test_retrieve_limits_component_of_another_project(self):
        self.client.force_authenticate(self.user)
        for component in (self.in_b, self.mixed):
            response = self.client.get(factories.ComponentFactory.get_url(component))
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assert_limited(response.data)
            self.assertNotIn(self.project_b.uuid.hex, str(response.data))

    def test_list_does_not_mention_the_other_project(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ComponentFactory.get_url())
        self.assertNotIn(self.project_b.uuid.hex, str(response.data))
        self.assertNotIn("Database of project B", str(response.data))

    def test_selector_of_a_project_environment_cannot_reach_other_projects(self):
        self.environment.project = self.project_a
        self.environment.save()
        self.in_b.delete()
        self.mixed.delete()
        resource = marketplace_factories.ResourceFactory(
            project=self.project_a, name="web-2"
        )
        unscoped = self.component(
            "unscoped", {"type": "resource", "name_glob": "web-*"}, [resource]
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ComponentFactory.get_url(unscoped))
        self.assertFalse(response.data["details_hidden"])
        self.assertEqual(response.data["selector"]["name_glob"], "web-*")

    def test_ended_binding_in_another_project_does_not_limit(self):
        other = marketplace_factories.ResourceFactory(project=self.project_b)
        binding = factories.BindingFactory(
            component=self.in_a, resource=other, resource_uuid=other.uuid.hex
        )
        binding.unbound_at = binding.bound_at
        binding.save()
        self.assertFalse(self.listed(self.user)["in A"]["details_hidden"])

    def test_live_binding_in_another_project_limits(self):
        factories.BindingFactory(
            component=self.not_bound_yet,
            resource=self.mixed_b,
            resource_uuid=self.mixed_b.uuid.hex,
            scope_kind="deployment",
            scope_name="x",
        )
        self.assertTrue(self.listed(self.user)["not bound yet"]["details_hidden"])


class OrganizationUserTest(ComponentDetailsBase):
    def test_owner_staff_and_support_see_everything(self):
        for user in (
            self.fixture.owner,
            self.fixture.staff,
            structure_factories.UserFactory(is_support=True),
        ):
            items = self.listed(user)
            for item in items.values():
                self.assertFalse(item["details_hidden"], (user, item["name"]))
            self.assertEqual(items["mixed"]["live_bindings_count"], 2)
            self.assertEqual(
                items["in B"]["selector"]["project_uuid"], self.project_b.uuid.hex
            )
            self.assertEqual(items["in B"]["description"], "Database of project B")

    def test_owner_writes_null_as_empty(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.ComponentFactory.get_url(self.in_a),
            {"description": None, "selector": None},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.in_a.refresh_from_db()
        self.assertEqual(self.in_a.description, "")
        self.assertEqual(self.in_a.selector, {})
