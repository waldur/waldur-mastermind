from decimal import Decimal
from unittest import mock

from freezegun import freeze_time
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.configuration import config
from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import (
    cost_plan_pdf,
    enums,
    models,
    service_pricing,
    template_library,
    template_quotes,
)
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    OfferingStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


def template_url(template=None, action=None):
    if template is None:
        return reverse("infosystem-template-list")
    url = reverse("infosystem-template-detail", kwargs={"uuid": template.uuid.hex})
    return url + f"{action}/" if action else url


@freeze_time("2026-12-10")
class QuoteFixture(test.APITestCase):
    """Two offerings of one category provide the same function: one names its
    vCPU component as the category does, the other calls it ``cpu`` and is
    comparable only once linked to the category component."""

    def setUp(self):
        factories.enable_environments()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_INFOSYSTEM)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.category = marketplace_factories.CategoryFactory(title="Compute")
        self.vcpu = marketplace_factories.CategoryComponentFactory(
            category=self.category, type="vcpu", name="vCPU", measured_unit="cores"
        )
        self.ram = marketplace_factories.CategoryComponentFactory(
            category=self.category, type="ram", name="RAM", measured_unit="GB"
        )
        self.cheap, self.cheap_plan, _ = self._offering(
            "Cheap VMs", {"vcpu": "2", "ram": "1"}, linked=True
        )
        self.dear, self.dear_plan, self.dear_cpu = self._offering(
            "Dear VMs", {"cpu": "3", "ram": "1"}, linked=False
        )
        self.template = models.InfosystemTemplate.objects.create(
            name="Web app", state=enums.TemplateStates.PUBLISHED
        )
        self.app = models.TemplateComponent.objects.create(
            template=self.template,
            name="app",
            role=enums.ComponentRoles.APPLICATION,
            category=self.category,
            sizing={"vcpu": 4, "ram": 8},
            count=2,
            required_count=1,
        )
        self.db = models.TemplateComponent.objects.create(
            template=self.template,
            name="db",
            role=enums.ComponentRoles.DATABASE,
            category=self.category,
            sizing={"vcpu": 2, "ram": 4},
        )
        models.TemplateDependency.objects.create(
            template=self.template,
            from_component=self.app,
            to_component=self.db,
            port=5432,
            protocol="tcp",
        )
        self.client.force_authenticate(self.fixture.owner)

    def _offering(self, name, prices, linked):
        offering = marketplace_factories.OfferingFactory(
            name=name,
            category=self.category,
            billable=True,
            shared=True,
            state=OfferingStates.ACTIVE,
        )
        plan = marketplace_factories.PlanFactory(offering=offering, unit="month")
        parents = {"vcpu": self.vcpu, "ram": self.ram}
        first = None
        for type_, price in prices.items():
            component = marketplace_factories.OfferingComponentFactory(
                offering=offering,
                type=type_,
                billing_type=BillingTypes.LIMIT,
                parent=parents.get(type_) if linked or type_ in parents else None,
            )
            first = first or component
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=component, price=Decimal(price)
            )
        return offering, plan, first


class TemplateQuoteTest(QuoteFixture):
    def quote(self, **data):
        payload = {"customer": self.customer.uuid.hex, "project": self.project.uuid.hex}
        payload.update(data)
        return self.client.post(
            template_url(self.template, "quote"), payload, format="json"
        )

    def candidates(self, response, name):
        row = next(c for c in response.data["components"] if c["name"] == name)
        return row, {c["offering_name"]: c for c in row["candidates"]}

    def test_an_offering_naming_its_component_otherwise_is_not_comparable(self):
        response = self.quote()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row, candidates = self.candidates(response, "app")
        self.assertTrue(candidates["Cheap VMs"]["fits"])
        self.assertFalse(candidates["Dear VMs"]["fits"])
        self.assertIn("vcpu", candidates["Dear VMs"]["problem"])
        self.assertEqual(row["chosen_offering_uuid"], self.cheap.uuid.hex)
        self.assertEqual(candidates["Cheap VMs"]["limits"], {"vcpu": 4, "ram": 8})

    def test_linking_the_component_makes_the_offering_a_choice(self):
        self.dear_cpu.parent = self.vcpu
        self.dear_cpu.save()
        response = self.quote(choices={self.app.uuid.hex: self.dear.uuid.hex})
        row, candidates = self.candidates(response, "app")
        self.assertTrue(candidates["Dear VMs"]["fits"])
        self.assertEqual(candidates["Dear VMs"]["limits"], {"cpu": 4, "ram": 8})
        self.assertEqual(row["chosen_offering_uuid"], self.dear.uuid.hex)
        cheap = candidates["Cheap VMs"]["monthly"]
        dear = candidates["Dear VMs"]["monthly"]
        self.assertLess(cheap, dear)
        self.assertEqual(Decimal(row["monthly"]), Decimal(dear))
        self.assertEqual(Decimal(row["cheapest_monthly"]), Decimal(cheap))

    def private_cloud(self, prices):
        """A private cloud of another category, billed for the capacity it
        reserves: its RAM is stored in MB and priced per GB."""
        offering = marketplace_factories.OfferingFactory(
            name="Private cloud",
            type="OpenStack.Tenant",
            category=marketplace_factories.CategoryFactory(title="Private clouds"),
            billable=True,
            shared=True,
            state=OfferingStates.ACTIVE,
        )
        plan = marketplace_factories.PlanFactory(offering=offering, unit="month")
        for type_, parent in (("cores", self.vcpu), ("ram", self.ram)):
            component = marketplace_factories.OfferingComponentFactory(
                offering=offering,
                type=type_,
                billing_type=BillingTypes.LIMIT,
                parent=parent,
            )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=component, price=Decimal(prices[type_])
            )
        return offering

    def test_a_private_cloud_linked_to_the_category_quotes_its_capacity(self):
        self.private_cloud({"cores": "1", "ram": "1"})

        response = self.quote()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        _, candidates = self.candidates(response, "app")
        cloud = candidates["Private cloud"]
        self.assertTrue(cloud["fits"], cloud["problem"])
        # Ordered in the unit the cloud stores, priced per GB.
        self.assertEqual(cloud["limits"], {"cores": 4, "ram": 8 * 1024})
        self.assertEqual(Decimal(cloud["unit_monthly"]), Decimal(4 + 8))

    def test_a_private_cloud_with_no_linked_component_is_not_a_candidate(self):
        offering = self.private_cloud({"cores": "1", "ram": "1"})
        offering.components.update(parent=None)

        _, candidates = self.candidates(self.quote(), "app")

        self.assertNotIn("Private cloud", candidates)

    def test_a_plan_that_prices_none_of_the_sizing_does_not_fit(self):
        offering = marketplace_factories.OfferingFactory(
            name="Network only",
            category=self.category,
            billable=True,
            shared=True,
            state=OfferingStates.ACTIVE,
        )
        for parent in (self.vcpu, self.ram):
            marketplace_factories.OfferingComponentFactory(
                offering=offering,
                type=parent.type,
                billing_type=BillingTypes.LIMIT,
                parent=parent,
            )
        marketplace_factories.PlanFactory(offering=offering, unit="month")
        _, candidates = self.candidates(self.quote(), "app")
        self.assertFalse(candidates["Network only"]["fits"])
        self.assertIn("no price", candidates["Network only"]["problem"])

    def test_count_multiplies_the_price_and_the_total_sums_the_choices(self):
        response = self.quote()
        app, app_candidates = self.candidates(response, "app")
        db, _ = self.candidates(response, "db")
        unit = Decimal(app_candidates["Cheap VMs"]["unit_monthly"])
        self.assertGreater(unit, 0)
        self.assertEqual(Decimal(app["monthly"]), unit * 2)
        self.assertEqual(
            Decimal(response.data["monthly"]),
            Decimal(app["monthly"]) + Decimal(db["monthly"]),
        )
        self.assertTrue(response.data["complete"])

    def test_tier_and_environment_scale_the_sizing(self):
        response = self.quote(tier="small", kind=enums.EnvironmentKinds.TEST)
        app, _ = self.candidates(response, "app")
        self.assertEqual(app["sizing"], {"vcpu": 1, "ram": 2})
        self.assertEqual(app["count"], 1)

    def test_an_environment_may_run_at_a_size_and_count_of_its_own(self):
        response = self.quote(
            kind=enums.EnvironmentKinds.TEST, scale="1", one_of_each=False
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        app, _ = self.candidates(response, "app")
        self.assertEqual(app["sizing"], {"vcpu": 4, "ram": 8})
        self.assertEqual(app["count"], 2)
        self.assertEqual(Decimal(response.data["scale"]), Decimal(1))
        self.assertFalse(response.data["one_of_each"])
        # Unset, the kind's own: half the size, one of each.
        response = self.quote(kind=enums.EnvironmentKinds.TEST)
        self.assertEqual(Decimal(response.data["scale"]), Decimal("0.5"))
        self.assertTrue(response.data["one_of_each"])

    def test_cost_plan_prices_the_environments_named(self):
        environments = [
            template_quotes.PlanEnvironment(
                key="test-a",
                kind=enums.EnvironmentKinds.TEST,
                name="Load test",
                scale=Decimal(1),
            ),
            template_quotes.PlanEnvironment(
                key="test-b",
                kind=enums.EnvironmentKinds.TEST,
                name="Smoke test",
                scale=Decimal("0.25"),
            ),
            template_quotes.PlanEnvironment(
                key="prod", kind=enums.EnvironmentKinds.PRODUCTION
            ),
        ]
        plan = template_quotes.cost_plan(
            self.template, self.customer, self.project, environments=environments
        )
        totals = plan["totals"]
        self.assertEqual(list(totals), ["test-a", "test-b", "prod"])
        self.assertGreater(totals["test-a"], totals["test-b"])
        self.assertEqual(plan["production_monthly"], totals["prod"])
        app = next(r for r in plan["rows"] if r["row"]["component"] == self.app)
        self.assertEqual(app["phases"]["test-a"]["sizing"], {"vcpu": 4, "ram": 8})
        data = cost_plan_pdf.get_cost_plan_pdf_data(plan, self.customer)
        self.assertEqual(data["phases"][:2], ["Load test", "Smoke test"])

    def test_cost_plan_needs_a_production_environment(self):
        response = self.client.post(
            template_url(self.template, "cost_plan_pdf"),
            {
                "customer": self.customer.uuid.hex,
                "environments": [{"key": "test", "kind": "test"}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("environments", response.data)

    def test_cost_plan_pdf_prices_the_phases_on_the_server(self):
        response = self.client.post(
            template_url(self.template, "cost_plan_pdf"),
            {
                "customer": self.customer.uuid.hex,
                "project": self.project.uuid.hex,
                "excluded": {"test": [self.db.uuid.hex]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_cost_plan_adds_up_the_phases(self):
        plan = template_quotes.cost_plan(
            self.template,
            self.customer,
            self.project,
            excluded={enums.EnvironmentKinds.TEST: [self.db.uuid.hex]},
        )
        totals = plan["totals"]
        db_test = next(r for r in plan["rows"] if r["row"]["component"] == self.db)
        self.assertFalse(db_test["phases"][enums.EnvironmentKinds.TEST]["included"])
        self.assertEqual(
            plan["production_yearly"], totals[enums.EnvironmentKinds.PRODUCTION] * 12
        )
        data = cost_plan_pdf.get_cost_plan_pdf_data(plan, self.customer)
        self.assertNotIn(
            "Total to go-live", [item["label"] for item in data["summary"]]
        )
        self.assertEqual(
            data["totals"],
            [
                cost_plan_pdf._money(totals[phase], config.CURRENCY_NAME)
                for phase in template_quotes.PLAN_PHASES
            ],
        )

    def test_owner_of_another_organization_cannot_get_the_cost_plan(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().owner)
        response = self.client.post(
            template_url(self.template, "cost_plan_pdf"),
            {"customer": self.customer.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_of_another_organization_cannot_quote(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().owner)
        response = self.quote()
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_apply_starts_an_infosystem_of_planned_components(self):
        response = self.client.post(
            template_url(self.template, "apply"),
            {
                "customer": self.customer.uuid.hex,
                "project": self.project.uuid.hex,
                "name": "Shop",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        environment = models.InfosystemEnvironment.objects.get(
            uuid=response.data["uuid"]
        )
        self.assertEqual(environment.infosystem.name, "Shop")
        self.assertEqual(environment.infosystem.template, self.template)
        self.assertEqual(environment.kind, enums.EnvironmentKinds.PRODUCTION)
        app = environment.components.get(name="app")
        self.assertEqual(app.kind, enums.ComponentKinds.PLANNED)
        self.assertEqual(app.intended_plan, self.cheap_plan)
        self.assertEqual(app.planned_limits, {"vcpu": 4, "ram": 8})
        self.assertEqual(app.planned_count, 2)
        dependency = environment.dependencies.get()
        self.assertEqual(
            (
                dependency.from_component.name,
                dependency.to_component.name,
                dependency.port,
            ),
            ("app", "db", 5432),
        )

    def test_apply_adds_an_environment_to_an_infosystem(self):
        environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, name="Production"
        )
        response = self.client.post(
            template_url(self.template, "apply"),
            {
                "infosystem": environment.infosystem.uuid.hex,
                "kind": enums.EnvironmentKinds.STAGING,
                "tier": "small",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(environment.infosystem.environments.count(), 2)
        self.assertEqual(response.data["name"], "Staging")

    def test_extend_adds_the_missing_functions_to_an_environment(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer,
            project=self.project,
            kind=enums.EnvironmentKinds.TEST,
        )
        db = factories.ComponentFactory(environment=environment, name="db")
        response = self.client.post(
            template_url(self.template, "extend"),
            {"environment": environment.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["added"], ["app"])
        self.assertEqual(response.data["kept"], ["db"])
        app = environment.components.get(name="app")
        # Sized for the test environment it joins: one of it, half the size.
        self.assertEqual(app.planned_count, 1)
        dependency = environment.dependencies.get()
        self.assertEqual(
            (dependency.from_component, dependency.to_component), (app, db)
        )
        again = self.client.post(
            template_url(self.template, "extend"),
            {"environment": environment.uuid.hex},
            format="json",
        )
        self.assertEqual(again.data["added"], [])
        self.assertEqual(again.data["dependencies"], 0)

    def test_extend_needs_update_permission_on_the_environment(self):
        environment = factories.InfosystemEnvironmentFactory(customer=self.customer)
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(
            template_url(self.template, "extend"),
            {"environment": environment.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_planned_components_are_estimated_at_their_size_and_count(self):
        response = self.client.post(
            template_url(self.template, "apply"),
            {
                "customer": self.customer.uuid.hex,
                "project": self.project.uuid.hex,
                "name": "Shop",
            },
            format="json",
        )
        environment = models.InfosystemEnvironment.objects.get(
            uuid=response.data["uuid"]
        )
        quoted = self.quote().data["monthly"]
        changes = [
            {"action": "add", "component": c.uuid.hex}
            for c in environment.components.all()
        ]
        url = factories.InfosystemEnvironmentFactory.get_url(environment) + "estimate/"
        estimate = self.client.post(url, {"changes": changes}, format="json")
        self.assertEqual(estimate.status_code, status.HTTP_200_OK, estimate.data)
        self.assertEqual(
            Decimal(estimate.data["monthly"]["difference"]), Decimal(quoted)
        )


class CapacityQuoteTest(QuoteFixture):
    """Raw capacity, an environment in each year of a forecast, priced on
    the offerings of a category without a template."""

    def capacity(self, sizings, **data):
        payload = {
            "customer": self.customer.uuid.hex,
            "project": self.project.uuid.hex,
            "category": self.category.uuid.hex,
            "sizings": sizings,
        }
        payload.update(data)
        return self.client.post(
            reverse("infosystem-template-capacity-quote"), payload, format="json"
        )

    def offerings(self, response):
        return {o["offering_name"]: o for o in response.data["offerings"]}

    def test_hidden_while_cost_estimation_is_disabled(self):
        Feature.objects.filter(key=enums.COST_ESTIMATION).update(value=False)
        response = self.capacity([{"key": "prod:1", "sizing": {"vcpu": 1}}])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_concealed_prices_hide_it(self):
        Feature.objects.update_or_create(
            key="marketplace.conceal_prices", defaults={"value": True}
        )
        response = self.capacity([{"key": "prod:1", "sizing": {"vcpu": 1}}])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_each_sizing_is_priced_on_every_offering(self):
        response = self.capacity(
            [
                {"key": "prod:1", "sizing": {"vcpu": 4, "ram": 8}},
                {"key": "prod:2", "sizing": {"vcpu": 6, "ram": 8}},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [c["type"] for c in response.data["components"]], ["vcpu", "ram"]
        )
        offerings = self.offerings(response)
        cheap = offerings["Cheap VMs"]
        self.assertTrue(cheap["complete"])
        rows = {row["key"]: row for row in cheap["rows"]}
        self.assertEqual(rows["prod:1"]["limits"], {"vcpu": 4, "ram": 8})
        self.assertLess(
            Decimal(rows["prod:1"]["monthly"]), Decimal(rows["prod:2"]["monthly"])
        )
        self.assertFalse(offerings["Dear VMs"]["complete"])
        self.assertEqual(response.data["offerings"][0]["offering_name"], "Cheap VMs")

    def test_a_sizing_asked_for_again_is_priced_once(self):
        sizings = [
            {"key": f"prod:{year}", "sizing": {"vcpu": 4, "ram": 8}}
            for year in range(1, 6)
        ]
        with mock.patch.object(
            template_quotes, "candidate", wraps=template_quotes.candidate
        ) as priced:
            response = self.capacity(sizings, offering=self.cheap.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(priced.call_count, 1)
        monthly = {row["monthly"] for row in response.data["offerings"][0]["rows"]}
        self.assertEqual(len(monthly), 1)

    def test_an_empty_sizing_costs_nothing(self):
        response = self.capacity([{"key": "dev:1", "sizing": {"vcpu": 0}}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.offerings(response)["Cheap VMs"]["rows"][0]
        self.assertEqual(Decimal(row["monthly"]), 0)
        self.assertIsNone(row["plan_uuid"])

    def test_an_offering_can_be_named(self):
        response = self.capacity(
            [{"key": "prod:1", "sizing": {"vcpu": 1}}],
            offering=self.cheap.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [o["offering_name"] for o in response.data["offerings"]], ["Cheap VMs"]
        )

    def test_keys_must_differ(self):
        response = self.capacity(
            [
                {"key": "prod:1", "sizing": {"vcpu": 1}},
                {"key": "prod:1", "sizing": {"vcpu": 2}},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("sizings", response.data)

    def test_too_many_sizings_are_refused(self):
        sizings = [
            {"key": f"env:{n}", "sizing": {"vcpu": 1}}
            for n in range(template_quotes.MAX_CAPACITY_SIZINGS + 1)
        ]
        response = self.capacity(sizings)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_user_who_may_not_create_infosystems_is_refused(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.capacity([{"key": "prod:1", "sizing": {"vcpu": 1}}])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_forecast_is_priced_by_the_plans_own_estimates(self):
        with mock.patch.object(
            template_quotes.billing_simulation, "simulate"
        ) as simulate:
            response = self.capacity(
                [{"key": "prod:1", "sizing": {"vcpu": 4, "ram": 8}}]
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        simulate.assert_not_called()
        self.assertFalse(response.data["exact"])
        row = self.offerings(response)["Cheap VMs"]["rows"][0]
        # 4 vCPU at 2 and 8 GB RAM at 1, a month.
        self.assertEqual(Decimal(row["monthly"]), Decimal(16))

    def test_estimates_bill_fixed_components_as_the_invoice_does(self):
        # A monthly fee the plan's own unit price does not include.
        backup = marketplace_factories.OfferingComponentFactory(
            offering=self.cheap, type="backup", billing_type=BillingTypes.FIXED
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.cheap_plan, component=backup, price=Decimal(5), amount=1
        )
        sizing = [{"key": "prod:1", "sizing": {"vcpu": 4, "ram": 8}}]
        estimated = self.capacity(sizing, offering=self.cheap.uuid.hex)
        exact = self.capacity(sizing, offering=self.cheap.uuid.hex, exact=True)
        for response in (estimated, exact):
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            row = response.data["offerings"][0]["rows"][0]
            self.assertEqual(Decimal(row["monthly"]), Decimal(21))

    def test_estimates_leave_out_plans_the_organization_may_not_order(self):
        group = structure_factories.OrganizationGroupFactory()
        self.cheap_plan.organization_groups.add(group)
        response = self.capacity([{"key": "prod:1", "sizing": {"vcpu": 4}}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.offerings(response)["Cheap VMs"]["complete"])

    def test_an_exact_quote_simulates_the_organizations_month(self):
        with mock.patch.object(
            template_quotes.billing_simulation,
            "simulate",
            wraps=template_quotes.billing_simulation.simulate,
        ) as simulate:
            response = self.capacity(
                [{"key": "prod:1", "sizing": {"vcpu": 4, "ram": 8}}],
                offering=self.cheap.uuid.hex,
                exact=True,
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(simulate.called)
        self.assertTrue(response.data["exact"])
        row = response.data["offerings"][0]["rows"][0]
        self.assertEqual(Decimal(row["monthly"]), Decimal(16))

    def test_an_exact_quote_takes_a_few_sizings_only(self):
        sizings = [
            {"key": f"env:{n}", "sizing": {"vcpu": n + 1}}
            for n in range(template_quotes.MAX_EXACT_SIZINGS + 1)
        ]
        response = self.capacity(sizings, exact=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class DraftQuoteTest(QuoteFixture):
    """Functions put together in the calculator, not saved as a template,
    priced and started as a template's are."""

    def functions(self):
        return [
            {
                "uuid": "a" * 32,
                "name": "app",
                "role": enums.ComponentRoles.APPLICATION,
                "category": self.category.uuid.hex,
                "sizing": {"vcpu": 4, "ram": 8},
                "count": 2,
            },
            {
                "uuid": "b" * 32,
                "name": "db",
                "category": self.category.uuid.hex,
                "sizing": {"vcpu": 2, "ram": 4},
            },
        ]

    def post(self, action, **data):
        payload = {
            "customer": self.customer.uuid.hex,
            "project": self.project.uuid.hex,
            "components": self.functions(),
        }
        payload.update(data)
        return self.client.post(
            reverse(f"infosystem-template-{action}"), payload, format="json"
        )

    def test_a_draft_costs_what_the_same_template_costs(self):
        draft = self.post("draft-quote")
        self.assertEqual(draft.status_code, status.HTTP_200_OK, draft.data)
        template = self.client.post(
            template_url(self.template, "quote"),
            {"customer": self.customer.uuid.hex, "project": self.project.uuid.hex},
            format="json",
        )
        self.assertEqual(draft.data["monthly"], template.data["monthly"])
        self.assertEqual(
            [c["uuid"] for c in draft.data["components"]], ["a" * 32, "b" * 32]
        )

    def test_a_choice_names_a_function_by_its_uuid(self):
        response = self.post("draft-quote", choices={"a" * 32: self.dear.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Dear VMs cannot price vcpu, so the cheapest that fits is kept.
        app = response.data["components"][0]
        self.assertEqual(app["chosen_offering_uuid"], self.cheap.uuid.hex)

    def test_functions_need_names_of_their_own(self):
        functions = self.functions()
        functions[1]["name"] = "app"
        response = self.post("draft-quote", components=functions)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("components", response.data)

    def test_a_draft_needs_a_function(self):
        response = self.post("draft-quote", components=[])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_prices_need_no_organization(self):
        response = self.client.post(
            reverse("infosystem-template-draft-quote"),
            {"components": self.functions()},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_owner_of_another_organization_cannot_quote(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().owner)
        response = self.post("draft-quote")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_cost_plan_of_a_draft_is_a_pdf(self):
        response = self.post("draft-cost-plan-pdf", excluded={"test": ["b" * 32]})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_a_draft_starts_an_infosystem(self):
        response = self.post("draft-apply", name="Shop")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        environment = models.InfosystemEnvironment.objects.get(
            uuid=response.data["uuid"]
        )
        self.assertEqual(environment.infosystem.name, "Shop")
        self.assertIsNone(environment.infosystem.template)
        app = environment.components.get(name="app")
        self.assertEqual(app.kind, enums.ComponentKinds.PLANNED)
        self.assertEqual(app.intended_plan, self.cheap_plan)
        self.assertEqual(app.planned_limits, {"vcpu": 4, "ram": 8})
        self.assertEqual(app.planned_count, 2)
        self.assertFalse(environment.dependencies.exists())

    def test_a_user_who_may_not_create_infosystems_cannot_start_one(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.post("draft-apply", name="Shop")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TemplateAccessTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        self.fixture = structure_fixtures.ProjectFixture()
        self.published = models.InfosystemTemplate.objects.create(
            name="Published", state=enums.TemplateStates.PUBLISHED
        )
        self.draft = models.InfosystemTemplate.objects.create(name="Draft")

    def test_users_see_published_templates_only(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(template_url())
        self.assertEqual([t["name"] for t in response.data], ["Published"])

    def test_staff_see_drafts(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(template_url())
        self.assertEqual({t["name"] for t in response.data}, {"Published", "Draft"})

    def test_only_staff_curate_templates(self):
        payload = {
            "name": "Archive",
            "components": [{"name": "app"}, {"name": "db"}],
            "dependencies_input": [{"from_component": "app", "to_component": "db"}],
        }
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(template_url(), payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(template_url(), payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(response.data["dependencies"]), 1)

    def test_editing_components_bumps_the_version(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.patch(
            template_url(self.draft), {"components": [{"name": "app"}]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["version"], 2)

    def test_dependency_on_an_unknown_component_is_refused(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            template_url(),
            {
                "name": "Bad",
                "components": [{"name": "app"}],
                "dependencies_input": [{"from_component": "app", "to_component": "db"}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_library_loads_once(self):
        first = template_library.load()
        second = template_library.load()
        self.assertTrue(all(created for _, created in first))
        self.assertFalse(any(created for _, created in second))


class InfosystemParentTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_INFOSYSTEM)
        self.fixture = structure_fixtures.ProjectFixture()
        self.production = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer,
            name="Production",
            project=self.fixture.project,
        )
        self.infosystem = self.production.infosystem
        self.staging = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer,
            infosystem=self.infosystem,
            name="Staging",
            kind=enums.EnvironmentKinds.STAGING,
        )

    def test_infosystem_lists_its_environments_production_first(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(factories.InfosystemFactory.get_url(self.infosystem))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [e["kind"] for e in response.data["environments"]],
            [enums.EnvironmentKinds.PRODUCTION, enums.EnvironmentKinds.STAGING],
        )

    def test_outsider_does_not_see_the_infosystem(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().owner)
        response = self.client.get(factories.InfosystemFactory.get_url())
        self.assertEqual(response.data, [])

    def test_environment_created_alone_starts_an_infosystem(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(),
            {"customer": self.fixture.customer.uuid.hex, "name": "Registry"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["infosystem_name"], "Registry")

    def test_environment_name_is_unique_within_its_infosystem(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(),
            {"infosystem": self.infosystem.uuid.hex, "name": "Staging"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_clone_copies_components_as_planned_at_the_environment_size(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_INFOSYSTEM)
        plan = marketplace_factories.PlanFactory()
        web = factories.ComponentFactory(
            environment=self.production,
            name="web",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=plan,
            planned_limits={"cores": 4, "ram": 8},
            planned_count=3,
        )
        db = factories.ComponentFactory(
            environment=self.production,
            name="db",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=plan,
        )
        models.Dependency.objects.create(
            environment=self.production, from_component=web, to_component=db, port=5432
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.production) + "clone/",
            {"kind": enums.EnvironmentKinds.TEST},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = models.InfosystemEnvironment.objects.get(uuid=response.data["uuid"])
        self.assertEqual(copy.infosystem, self.infosystem)
        self.assertEqual(copy.name, "Test")
        web_copy = copy.components.get(name="web")
        self.assertEqual(web_copy.planned_count, 1)
        self.assertEqual(web_copy.planned_limits, {"cores": 2, "ram": 4})
        self.assertEqual(copy.dependencies.count(), 1)


class InfosystemCapacityTest(QuoteFixture):
    """What an infosystem runs on today, summed per environment in the
    components of a category, to start a capacity forecast from."""

    def setUp(self):
        super().setUp()
        self.infosystem = factories.InfosystemFactory(customer=self.customer)
        self.production = factories.InfosystemEnvironmentFactory(
            infosystem=self.infosystem,
            customer=self.customer,
            name="Production",
            kind=enums.EnvironmentKinds.PRODUCTION,
        )
        self.test_env = factories.InfosystemEnvironmentFactory(
            infosystem=self.infosystem,
            customer=self.customer,
            name="Test",
            kind=enums.EnvironmentKinds.TEST,
        )

    def bind(self, environment, offering, limits, **kwargs):
        resource = marketplace_factories.ResourceFactory(
            offering=offering, project=self.project, limits=limits
        )
        component = factories.ComponentFactory(environment=environment)
        factories.BindingFactory(component=component, resource=resource, **kwargs)
        return resource

    def capacity(self, category=None):
        return self.client.get(
            factories.InfosystemFactory.get_url(self.infosystem, "capacity"),
            {"category": (category or self.category).uuid.hex},
        )

    def environments(self, response):
        return {row["name"]: row for row in response.data["environments"]}

    def test_limits_are_summed_per_environment_in_the_category_types(self):
        self.bind(self.production, self.cheap, {"vcpu": 4, "ram": 8})
        self.bind(self.production, self.cheap, {"vcpu": 2, "ram": 4})
        # Named cpu, but linked to the category's vCPU only on the cheap
        # offering: the dear one's cpu is not the category's.
        self.bind(self.test_env, self.dear, {"cpu": 3, "ram": 2})
        response = self.capacity()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = self.environments(response)
        self.assertEqual(rows["Production"]["amounts"], {"vcpu": 6, "ram": 12})
        self.assertEqual(rows["Production"]["resources_count"], 2)
        self.assertEqual(rows["Test"]["amounts"], {"ram": 2})
        self.assertEqual(
            [row["name"] for row in response.data["environments"]],
            ["Production", "Test"],
        )

    def test_a_resource_bound_twice_counts_once(self):
        resource = self.bind(self.production, self.cheap, {"vcpu": 4, "ram": 8})
        other = factories.ComponentFactory(environment=self.production)
        factories.BindingFactory(
            component=other, resource=resource, scope_kind="Deployment", scope_name="x"
        )
        rows = self.environments(self.capacity())
        self.assertEqual(rows["Production"]["amounts"], {"vcpu": 4, "ram": 8})

    def test_ended_bindings_and_other_categories_are_left_out(self):
        self.bind(
            self.production,
            self.cheap,
            {"vcpu": 4, "ram": 8},
            unbound_at="2026-12-01T00:00:00Z",
        )
        storage = marketplace_factories.CategoryFactory(title="Storage")
        offering = marketplace_factories.OfferingFactory(category=storage)
        self.bind(self.production, offering, {"vcpu": 16})
        rows = self.environments(self.capacity())
        self.assertEqual(rows["Production"]["amounts"], {})
        self.assertEqual(rows["Production"]["resources_count"], 0)

    def test_someone_outside_the_organization_cannot_see_it(self):
        self.client.force_authenticate(structure_fixtures.UserFixture().user)
        response = self.capacity()
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_the_category_is_required(self):
        response = self.client.get(
            factories.InfosystemFactory.get_url(self.infosystem, "capacity")
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class ListPriceQuoteTest(QuoteFixture):
    """A quote without an organization: list prices of what every
    organization may order, for any signed-in user."""

    def quote(self, **data):
        return self.client.post(
            template_url(self.template, "quote"), data, format="json"
        )

    def chosen(self, response, name):
        row = next(c for c in response.data["components"] if c["name"] == name)
        return row, {c["offering_name"]: c for c in row["candidates"]}

    def test_list_prices_match_an_organization_without_discounts(self):
        listed = self.quote()
        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.data)
        priced = self.quote(customer=self.customer.uuid.hex)
        self.assertEqual(priced.status_code, status.HTTP_200_OK, priced.data)
        self.assertEqual(listed.data["monthly"], priced.data["monthly"])
        _row, candidates = self.chosen(listed, "app")
        self.assertTrue(candidates["Cheap VMs"]["fits"])

    def test_an_organization_is_priced_without_simulating_its_month(self):
        with mock.patch.object(
            template_quotes.billing_simulation, "simulate"
        ) as simulate:
            response = self.quote(customer=self.customer.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        simulate.assert_not_called()

    def test_any_signed_in_user_may_ask(self):
        self.client.force_authenticate(structure_fixtures.UserFixture().user)
        response = self.quote()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Naming an organization still needs a role in it.
        response = self.quote(customer=self.customer.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_callers_are_refused(self):
        self.client.force_authenticate(None)
        response = self.quote()
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_offerings_for_some_organizations_only_are_left_out(self):
        group = structure_factories.OrganizationGroupFactory()
        self.cheap.organization_groups.add(group)
        _row, candidates = self.chosen(self.quote(), "app")
        self.assertNotIn("Cheap VMs", candidates)

    def test_a_plan_for_some_organizations_only_is_left_out(self):
        group = structure_factories.OrganizationGroupFactory()
        self.cheap_plan.organization_groups.add(group)
        _row, candidates = self.chosen(self.quote(), "app")
        self.assertFalse(candidates["Cheap VMs"]["fits"])

    def test_a_project_needs_its_organization(self):
        response = self.quote(project=self.project.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_daily_price_is_counted_over_an_average_month(self):
        self.cheap_plan.unit = "day"
        self.cheap_plan.save()
        price = template_quotes.ListPricer().monthly(
            self.cheap_plan, {"vcpu": 1, "ram": 0}
        )
        # 2 a day for a vCPU over 365 / 12 days, 60.833..., rounded up to
        # the cent as an invoice item is.
        self.assertEqual(price, Decimal("60.84"))

    def test_the_capacity_forecast_still_needs_an_organization(self):
        response = self.client.post(
            reverse("infosystem-template-capacity-quote"),
            {
                "category": self.category.uuid.hex,
                "sizings": [{"key": "prod:1", "sizing": {"vcpu": 1}}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("customer", response.data)


class PlatformTest(QuoteFixture):
    """A template's compute functions priced on another runtime platform."""

    def setUp(self):
        super().setUp()
        # "Compute", the fixture's category, is a virtual machine platform.
        self.kubernetes = marketplace_factories.CategoryFactory(title="Kubernetes")
        for type_, name in (("vcpu", "vCPU"), ("ram", "RAM")):
            marketplace_factories.CategoryComponentFactory(
                category=self.kubernetes, type=type_, name=name
            )
        offering = marketplace_factories.OfferingFactory(
            name="Clusters",
            category=self.kubernetes,
            billable=True,
            shared=True,
            state=OfferingStates.ACTIVE,
        )
        plan = marketplace_factories.PlanFactory(offering=offering, unit="month")
        for type_, price in (("vcpu", "1"), ("ram", "1")):
            component = marketplace_factories.OfferingComponentFactory(
                offering=offering, type=type_, billing_type=BillingTypes.LIMIT
            )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=component, price=Decimal(price)
            )

    def quote(self, **data):
        payload = {"customer": self.customer.uuid.hex}
        payload.update(data)
        return self.client.post(
            template_url(self.template, "quote"), payload, format="json"
        )

    def test_platforms_are_listed_by_the_categories_found(self):
        response = self.client.get(reverse("infosystem-template-platforms"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [(p["key"], p["category_uuid"]) for p in response.data],
            [
                ("kubernetes", self.kubernetes.uuid.hex),
                ("virtual-machines", self.category.uuid.hex),
            ],
        )

    def test_compute_functions_move_to_the_platform_chosen(self):
        response = self.quote(platform=self.kubernetes.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        app = next(c for c in response.data["components"] if c["name"] == "app")
        self.assertEqual(app["category_uuid"], self.kubernetes.uuid.hex)
        self.assertEqual([c["offering_name"] for c in app["candidates"]], ["Clusters"])
        # 4 vCPU and 8 GB RAM at 1 each, twice.
        self.assertEqual(Decimal(app["monthly"]), Decimal(24))
        # The template keeps its own category.
        self.app.refresh_from_db()
        self.assertEqual(self.app.category, self.category)

    def test_another_category_is_not_a_platform(self):
        other = marketplace_factories.CategoryFactory(title="Databases")
        response = self.quote(platform=other.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("platform", response.data)

    def test_the_environment_started_runs_on_the_platform(self):
        response = self.client.post(
            template_url(self.template, "apply"),
            {
                "customer": self.customer.uuid.hex,
                "project": self.project.uuid.hex,
                "name": "On Kubernetes",
                "platform": self.kubernetes.uuid.hex,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        environment = models.InfosystemEnvironment.objects.get(
            uuid=response.data["uuid"]
        )
        app = environment.components.get(name="app")
        self.assertEqual(app.category, self.kubernetes)


class ServiceQuoteTest(QuoteFixture):
    """Services ordered beside the infrastructure, monthly and once."""

    def setUp(self):
        super().setUp()
        self.support = marketplace_factories.CategoryFactory(title="Support")
        self.offering = marketplace_factories.OfferingFactory(
            name="Support and consulting",
            category=self.support,
            billable=True,
            shared=True,
            state=OfferingStates.ACTIVE,
        )
        self.plan = marketplace_factories.PlanFactory(
            offering=self.offering, unit="month"
        )
        for type_, billing, period, price, amount in (
            ("support", BillingTypes.FIXED, None, "900", 1),
            ("onboarding", BillingTypes.ONE_TIME, None, "500", 1),
            ("days", BillingTypes.LIMIT, LimitPeriods.TOTAL, "800", 0),
            ("hours", BillingTypes.LIMIT, LimitPeriods.ANNUAL, "120", 0),
            ("tickets", BillingTypes.USAGE, None, "10", 0),
        ):
            component = marketplace_factories.OfferingComponentFactory(
                offering=self.offering,
                type=type_,
                billing_type=billing,
                **({"limit_period": period} if period else {}),
            )
            marketplace_factories.PlanComponentFactory(
                plan=self.plan,
                component=component,
                price=Decimal(price),
                amount=amount,
            )

    def service(self, **quantities):
        return {
            "key": "support",
            "offering": self.offering.uuid.hex,
            "plan": self.plan.uuid.hex,
            "quantities": quantities,
        }

    def quote(self, services, **data):
        payload = {"customer": self.customer.uuid.hex, "services": services}
        payload.update(data)
        return self.client.post(
            reverse("infosystem-template-service-quote"), payload, format="json"
        )

    def test_each_component_is_priced_as_the_invoice_bills_it(self):
        response = self.quote([self.service(days=10, hours=24, tickets=5)])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # 900 a month, 24 hours a year at 120 (240 a month), 5 tickets at 10.
        self.assertEqual(Decimal(response.data["monthly"]), Decimal(1190))
        # 500 onboarding and 10 days at 800, once.
        self.assertEqual(Decimal(response.data["one_time"]), Decimal(8500))
        lines = {line["type"]: line for line in response.data["services"][0]["lines"]}
        self.assertEqual(lines["days"]["charge"], "one_time")
        self.assertEqual(lines["hours"]["charge"], "monthly")

    def test_service_offerings_list_how_each_plan_bills(self):
        response = self.client.get(
            reverse("infosystem-template-service-offerings"),
            {"customer": self.customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([o["name"] for o in response.data], ["Support and consulting"])
        components = {c["type"]: c for c in response.data[0]["plans"][0]["components"]}
        self.assertTrue(components["days"]["quantity"])
        self.assertFalse(components["support"]["quantity"])
        self.assertEqual(components["onboarding"]["charge"], "one_time")

    def test_an_offering_of_another_category_is_refused(self):
        item = self.service()
        item["offering"] = self.cheap.uuid.hex
        item["plan"] = self.cheap_plan.uuid.hex
        response = self.quote([item])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_plan_of_another_offering_is_refused(self):
        item = self.service()
        item["plan"] = self.cheap_plan.uuid.hex
        response = self.quote([item])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_another_organization_may_not_price_with_this_one(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().owner)
        response = self.quote([self.service()])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_cost_plan_lists_the_services(self):
        plan = template_quotes.cost_plan(self.template, self.customer, self.project)
        services = service_pricing.quote(
            self.customer,
            self.project,
            [
                {
                    "key": "support",
                    "offering": self.offering,
                    "plan": self.plan,
                    "quantities": {"days": Decimal(10)},
                }
            ],
        )
        data = cost_plan_pdf.get_cost_plan_pdf_data(plan, self.customer, services)
        self.assertEqual(data["services"][0]["name"], "Support and consulting")
        self.assertIn("Services per month", [s["label"] for s in data["summary"]])
        response = self.client.post(
            template_url(self.template, "cost_plan_pdf"),
            {
                "customer": self.customer.uuid.hex,
                "services": [self.service(days=10)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.content.startswith(b"%PDF"))
