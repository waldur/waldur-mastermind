from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import enums, models, suggestions
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


@freeze_time("2026-12-10")
class SuggestionsTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.provider = structure_factories.CustomerFactory()
        self.category = marketplace_factories.CategoryFactory()
        self.tallinn = self._offering("Tallinn", site="EE02")
        self.small = self._plan(
            self.tallinn, "Small", [("vm", BillingTypes.FIXED, "10")]
        )
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, project=self.project
        )
        self.client.force_authenticate(self.fixture.owner)

    def _offering(self, name, site=None, jurisdiction="EE", **kwargs):
        offering = marketplace_factories.OfferingFactory(
            name=name,
            customer=self.provider,
            category=self.category,
            billable=True,
            **kwargs,
        )
        if site:
            models.OfferingSite.objects.create(
                offering=offering, site=site, jurisdiction=jurisdiction
            )
        return offering

    def _plan(self, offering, name, components, description=""):
        plan = marketplace_factories.PlanFactory(
            offering=offering, name=name, unit="month", description=description
        )
        for type_, billing_type, price in components:
            offering_component = offering.components.filter(type=type_).first()
            if not offering_component:
                offering_component = marketplace_factories.OfferingComponentFactory(
                    offering=offering, type=type_, billing_type=billing_type
                )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=offering_component, price=Decimal(price)
            )
        return plan

    def _component(self, name, **kwargs):
        return factories.ComponentFactory(
            environment=self.environment,
            name=name,
            selector={"type": "resource", "name_glob": f"{name}-*"},
            **kwargs,
        )

    def _resource(self, name, plan, project=None, limits=None):
        with self.captureOnCommitCallbacks(execute=True):
            resource = marketplace_factories.ResourceFactory(
                name=name,
                project=project or self.project,
                offering=plan.offering,
                plan=plan,
                limits=limits or {},
                state=ResourceStates.CREATING,
            )
            resource.state = ResourceStates.OK
            resource.save()
        return resource

    def get(self, environment=None, **params):
        return self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(
                environment or self.environment
            )
            + "suggestions/",
            params,
        )

    def of_kind(self, response, kind):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [item for item in response.data if item["kind"] == kind]

    # Redundancy.

    def test_single_resource_is_copied_to_another_site(self):
        harku = self._offering("Harku", site="EE03")
        harku_small = self._plan(harku, "Small", [("vm", BillingTypes.FIXED, "12")])
        self._plan(harku, "Cheap", [("vm", BillingTypes.FIXED, "1")])
        # Another jurisdiction comes after the resource's own.
        self._offering("Frankfurt", site="DE01", jurisdiction="DE")
        component = self._component("db")
        vm = self._resource("db-1", self.small)
        [suggestion] = self.of_kind(self.get(), suggestions.REDUNDANCY)
        self.assertEqual(suggestion["component_uuid"], component.uuid.hex)
        self.assertEqual(suggestion["resource_uuid"], vm.uuid.hex)
        self.assertEqual(suggestion["title"], "db has no copy on another site")
        self.assertEqual(suggestion["detail"], "Add a copy of db-1 on Harku")
        # The plan of the same name, not the cheapest one.
        self.assertEqual(
            suggestion["changes"],
            [
                {
                    "action": "add",
                    "plan": harku_small.uuid.hex,
                    "name": "db-1 (copy)",
                }
            ],
        )
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("12.00"))
        self.assertEqual(Decimal(suggestion["yearly_difference"]), Decimal("144.00"))

    def test_cheapest_plan_without_one_of_the_same_name(self):
        harku = self._offering("Harku", site="EE03")
        cheap = self._plan(harku, "Cheap", [("vm", BillingTypes.FIXED, "1")])
        self._plan(harku, "Dear", [("vm", BillingTypes.FIXED, "50")])
        self._component("db")
        self._resource("db-1", self.small)
        [suggestion] = self.of_kind(self.get(), suggestions.REDUNDANCY)
        self.assertEqual(suggestion["changes"][0]["plan"], cheap.uuid.hex)

    def test_without_another_site_the_copy_stays_in_the_offering(self):
        self._component("db")
        self._resource("db-1", self.small)
        [suggestion] = self.of_kind(self.get(), suggestions.REDUNDANCY)
        self.assertEqual(suggestion["title"], "db rests on a single resource")
        self.assertEqual(suggestion["changes"][0]["plan"], self.small.uuid.hex)
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("10.00"))

    def test_below_the_minimum_gets_the_missing_copies(self):
        self._component("db", expected_min=3)
        self._resource("db-1", self.small)
        [suggestion] = self.of_kind(self.get(), suggestions.REDUNDANCY)
        self.assertEqual(suggestion["title"], "db has 1 of the 3 resources expected")
        self.assertEqual(len(suggestion["changes"]), 2)
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("20.00"))

    def test_component_at_its_maximum_is_not_copied(self):
        self._component("db", expected_max=1)
        self._resource("db-1", self.small)
        self.assertEqual(self.of_kind(self.get(), suggestions.REDUNDANCY), [])

    def test_component_with_two_resources_is_not_copied(self):
        self._component("db")
        self._resource("db-1", self.small)
        self._resource("db-2", self.small)
        self.assertEqual(self.of_kind(self.get(), suggestions.REDUNDANCY), [])

    # Planned components.

    def test_planned_component_is_ordered_on_its_plan(self):
        lb = self._component(
            "lb", kind=enums.ComponentKinds.PLANNED, intended_plan=self.small
        )
        [suggestion] = self.of_kind(self.get(), suggestions.PLANNED)
        self.assertEqual(
            suggestion["changes"],
            [{"action": "add", "component": lb.uuid.hex, "name": "lb"}],
        )
        self.assertEqual(suggestion["detail"], "Order Small on Tallinn")
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("10.00"))

    # Cheaper plans.

    def test_cheaper_plan_with_the_same_components(self):
        self._component("db", expected_max=1)
        vm = self._resource("db-1", self.small)
        cheaper = self._plan(
            self.tallinn,
            "Shared",
            [("vm", BillingTypes.FIXED, "4")],
            description="<p>No  <b>dedicated</b> host.</p>",
        )
        # Cheaper still, but it prices another component.
        self._plan(self.tallinn, "Dev", [("dev", BillingTypes.FIXED, "1")])
        [suggestion] = self.of_kind(self.get(), suggestions.CHEAPER_PLAN)
        self.assertEqual(
            suggestion["changes"],
            [{"action": "switch", "resource": vm.uuid.hex, "plan": cheaper.uuid.hex}],
        )
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("-6.00"))
        self.assertEqual(suggestion["plan_description"], "No dedicated host.")
        self.assertEqual(
            suggestion["title"], "db-1 costs less on another plan of Tallinn"
        )

    def test_no_cheaper_plan_no_suggestion(self):
        self._component("db", expected_max=1)
        self._resource("db-1", self.small)
        self._plan(self.tallinn, "Large", [("vm", BillingTypes.FIXED, "40")])
        self.assertEqual(self.of_kind(self.get(), suggestions.CHEAPER_PLAN), [])

    # Informational kinds.

    def test_scheduled_price_is_reported_with_its_effect(self):
        self._component("db", expected_max=1)
        self._resource("db-1", self.small)
        catalog_models.PlanComponent.objects.filter(plan=self.small).update(
            future_price=Decimal("15")
        )
        [suggestion] = self.of_kind(self.get(), suggestions.PRICE_CHANGE)
        self.assertEqual(suggestion["changes"], [])
        self.assertEqual(str(suggestion["effective_month"]), "2027-01-01")
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("5.00"))
        self.assertEqual(Decimal(suggestion["yearly_difference"]), Decimal("60.00"))

    def test_resources_on_plans_with_no_price(self):
        free = self._plan(self.tallinn, "Free", [("vm", BillingTypes.FIXED, "0")])
        self._component("db", expected_max=1)
        vm = self._resource("db-1", free)
        [suggestion] = self.of_kind(self.get(), suggestions.UNPRICED)
        self.assertEqual(suggestion["resource_uuid"], vm.uuid.hex)
        self.assertEqual(suggestion["changes"], [])
        self.assertIsNone(suggestion["monthly_difference"])

    # Bounds and order.

    def test_at_most_ten_suggestions_savings_first(self):
        for number in range(12):
            self._component(f"c{number}")
            self._resource(f"c{number}-1", self.small)
        self._component("db", expected_max=1)
        self._resource("db-1", self.small)
        self._plan(self.tallinn, "Shared", [("vm", BillingTypes.FIXED, "4")])
        response = self.get()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data), suggestions.MAX_SUGGESTIONS)
        self.assertEqual(response.data[0]["kind"], suggestions.CHEAPER_PLAN)

    def test_month_must_be_the_first_of_a_month(self):
        response = self.get(month="2027-01-15")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_priced_for_the_given_month(self):
        self._component("db")
        self._resource("db-1", self.small)
        catalog_models.Plan.objects.filter(pk=self.small.pk).update(unit="day")
        [suggestion] = self.of_kind(
            self.get(month="2027-02-01"), suggestions.REDUNDANCY
        )
        # 28 days of February.
        self.assertEqual(Decimal(suggestion["monthly_difference"]), Decimal("280.00"))

    # Access.

    def test_feature_disabled_is_not_found(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": False}
        )
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)

    def test_concealed_prices_switch_suggestions_off(self):
        Feature.objects.update_or_create(
            key="marketplace.conceal_prices", defaults={"value": True}
        )
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)

    def test_hidden_while_cost_estimation_is_disabled(self):
        Feature.objects.filter(key=enums.COST_ESTIMATION).update(value=False)
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)

    def test_user_without_a_role_is_not_found(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        self.assertEqual(self.get().status_code, status.HTTP_404_NOT_FOUND)

    def test_project_member_gets_suggestions_for_their_projects_only(self):
        self.environment.project = None
        self.environment.save()
        elsewhere = structure_factories.ProjectFactory(customer=self.customer)
        mine = factories.ComponentFactory(
            environment=self.environment,
            name="db",
            selector={
                "type": "resource",
                "name_glob": "db-*",
                "project_uuid": self.project.uuid.hex,
            },
        )
        self._resource("db-1", self.small)
        # Bound to a project the member has no role in: its details are
        # hidden from them.
        far = self._component("far", kind=enums.ComponentKinds.BOUND, expected_max=1)
        self._resource("far-1", self.small, project=elsewhere)
        self._plan(self.tallinn, "Shared", [("vm", BillingTypes.FIXED, "4")])
        self.client.force_authenticate(self.fixture.member)
        response = self.get()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn("far", str(response.data))
        self.assertNotIn(far.uuid.hex, str(response.data))
        self.assertEqual(
            {item["component_uuid"] for item in response.data}, {mine.uuid.hex}
        )
        # The copy goes to the member's project.
        [redundancy] = [
            item for item in response.data if item["kind"] == suggestions.REDUNDANCY
        ]
        self.assertEqual(redundancy["changes"][0]["project"], self.project.uuid.hex)
        self.client.force_authenticate(self.fixture.owner)
        self.assertIn("far-1", str(self.get().data))

    # Where a copy could go.

    def test_copy_targets_put_other_sites_first(self):
        harku = self._offering("Harku", site="EE03")
        self._plan(harku, "Small", [("vm", BillingTypes.FIXED, "12")])
        self._component("db")
        vm = self._resource("db-1", self.small)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "copy_targets/",
            {"resource": vm.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [(item["offering_name"], item["same_site"]) for item in response.data],
            [("Harku", False), ("Tallinn", True)],
        )

    def test_copy_targets_hidden_while_disaster_recovery_is_disabled(self):
        self._component("db")
        vm = self._resource("db-1", self.small)
        Feature.objects.filter(key=enums.DISASTER_RECOVERY).update(value=False)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "copy_targets/",
            {"resource": vm.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_copy_targets_shown_while_prices_are_concealed(self):
        # They name offerings and plans, no prices.
        self._component("db")
        vm = self._resource("db-1", self.small)
        Feature.objects.update_or_create(
            key="marketplace.conceal_prices", defaults={"value": True}
        )
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "copy_targets/",
            {"resource": vm.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_copy_targets_refuse_a_resource_outside_the_environment(self):
        other = self._resource("mail-1", self.small)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "copy_targets/",
            {"resource": other.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
