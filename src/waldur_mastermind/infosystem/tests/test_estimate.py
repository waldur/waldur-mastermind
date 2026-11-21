import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import enums
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.marketplace import billing_simulation
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories

JANUARY = "2027-01-01"


@freeze_time("2026-12-10")
class EstimateTest(test.APITestCase):
    def setUp(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": True}
        )
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        offering = marketplace_factories.OfferingFactory(
            customer=self.customer, billable=True
        )
        self.small = self._plan(offering, "Small", [("vm", BillingTypes.FIXED, "0.80")])
        self.ha = self._plan(
            offering,
            "HA",
            [
                ("vm", BillingTypes.FIXED, "3.20"),
                ("switch", BillingTypes.ON_PLAN_SWITCH, "50"),
            ],
        )
        self.infosystem = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        self.web = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="web",
            selector={"type": "resource", "name_glob": "kp-web-*"},
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.vm = marketplace_factories.ResourceFactory(
                name="kp-web-1",
                project=self.project,
                offering=offering,
                plan=self.small,
                state=ResourceStates.CREATING,
            )
            self.vm.state = ResourceStates.OK
            self.vm.save()
            # Not part of the infosystem, but billed to the same organisation.
            self.other = marketplace_factories.ResourceFactory(
                name="mail",
                project=self.project,
                offering=offering,
                plan=self.small,
                state=ResourceStates.OK,
            )
        self.client.force_authenticate(self.fixture.owner)

    def _plan(self, offering, name, components):
        plan = marketplace_factories.PlanFactory(
            offering=offering, name=name, unit="day"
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

    def post(self, changes):
        return self.client.post(
            factories.InfosystemFactory.get_url(self.infosystem) + "estimate/",
            {"changes": changes, "month": JANUARY},
            format="json",
        )

    def test_switch_matches_the_simulation(self):
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": self.ha.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        expected = billing_simulation.estimate(
            self.customer,
            [billing_simulation.Change("switch", resource=self.vm, plan=self.ha)],
            datetime.date(2027, 1, 1),
        )
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]),
            expected.monthly_difference,
        )
        # (3.20 - 0.80) x 31 days; the switch fee is a one-off.
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("74.40")
        )
        self.assertEqual(Decimal(response.data["one_off"]), Decimal("50.00"))
        # Only the bound VM counts as the infosystem's: 0.80 x 31.
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("24.80")
        )
        self.assertEqual(Decimal(response.data["monthly"]["current"]), Decimal("49.60"))

    def test_add_and_remove(self):
        response = self.post(
            [
                {"action": "add", "plan": self.small.uuid.hex, "name": "kp-web-2"},
                {"action": "remove", "resource": self.vm.uuid.hex},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["monthly"]["difference"]), 0)

    def test_planned_component_is_priced_on_its_plan(self):
        lb = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post([{"action": "add", "component": lb.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("99.20")
        )

    def test_resource_not_bound_to_the_infosystem_is_refused(self):
        response = self.post([{"action": "remove", "resource": self.other.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_outside_the_infosystem_is_refused(self):
        other = structure_factories.ProjectFactory(customer=self.customer)
        response = self.post(
            [{"action": "add", "plan": self.small.uuid.hex, "project": other.uuid.hex}]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_switch_to_another_offering_is_refused(self):
        foreign = marketplace_factories.PlanFactory()
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": foreign.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_action_is_refused(self):
        response = self.post([{"action": "grow"}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nothing_is_saved(self):
        before = invoice_models.InvoiceItem.objects.count()
        self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(invoice_models.InvoiceItem.objects.count(), before)
        self.assertFalse(
            invoice_models.Invoice.objects.filter(year=2027, month=1).exists()
        )

    def test_project_member_cannot_estimate(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_not_estimated_is_limited_to_the_infosystem(self):
        usage = marketplace_factories.OfferingComponentFactory(
            offering=self.small.offering,
            type="traffic",
            billing_type=BillingTypes.USAGE,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.small, component=usage, price=Decimal("0.10")
        )
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [row["resource_name"] for row in response.data["not_estimated"]],
            ["kp-web-1"],
        )

    def test_added_usage_component_is_listed_as_not_estimated(self):
        usage = marketplace_factories.OfferingComponentFactory(
            offering=self.ha.offering,
            type="nodes",
            billing_type=BillingTypes.USAGE,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.ha, component=usage, price=Decimal("18")
        )
        lb = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post([{"action": "add", "component": lb.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn(
            ("lb", "nodes"),
            [
                (row["resource_name"], row["component_type"])
                for row in response.data["not_estimated"]
            ],
        )

    def test_change_the_marketplace_would_refuse_is_refused(self):
        self.small.offering.customer.blocked = True
        self.small.offering.customer.save()
        response = self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("is blocked", str(response.data))

    def test_limits_outside_the_component_bounds_are_refused(self):
        cores = marketplace_factories.OfferingComponentFactory(
            offering=self.small.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            min_value=1,
            max_value=8,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.small, component=cores, price=Decimal("1")
        )
        response = self.post(
            [
                {
                    "action": "resize",
                    "resource": self.vm.uuid.hex,
                    "limits": {"cores": 32},
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not accept the limits", str(response.data))
