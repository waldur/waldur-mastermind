from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from waldur_mastermind.infosystem import enums
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_environments import InfosystemEnvironmentTestBase


class ListQueriesTest(InfosystemEnvironmentTestBase):
    """A list costs the same number of queries for 2 rows as for 10."""

    def count_queries(self, url, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return len(context.captured_queries), len(response.data)

    def add_environments(self, count):
        for _ in range(count):
            environment = factories.InfosystemEnvironmentFactory(
                customer=self.customer, project=self.project
            )
            factories.ComponentFactory(environment=environment)
            factories.ComponentFactory(environment=environment)

    def add_components(self, count):
        environment = factories.InfosystemEnvironmentFactory(customer=self.customer)
        for _ in range(count):
            component = factories.ComponentFactory(
                environment=environment,
                kind=enums.ComponentKinds.PLANNED,
                intended_plan=marketplace_factories.PlanFactory(),
            )
            factories.BindingFactory(
                component=component, resource=marketplace_factories.ResourceFactory()
            )

    def test_environment_list(self):
        url = factories.InfosystemEnvironmentFactory.get_url()
        self.add_environments(2)
        few, rows = self.count_queries(url)
        self.assertEqual(rows, 2)
        self.add_environments(8)
        many, rows = self.count_queries(url)
        self.assertEqual(rows, 10)
        self.assertEqual(few, many)

    def test_component_list(self):
        url = factories.ComponentFactory.get_url()
        self.add_components(2)
        few, rows = self.count_queries(url)
        self.assertEqual(rows, 2)
        self.add_components(8)
        many, rows = self.count_queries(url)
        self.assertEqual(rows, 10)
        self.assertEqual(few, many)

    def test_component_list_for_project_member(self):
        # Telling which components to limit costs no query per row either.
        url = factories.ComponentFactory.get_url()
        self.add_components(2)
        few, rows = self.count_queries(url, self.fixture.member)
        self.assertEqual(rows, 2)
        self.add_components(8)
        many, rows = self.count_queries(url, self.fixture.member)
        self.assertEqual(rows, 10)
        self.assertEqual(few, many)

    def test_counts_are_right(self):
        environment = factories.InfosystemEnvironmentFactory(customer=self.customer)
        component = factories.ComponentFactory(environment=environment)
        factories.ComponentFactory(environment=environment)
        factories.BindingFactory(
            component=component, resource=marketplace_factories.ResourceFactory()
        )
        ended = factories.BindingFactory(
            component=component, resource=marketplace_factories.ResourceFactory()
        )
        ended.unbound_at = ended.bound_at
        ended.save()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(environment)
        )
        self.assertEqual(response.data["components_count"], 2)
        response = self.client.get(factories.ComponentFactory.get_url(component))
        self.assertEqual(response.data["live_bindings_count"], 1)

        # Create and update answer with the counts too.
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(),
            {"name": "new", "customer": self.customer.uuid.hex},
        )
        self.assertEqual(response.data["components_count"], 0)
        response = self.client.patch(
            factories.ComponentFactory.get_url(component), {"name": "renamed"}
        )
        self.assertEqual(response.data["live_bindings_count"], 1)
