import time
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.catalog import offering_lint
from waldur_mastermind.marketplace.enums import BillingTypes, OfferingStates
from waldur_mastermind.marketplace.tests import factories


def component(type_, billing_type, price, unit="GB", amount=1, **extra):
    return {
        "type": type_,
        "name": type_,
        "billing_type": billing_type,
        "measured_unit": unit,
        "price": str(price),
        "amount": amount,
        "is_prepaid": False,
        "future_price": None,
        **extra,
    }


def offering(components, unit="month", **extra):
    data = {
        "uuid": "a" * 32,
        "name": "Cloud",
        "customer_uuid": "c" * 32,
        "country": "EE",
        "latitude": None,
        "longitude": None,
        "plans": [
            {
                "uuid": "b" * 32,
                "name": "Default",
                "unit": unit,
                "archived": False,
                "components": components,
            }
        ],
    }
    data.update(extra)
    return data


def codes(offerings):
    return [f.code for f in offering_lint.lint(offerings)]


class OfferingLintTest(test.APITestCase):
    def test_clean_offering_has_no_findings(self):
        data = offering([component("cores", BillingTypes.LIMIT, "0.10", "cores")])
        self.assertEqual(codes([data]), [])

    def test_no_site(self):
        data = offering(
            [component("cores", BillingTypes.LIMIT, 1, "cores")],
            country="",
            name="EE02 (Tallinn)",
        )
        (finding,) = offering_lint.lint([data])
        self.assertEqual(finding.code, offering_lint.NO_SITE)
        # The name is not read for a site.
        self.assertNotIn("EE02", finding.message)

    def test_coordinates_are_enough_for_a_site(self):
        data = offering(
            [component("cores", BillingTypes.LIMIT, 1, "cores")],
            country="",
            latitude=59.4,
            longitude=24.7,
        )
        self.assertEqual(codes([data]), [])

    def test_monthly_package_billed_as_usage(self):
        data = offering([component("pkg", BillingTypes.USAGE, 900, unit="month")])
        self.assertEqual(codes([data]), [offering_lint.MONTHLY_PACKAGE_AS_USAGE])
        fixed = offering([component("pkg", BillingTypes.FIXED, 900, unit="month")])
        self.assertEqual(codes([fixed]), [])

    def test_no_unit(self):
        data = offering([component("cores", BillingTypes.LIMIT, 1, unit="")])
        self.assertEqual(codes([data]), [offering_lint.NO_UNIT])
        fixed = offering([component("fee", BillingTypes.FIXED, 1, unit="")])
        self.assertEqual(codes([fixed]), [])

    def test_one_time_without_amount(self):
        for billing_type in (BillingTypes.ONE_TIME, BillingTypes.ON_PLAN_SWITCH):
            data = offering([component("fee", billing_type, 150, "tk", amount=0)])
            self.assertEqual(
                codes([data]), [offering_lint.ONE_TIME_WITHOUT_AMOUNT], billing_type
            )

    def test_prepaid_one_time_bills_the_limit_not_the_amount(self):
        data = offering(
            [
                component(
                    "gpu", BillingTypes.ONE_TIME, 150, "h", amount=0, is_prepaid=True
                )
            ]
        )
        self.assertEqual(codes([data]), [])

    def test_free_one_time_component_is_fine(self):
        data = offering([component("fee", BillingTypes.ONE_TIME, 0, "tk", amount=0)])
        self.assertEqual(codes([data]), [])

    def test_future_price_differs(self):
        data = offering(
            [
                component(
                    "cores", BillingTypes.LIMIT, "1.50", "cores", future_price="1.25"
                )
            ]
        )
        self.assertEqual(codes([data]), [offering_lint.FUTURE_PRICE_DIFFERS])

    def test_archived_plans_are_ignored(self):
        data = offering([component("fee", BillingTypes.ONE_TIME, 1, "tk", amount=0)])
        data["plans"][0]["archived"] = True
        self.assertEqual(codes([data]), [])


class PlanUnitMismatchTest(test.APITestCase):
    def priced(self, billing_type, prices, **extra):
        return offering(
            [
                component(f"c{i}", billing_type, price, "units")
                for i, price in enumerate(prices)
            ],
            **extra,
        )

    def test_same_fixed_prices_on_different_plan_units(self):
        daily = self.priced(
            BillingTypes.FIXED,
            ["0.072", "0.0312"],
            unit="day",
            uuid="1" * 32,
            name="Tenant",
        )
        monthly = self.priced(
            BillingTypes.FIXED,
            ["0.072", "0.0312", "1.25"],
            uuid="2" * 32,
            name="Namespace",
        )
        self.assertEqual(
            codes([daily, monthly]), [offering_lint.PLAN_UNIT_MISMATCH] * 2
        )
        other_provider = dict(monthly, customer_uuid="d" * 32)
        self.assertEqual(codes([daily, other_provider]), [])

    def test_prices_the_plan_unit_does_not_bill_are_not_compared(self):
        # Limit and usage components are not billed per the plan's unit.
        for billing_type in (BillingTypes.LIMIT, BillingTypes.USAGE):
            daily = self.priced(
                billing_type, [1, 2], unit="day", uuid="1" * 32, name="A"
            )
            monthly = self.priced(billing_type, [1, 2], uuid="2" * 32, name="B")
            self.assertNotIn(
                offering_lint.PLAN_UNIT_MISMATCH,
                codes([daily, monthly]),
                billing_type,
            )

    def test_few_shared_prices_among_many_are_not_a_mismatch(self):
        daily = self.priced(
            BillingTypes.FIXED,
            [1, 2, 3, 4, 5, 6],
            unit="day",
            uuid="1" * 32,
            name="A",
        )
        monthly = self.priced(
            BillingTypes.FIXED, [1, 2, 30, 40, 50, 60], uuid="2" * 32, name="B"
        )
        self.assertNotIn(offering_lint.PLAN_UNIT_MISMATCH, codes([daily, monthly]))

    def test_many_plans_of_one_provider_lint_quickly(self):
        offerings = [
            self.priced(
                BillingTypes.FIXED,
                [f"0.0{i % 50 + 1}", f"0.1{i % 50 + 1}"],
                uuid=f"{i:032x}",
                name=f"Offering {i}",
                unit="day" if i % 2 else "month",
            )
            for i in range(500)
        ]
        started = time.monotonic()
        findings = offering_lint.lint(offerings)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5, elapsed)
        self.assertTrue(
            any(f.code == offering_lint.PLAN_UNIT_MISMATCH for f in findings)
        )


class FromOfferingTest(test.APITestCase):
    def test_findings_from_the_database(self):
        db_offering = factories.OfferingFactory(country="")
        offering_component = factories.OfferingComponentFactory(
            offering=db_offering,
            type="pkg",
            name="Support package",
            billing_type=BillingTypes.USAGE,
            measured_unit="month",
        )
        plan = factories.PlanFactory(offering=db_offering)
        factories.PlanComponentFactory(
            plan=plan, component=offering_component, price=Decimal(900)
        )
        self.assertEqual(
            sorted(codes([offering_lint.from_offering(db_offering)])),
            sorted([offering_lint.MONTHLY_PACKAGE_AS_USAGE, offering_lint.NO_SITE]),
        )


class SiteFromParentTest(test.APITestCase):
    def site_codes(self, db_offering):
        return [
            code
            for code in codes([offering_lint.from_offering(db_offering)])
            if code == offering_lint.NO_SITE
        ]

    def test_an_offering_without_a_site_runs_where_its_parent_does(self):
        parent = factories.OfferingFactory(country="EE")
        child = factories.OfferingFactory(country="", parent=parent)
        self.assertEqual(offering_lint.from_offering(child)["country"], "EE")
        self.assertEqual(self.site_codes(child), [])

    def test_parent_coordinates_are_enough(self):
        parent = factories.OfferingFactory(country="", latitude=59.4, longitude=24.7)
        child = factories.OfferingFactory(country="", parent=parent)
        self.assertEqual(self.site_codes(child), [])

    def test_the_offerings_own_site_wins(self):
        parent = factories.OfferingFactory(country="EE")
        child = factories.OfferingFactory(country="LV", parent=parent)
        self.assertEqual(offering_lint.from_offering(child)["country"], "LV")

    def test_no_site_on_the_offering_or_its_parent(self):
        parent = factories.OfferingFactory(country="")
        child = factories.OfferingFactory(country="", parent=parent)
        self.assertEqual(self.site_codes(child), [offering_lint.NO_SITE])


class OfferingLintActionTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.offering = factories.OfferingFactory(
            customer=self.fixture.customer, country=""
        )
        offering_component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="pkg",
            billing_type=BillingTypes.USAGE,
            measured_unit="month",
        )
        plan = factories.PlanFactory(offering=self.offering)
        factories.PlanComponentFactory(
            plan=plan, component=offering_component, price=Decimal(900)
        )
        self.url = factories.OfferingFactory.get_url(self.offering, action="lint")
        Feature.objects.update_or_create(
            key="marketplace.offering_data_quality", defaults={"value": True}
        )

    def test_hidden_while_the_feature_is_disabled(self):
        Feature.objects.filter(key="marketplace.offering_data_quality").update(
            value=False
        )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_staff_gets_findings(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["counts"],
            {"monthly_package_as_usage": 1, "no_site": 1},
        )
        finding = next(
            f
            for f in response.data["findings"]
            if f["code"] == offering_lint.MONTHLY_PACKAGE_AS_USAGE
        )
        self.assertEqual(finding["component_type"], "pkg")

    def test_unrelated_user_cannot_see_a_private_offering(self):
        self.offering.shared = False
        self.offering.save()
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (403, 404))


def db_offering_with_plan(customer, prices, unit, **extra):
    db_offering = factories.OfferingFactory(customer=customer, country="EE", **extra)
    plan = factories.PlanFactory(offering=db_offering, unit=unit)
    for index, price in enumerate(prices):
        offering_component = factories.OfferingComponentFactory(
            offering=db_offering,
            type=f"c{index}",
            billing_type=BillingTypes.FIXED,
            measured_unit="units",
        )
        factories.PlanComponentFactory(
            plan=plan, component=offering_component, price=Decimal(price)
        )
    return db_offering


class OfferingLintSiblingAccessTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.offering = db_offering_with_plan(
            self.fixture.customer, ["0.072", "0.0312"], "month", shared=True
        )
        db_offering_with_plan(
            self.fixture.customer,
            ["0.072", "0.0312"],
            "day",
            name="Unannounced draft",
            state=OfferingStates.DRAFT,
            shared=False,
        )
        self.url = factories.OfferingFactory.get_url(self.offering, action="lint")
        Feature.objects.update_or_create(
            key="marketplace.offering_data_quality", defaults={"value": True}
        )

    def test_unrelated_user_cannot_lint_a_shared_offering(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (403, 404))
        self.assertNotIn("Unannounced draft", str(response.data))

    def test_provider_owner_sees_the_sibling_it_compares_with(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("Unannounced draft", str(response.data))

    def test_offering_manager_does_not_see_siblings_it_cannot_list(self):
        # As in permissions.yaml: an offering manager may update its offering.
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)
        self.client.force_authenticate(manager)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("Unannounced draft", str(response.data))
        self.assertNotIn(
            offering_lint.PLAN_UNIT_MISMATCH, response.data["counts"], response.data
        )

    def test_provider_member_who_cannot_update_the_offering_is_refused(self):
        # Seeing the offering is not enough: the findings are the provider's.
        reader = structure_factories.UserFactory()
        self.fixture.customer.add_user(reader, CustomerRole.SUPPORT)
        self.client.force_authenticate(reader)
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (403, 404))
        self.assertNotIn("Unannounced draft", str(response.data))

    def test_support_can_read_it(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_support=True))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)

    def test_query_count_does_not_grow_with_siblings(self):
        self.client.force_authenticate(self.fixture.staff)

        def count():
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200, response.data)
            return len(queries)

        before = count()
        for index in range(5):
            db_offering_with_plan(
                self.fixture.customer, [index + 1, index + 2, index + 3], "month"
            )
        self.assertEqual(count(), before)
