"""A site-agent offering may publish releases and take orders for them whatever
its agents report, with an advisory for the provider. Moving a resource to
another release needs agents that report they carry it out; others would
complete the change without making it."""

from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.releases import with_edited_order_release
from waldur_mastermind.marketplace.enums import OfferingStates, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_site_agent import enums
from waldur_mastermind.marketplace_site_agent.tests import factories

RELEASE_OPTIONS = {
    "releases_enabled": True,
    "release_upgrade_policy": "any",
    "release_minimum_stability": "stable",
}
CAPABLE = [enums.ProcessorCapabilities.RELEASE_CHANGES]


def add_processor(offering, mode=enums.ORDER_PROCESS_SERVICE_MODE, capabilities=()):
    identity = factories.AgentIdentityFactory(offering=offering)
    service = factories.AgentServiceFactory(identity=identity, mode=mode)
    return factories.AgentProcessorFactory(
        service=service, capabilities=list(capabilities)
    )


class EnableReleasesTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.offering.type = marketplace_enums.SITE_AGENT_OFFERING
        self.offering.save()

    def enable(self, options=None):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.post(
            marketplace_factories.OfferingFactory.get_url(
                self.offering, "update_integration"
            ),
            {"plugin_options": options or {"releases_enabled": True}},
            format="json",
        )

    def advisory(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            marketplace_factories.OfferingFactory.get_url(self.offering)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["release_advisory"]

    def assert_allowed_with_advisory(self):
        response = self.enable()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertTrue(self.offering.plugin_options["releases_enabled"])
        self.assertIn(enums.ProcessorCapabilities.RELEASE_CHANGES, self.advisory())

    def test_allowed_with_an_advisory_without_an_agent(self):
        self.assert_allowed_with_advisory()

    def test_allowed_with_an_advisory_while_an_order_processor_lacks_it(self):
        add_processor(self.offering, capabilities=CAPABLE)
        add_processor(self.offering, mode=enums.EVENT_PROCESS_SERVICE_MODE)
        self.assert_allowed_with_advisory()

    def test_a_reporting_processor_does_not_count(self):
        add_processor(self.offering, mode="report", capabilities=CAPABLE)
        self.assert_allowed_with_advisory()

    def test_no_advisory_when_every_order_processor_reports_it(self):
        add_processor(self.offering, capabilities=CAPABLE)
        add_processor(
            self.offering, mode=enums.EVENT_PROCESS_SERVICE_MODE, capabilities=CAPABLE
        )
        add_processor(self.offering, mode="report")
        response = self.enable()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self.advisory())

    def test_the_advisory_is_given_before_releases_are_turned_on(self):
        self.assertIsNotNone(self.advisory())

    def test_the_public_offering_does_not_carry_the_advisory(self):
        self.offering.state = OfferingStates.ACTIVE
        self.offering.shared = True
        self.offering.save()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            marketplace_factories.OfferingFactory.get_public_url(self.offering)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn("release_advisory", response.data)

    def test_the_list_answers_only_when_the_field_is_named(self):
        self.client.force_authenticate(self.fixture.staff)
        url = marketplace_factories.OfferingFactory.get_list_url()
        query = {"uuid": self.offering.uuid.hex}
        self.assertIsNone(self.client.get(url, query).data[0]["release_advisory"])
        named = self.client.get(url, {**query, "field": "release_advisory"})
        self.assertIsNotNone(named.data[0]["release_advisory"])

    def test_an_integration_without_releases_is_refused(self):
        self.offering.type = marketplace_enums.REMOTE_OFFERING
        self.offering.save()
        response = self.enable()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("releases_enabled", response.data["plugin_options"])
        self.offering.refresh_from_db()
        self.assertFalse((self.offering.plugin_options or {}).get("releases_enabled"))

    def test_enabled_offering_keeps_its_other_options_editable(self):
        self.offering.plugin_options = dict(RELEASE_OPTIONS)
        self.offering.save()
        response = self.enable({**RELEASE_OPTIONS, "release_upgrade_policy": "patch"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["release_upgrade_policy"], "patch"
        )

    def test_basic_offering_has_no_advisory(self):
        self.offering.type = marketplace_enums.BASIC_OFFERING
        self.offering.save()
        self.assertEqual(self.enable().status_code, status.HTTP_200_OK)
        self.assertIsNone(self.advisory())


class RegisterCapabilitiesTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.service = factories.AgentServiceFactory(
            identity=factories.AgentIdentityFactory(offering=self.fixture.offering),
            mode=enums.ORDER_PROCESS_SERVICE_MODE,
        )

    def register(self, **extra):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.post(
            factories.AgentServiceFactory.get_url(
                self.service, action="register_processor"
            ),
            {"name": "order_processor", "backend_type": "SLURM", **extra},
            format="json",
        )

    def test_capabilities_are_stored_and_reset_on_each_registration(self):
        response = self.register(capabilities=CAPABLE)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["capabilities"], CAPABLE)
        processor = self.service.agentprocessor_set.get()
        self.assertEqual(processor.capabilities, CAPABLE)

        # An agent downgraded to a version that reports nothing loses them.
        response = self.register()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        processor.refresh_from_db()
        self.assertEqual(processor.capabilities, [])


class EnabledWithoutCapabilityTest(test.APITestCase):
    """An offering with releases whose agent does not report the capability
    takes orders that name a release, but no release changes until the agent
    reports it."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        for role in (CustomerRole.OWNER, ProjectRole.ADMIN):
            role.add_permission(PermissionEnum.CREATE_ORDER)
            role.add_permission(PermissionEnum.UPDATE_RESOURCE_OPTIONS)
        self.offering = self.fixture.offering
        self.offering.type = marketplace_enums.SITE_AGENT_OFFERING
        self.offering.state = OfferingStates.ACTIVE
        self.offering.shared = True
        self.offering.plugin_options = dict(RELEASE_OPTIONS)
        self.offering.save()
        for version in ("v1.0.0", "v1.1.0"):
            catalog_models.OfferingRelease.objects.create(
                offering=self.offering, version=version
            )
        self.processor = add_processor(self.offering)
        self.resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            project=self.fixture.project,
            plan=self.fixture.plan,
            state=ResourceStates.OK,
            options={"release_version": "v1.0.0"},
        )

    def report_capability(self):
        self.processor.capabilities = CAPABLE
        self.processor.save()

    def switch(self):
        self.client.force_authenticate(self.fixture.admin)
        return self.client.post(
            marketplace_factories.ResourceFactory.get_url(
                self.resource, "switch_release"
            ),
            {"release_version": "v1.1.0"},
        )

    def targets(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_url(
                self.resource, "release_targets"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [target["version"] for target in response.data["targets"]]

    def order(self):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            marketplace_factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
                "offering": marketplace_factories.OfferingFactory.get_public_url(
                    self.offering
                ),
                "plan": marketplace_factories.PlanFactory.get_public_url(
                    self.fixture.plan
                ),
                "attributes": {"release_version": "v1.1.0"},
            },
            format="json",
        )

    def test_switch_release_is_refused(self):
        response = self.switch()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("release_version", response.data)
        self.assertFalse(
            marketplace_models.Order.objects.filter(resource=self.resource).exists()
        )
        self.report_capability()
        self.assertEqual(self.switch().status_code, status.HTTP_200_OK)

    def test_no_targets_are_offered(self):
        self.assertEqual(self.targets(), [])
        self.report_capability()
        self.assertEqual(self.targets(), ["v1.1.0"])

    def test_the_refusal_is_given_to_the_customer(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_url(
                self.resource, "release_targets"
            )
        )
        self.assertIn("site agent", response.data["change_refusal"])

    def test_the_release_of_a_pending_order_can_be_edited(self):
        attributes = with_edited_order_release(
            self.offering,
            {"release_version": "v1.0.0"},
            {"release_version": "v1.1.0"},
        )
        self.assertEqual(attributes["release_version"], "v1.1.0")

    def test_ordering_with_a_release_is_allowed(self):
        response = self.order()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = marketplace_models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(order.attributes["release_version"], "v1.1.0")
        self.assertEqual(present(order.resource.options)["release_version"], "v1.1.0")
