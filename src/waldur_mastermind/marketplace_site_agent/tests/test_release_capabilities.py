"""Releases on a site-agent offering need an agent that reports it carries
release changes out; otherwise it would complete them without making them."""

from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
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

    def assert_refused(self, response):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            enums.ProcessorCapabilities.RELEASE_CHANGES,
            str(response.data["plugin_options"]["releases_enabled"]),
        )
        self.offering.refresh_from_db()
        self.assertFalse((self.offering.plugin_options or {}).get("releases_enabled"))

    def test_refused_without_an_agent(self):
        self.assert_refused(self.enable())

    def test_refused_while_an_order_processor_lacks_the_capability(self):
        add_processor(self.offering, capabilities=CAPABLE)
        add_processor(self.offering, mode=enums.EVENT_PROCESS_SERVICE_MODE)
        self.assert_refused(self.enable())

    def test_a_reporting_processor_does_not_count(self):
        add_processor(self.offering, mode="report", capabilities=CAPABLE)
        self.assert_refused(self.enable())

    def test_allowed_when_every_order_processor_reports_it(self):
        add_processor(self.offering, capabilities=CAPABLE)
        add_processor(
            self.offering, mode=enums.EVENT_PROCESS_SERVICE_MODE, capabilities=CAPABLE
        )
        add_processor(self.offering, mode="report")
        response = self.enable()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertTrue(self.offering.plugin_options["releases_enabled"])

    def test_enabled_offering_keeps_its_other_options_editable(self):
        self.offering.plugin_options = dict(RELEASE_OPTIONS)
        self.offering.save()
        response = self.enable({**RELEASE_OPTIONS, "release_upgrade_policy": "patch"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["release_upgrade_policy"], "patch"
        )

    def test_basic_offering_is_not_checked(self):
        self.offering.type = marketplace_enums.BASIC_OFFERING
        self.offering.save()
        self.assertEqual(self.enable().status_code, status.HTTP_200_OK)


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
    """An offering whose releases were turned on before its agent stopped
    reporting the capability (or that predates the check) takes no release
    changes until it reports it again."""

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

    def test_ordering_with_a_release_is_refused(self):
        response = self.order()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("release_version", response.data)
        self.report_capability()
        response = self.order()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
