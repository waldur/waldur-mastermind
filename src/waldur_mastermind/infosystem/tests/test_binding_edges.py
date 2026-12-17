from fnmatch import fnmatchcase

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.utils import move_project
from waldur_mastermind.infosystem import (
    analysis,
    bindings,
    discovery,
    enums,
    models,
    tasks,
)
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_bindings import BindingTestBase


class ProjectMoveTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        self.new_customer = structure_factories.CustomerFactory()
        self.new_owner = structure_factories.UserFactory()
        self.new_customer.add_user(self.new_owner, CustomerRole.OWNER)

    def move(self):
        with self.captureOnCommitCallbacks(execute=True):
            move_project(self.project, self.new_customer)

    def test_org_wide_bindings_end_when_the_project_moves(self):
        vm = self.vm("kp-web-1")
        self.assertTrue(self.live(self.web).exists())
        self.move()
        binding = self.web.bindings.get(resource=vm)
        self.assertEqual(binding.unbind_reason, bindings.LEFT_INFOSYSTEM)
        self.environment.refresh_from_db()
        self.assertNotEqual(self.environment.state, enums.InfosystemStates.RETIRED)

    def test_new_owner_does_not_see_the_old_environment_in_discovery(self):
        self.vm("kp-web-1")
        self.move()
        self.client.force_authenticate(self.new_owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url() + "discover/",
            {"customer": self.new_customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn(self.environment.name, str(response.data))
        self.assertNotIn(self.environment.uuid.hex, str(response.data))

    def test_discovery_hides_holders_the_caller_cannot_see(self):
        # A hold the move handler did not end, as when it ran with side
        # effects off: the resource is listed, its holder is not named.
        project = structure_factories.ProjectFactory(customer=self.new_customer)
        resource = marketplace_factories.ResourceFactory(
            project=project,
            offering=self.offering,
            plan=self.plan,
            name="x-1",
            state=ResourceStates.OK,
        )
        models.Binding.objects.create(
            component=self.web, resource=resource, resource_uuid=resource.uuid.hex
        )
        result = discovery.discover(self.new_customer, user=self.new_owner)
        (row,) = result["held"]
        self.assertEqual(row["name"], "x-1")
        self.assertIsNone(row["environment_name"])
        self.assertIsNone(row["environment_uuid"])
        self.assertIsNone(row["component_name"])


class InfosystemEnvironmentUpdateTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.owner)

    def patch(self, **data):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                factories.InfosystemEnvironmentFactory.get_url(self.environment), data
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_retiring_ends_bindings_at_once(self):
        self.vm("kp-web-1")
        self.patch(state=enums.InfosystemStates.RETIRED)
        self.assertFalse(self.live(self.web).exists())
        self.assertEqual(
            self.web.bindings.get().unbind_reason, bindings.INFOSYSTEM_RETIRED
        )

    def test_limiting_to_a_project_narrows_bindings_at_once(self):
        other = structure_factories.ProjectFactory(customer=self.customer)
        inside = self.vm("kp-web-1")
        outside = self.vm("kp-web-2", project=other)
        self.patch(project=self.project.uuid.hex)
        self.assertEqual([b.resource for b in self.live(self.web)], [inside])
        self.assertEqual(
            self.web.bindings.get(resource=outside).unbind_reason,
            bindings.LEFT_INFOSYSTEM,
        )


class ManualBindStateTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        self.api = factories.ComponentFactory(
            environment=self.environment, name="api", selector={"type": "manual"}
        )
        self.client.force_authenticate(self.fixture.owner)

    def bind(self, resource):
        return self.client.post(
            factories.ComponentFactory.get_url(self.api) + "bind/",
            {"resource": resource.uuid.hex},
        )

    def test_terminated_and_creating_resources_are_refused(self):
        for state in (ResourceStates.TERMINATED, ResourceStates.CREATING):
            resource = self.vm(f"ns-{state}", state=state)
            response = self.bind(resource)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
        self.assertFalse(self.api.bindings.exists())

    def test_states_the_selector_binds_are_accepted(self):
        resource = self.vm("ns-erred", state=ResourceStates.ERRED)
        response = self.bind(resource)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class ResourceDeleteTest(BindingTestBase):
    def test_a_deleted_resource_is_not_bound_and_reevaluation_ends_its_binding(
        self,
    ):
        vm = self.vm("kp-web-1")
        uuid = vm.uuid.hex
        with self.captureOnCommitCallbacks(execute=True):
            vm.delete()

        # Nothing ends the binding at once, and nothing counts it meanwhile.
        binding = self.web.bindings.get()
        self.assertIsNone(binding.unbound_at)
        self.assertFalse(binding.is_live)
        self.assertFalse(self.web.bindings.filter(models.live_bindings()).exists())
        (row,) = analysis.analyse(self.environment)["components"]
        self.assertEqual(row["count"], 0)
        self.assertEqual(bindings.effective_live_bindings(self.web), [])

        tasks.reevaluate_bindings()

        binding.refresh_from_db()
        self.assertIsNotNone(binding.unbound_at)
        self.assertEqual(binding.unbind_reason, bindings.TERMINATED)
        self.assertEqual(binding.resource_uuid, uuid)
        self.assertEqual(binding.resource_name, "kp-web-1")

    def test_the_component_list_does_not_count_a_deleted_resource(self):
        self.client.force_authenticate(self.fixture.owner)
        self.vm("kp-web-1").delete()

        response = self.client.get(factories.ComponentFactory.get_url(self.web))
        self.assertEqual(response.data["live_bindings_count"], 0)
        response = self.client.get(
            factories.ComponentFactory.get_url(),
            {"environment_uuid": self.environment.uuid.hex},
        )
        self.assertEqual(response.data[0]["live_bindings_count"], 0)
        response = self.client.get(
            factories.BindingFactory.get_url(), {"is_live": True}
        )
        self.assertEqual(response.data, [])


class DiscoveryEdgeTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        # The base component would take every kp-web-* resource.
        self.web.delete()
        self.client.force_authenticate(self.fixture.owner)

    def suggestions(self, project=None, environment=None):
        if environment is None:
            result = discovery.discover(self.customer, project)
        else:
            response = self.client.post(
                factories.InfosystemEnvironmentFactory.get_url(environment)
                + "discover_components/"
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            result = response.data
        return {s["name"]: s for s in result["suggestions"]}

    def accept(self, environment, suggestion):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.ComponentFactory.get_url(),
                {
                    "environment": environment.uuid.hex,
                    "name": suggestion["name"],
                    "role": suggestion["role"],
                    "selector": suggestion["selector"],
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return models.Component.objects.get(uuid=response.data["uuid"])

    def test_suggestion_from_a_project_stays_in_that_project(self):
        other = structure_factories.ProjectFactory(customer=self.customer)
        mine = [self.vm("api-1"), self.vm("api-2")]
        self.vm("api-3", project=other)
        suggestion = self.suggestions(self.project)["api"]
        component = self.accept(self.environment, suggestion)
        self.assertCountEqual([b.resource for b in self.live(component)], mine)

    def test_suggested_names_avoid_existing_components(self):
        self.vm("api-1")
        self.vm("api-2")
        factories.ComponentFactory(
            environment=self.environment, name="api", selector={"type": "manual"}
        )
        found = self.suggestions(environment=self.environment)
        self.assertNotIn("api", found)
        (suggestion,) = found.values()
        component = self.accept(self.environment, suggestion)
        self.assertEqual(self.live(component).count(), 2)

    def test_duplicate_component_name_is_refused(self):
        factories.ComponentFactory(environment=self.environment, name="db")
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {"environment": self.environment.uuid.hex, "name": "db"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_special_characters_are_matched_literally(self):
        for name in ("web[1]", "db*"):
            resource = self.vm(name)
            suggestion = self.suggestions()[name]
            glob = suggestion["selector"].get("name_glob")
            self.assertIsNotNone(glob, suggestion)
            self.assertTrue(fnmatchcase(name, glob))
            component = self.accept(self.environment, suggestion)
            self.assertEqual([b.resource for b in self.live(component)], [resource])
        # A later resource that the unescaped pattern would have taken.
        self.vm("db-other")
        self.vm("web1")
        self.assertEqual(
            models.Binding.objects.filter(
                resource__name__in=("db-other", "web1"), unbound_at__isnull=True
            ).count(),
            0,
        )

    def test_unicode_digits_are_a_number_suffix(self):
        self.vm("api-1")
        self.vm("api-٣")
        suggestion = self.suggestions()["api"]
        self.assertEqual(suggestion["selector"]["name_glob"], "api*")
        component = self.accept(self.environment, suggestion)
        self.assertEqual(self.live(component).count(), 2)


class AnalysisQueryCountTest(BindingTestBase):
    def test_analysis_queries_do_not_grow_with_components(self):
        def add(count, start):
            for index in range(start, start + count):
                factories.ComponentFactory(
                    environment=self.environment,
                    name=f"c-{index}",
                    selector={"type": "resource", "name_glob": f"c{index}-*"},
                )
                self.vm(f"c{index}-1")

        add(2, 0)
        analysis.analyse(self.environment, self.fixture.owner)
        with CaptureQueriesContext(connection) as small:
            analysis.analyse(self.environment, self.fixture.owner)
        add(6, 10)
        with CaptureQueriesContext(connection) as large:
            analysis.analyse(self.environment, self.fixture.owner)
        self.assertEqual(len(small), len(large))
