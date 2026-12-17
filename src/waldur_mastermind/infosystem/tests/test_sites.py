"""A component's site: the explicit mapping, else the parent OpenStack
offering, else the offering itself."""

from decimal import Decimal

from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import analysis, bindings, enums, models, suggestions
from waldur_mastermind.infosystem.sites import site_of
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class SitesTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        self.fixture = structure_fixtures.ProjectFixture()
        self.provider = structure_factories.CustomerFactory()
        self.category = marketplace_factories.CategoryFactory()
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer, project=self.fixture.project
        )
        self.tallinn = self.offering("Tallinn cloud", type="OpenStack.Admin")
        self.tartu = self.offering("Tartu cloud", type="OpenStack.Admin")

    def offering(self, name, parent=None, **kwargs):
        return marketplace_factories.OfferingFactory(
            name=name,
            customer=self.provider,
            category=self.category,
            parent=parent,
            billable=True,
            **kwargs,
        )

    def child(self, parent, name):
        return self.offering(name, parent=parent, type="OpenStack.Instance")

    def bound(self, component_name, offering):
        plan = marketplace_factories.PlanFactory(offering=offering, name="Small")
        resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=offering,
            plan=plan,
            state=ResourceStates.OK,
            name=f"{component_name}-1",
        )
        component = factories.ComponentFactory(
            environment=self.environment,
            name=component_name,
            selector={"type": "manual"},
        )
        bindings.bind(component, resource, enums.BindingOrigins.MANUAL)
        return resource

    def test_child_offerings_of_one_parent_are_one_site(self):
        first = self.child(self.tallinn, "Tenant A instances")
        second = self.child(self.tallinn, "Tenant B instances")
        self.assertEqual(site_of(first), site_of(second))
        self.assertEqual(site_of(first).name, "Tallinn cloud")
        self.bound("web", first)
        self.bound("db", second)
        result = analysis.analyse(self.environment)
        self.assertEqual(result["sites"], ["Tallinn cloud"])
        self.assertEqual(result["components_without_site"], [])

    def test_children_of_two_parents_are_two_sites(self):
        self.bound("web", self.child(self.tallinn, "Tenant A instances"))
        self.bound("db", self.child(self.tartu, "Tenant B instances"))
        result = analysis.analyse(self.environment)
        self.assertEqual(result["sites"], ["Tallinn cloud", "Tartu cloud"])

    def test_only_openstack_offerings_span_sites(self):
        self.bound("web", self.child(self.tallinn, "Tallinn VM"))
        self.bound(
            "backup", self.offering("Cloud backup", type="Support.OfferingTemplate")
        )
        self.bound("k8s", self.offering("Kubernetes", type="Marketplace.Basic"))
        result = analysis.analyse(self.environment)
        self.assertEqual(result["sites"], ["Tallinn cloud"])
        # Not a site, and not a component missing one either.
        self.assertEqual(result["components_without_site"], [])
        # Their promises are still missing from the availability.
        self.assertIn(
            "Kubernetes",
            [item["offering"] for item in result["availability"]["missing_promises"]],
        )

    def test_a_tenant_spans_its_parent_site(self):
        tenant = self.offering(
            "Tallinn tenant", parent=self.tallinn, type="OpenStack.Tenant"
        )
        self.bound("db", tenant)
        self.assertEqual(analysis.analyse(self.environment)["sites"], ["Tallinn cloud"])

    def test_an_offering_without_a_parent_is_its_own_site(self):
        self.assertEqual(site_of(self.tallinn).name, "Tallinn cloud")
        self.assertNotEqual(site_of(self.tallinn), site_of(self.tartu))

    def test_an_explicit_mapping_wins(self):
        first = self.child(self.tallinn, "Tenant A instances")
        second = self.child(self.tartu, "Tenant B instances")
        models.OfferingSite.objects.create(offering=first, site="EE02")
        # The parent's mapping reaches its children.
        models.OfferingSite.objects.create(offering=self.tartu, site="EE02")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(site_of(first).name, "EE02")
        self.assertEqual(site_of(first), site_of(second))
        self.bound("web", first)
        self.bound("db", second)
        self.assertEqual(analysis.analyse(self.environment)["sites"], ["EE02"])

    def test_jurisdiction_falls_back_to_the_country(self):
        child = self.child(self.tallinn, "Tenant A instances")
        self.assertEqual(site_of(child).jurisdiction, "")
        child.country = "LV"
        child.save()
        self.assertEqual(site_of(child).jurisdiction, "LV")
        self.tallinn.country = "EE"
        self.tallinn.save()
        child.refresh_from_db()
        self.assertEqual(site_of(child).jurisdiction, "EE")
        models.OfferingSite.objects.create(
            offering=self.tallinn, site="EE02", jurisdiction="EU"
        )
        child.refresh_from_db()
        self.assertEqual(site_of(child).jurisdiction, "EU")

    def test_copies_go_to_another_parent_not_another_child_of_the_same(self):
        own = self.child(self.tallinn, "Tenant A instances")
        same_site = self.child(self.tallinn, "Tenant B instances")
        elsewhere = self.child(self.tartu, "Tenant C instances")
        for offering in (same_site, elsewhere):
            plan = marketplace_factories.PlanFactory(
                offering=offering, name="Small", unit="month"
            )
            component = marketplace_factories.OfferingComponentFactory(
                offering=offering, type="vm", billing_type=BillingTypes.FIXED
            )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=component, price=Decimal("1")
            )
        resource = self.bound("db", own)
        targets = suggestions.copy_targets(self.environment, resource)
        self.assertEqual(
            [(t["offering"].name, t["site"], t["same_site"]) for t in targets],
            [
                ("Tenant C instances", "Tartu cloud", False),
                ("Tenant A instances", "Tallinn cloud", True),
            ],
        )
