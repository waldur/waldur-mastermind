"""Turning GPU billing on for an OpenStack offering whose tenants exist already.

Goes through the API calls a provider makes in the UI, and polls and closes the
month as the periodic tasks do.
"""

from decimal import Decimal

from django.utils import timezone
from freezegun import freeze_time

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.tasks import create_monthly_invoices
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BillingModes,
    BillingTypes,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders.utils import process_order
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import CORES_TYPE, utils

from .test_inactive_instance_billing import InactiveInstanceBillingBase
from .test_pci_alias_billing import GPU, gpu_server


class EnableGpuBillingForExistingTenantBase(InactiveInstanceBillingBase):
    def setUp(self):
        # Load the URL modules before the clock is frozen: pydantic cannot build
        # its schemas from freezegun's datetime.
        self.client.get("/api/")
        with freeze_time("2026-10-05T10:00:00Z"):
            super().setUp()
            offering = self.resource.offering
            offering.state = OfferingStates.ACTIVE
            offering.save()
            self.plan = marketplace_factories.PlanFactory(
                offering=offering, name="VPC", billing_mode=BillingModes.LIMIT
            )
            for component in offering.components.all():
                marketplace_factories.PlanComponentFactory(
                    plan=self.plan, component=component, price=1
                )
            # The tenant as an earlier order left it: no billing on the way.
            marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
                plan=self.plan,
                state=ResourceStates.OK,
                limits={"cores": 8, "ram": 8192, "storage": 10240},
            )
            self.resource.refresh_from_db()
            invoice_models.Invoice.objects.all().delete()
            marketplace_models.ResourcePlanPeriod.objects.create(
                resource=self.resource, plan=self.plan, start=timezone.now()
            )
        self.list_servers.return_value = [gpu_server("a", "ACTIVE", {GPU: 2})]
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def post(self, factory, instance, action, payload):
        response = self.client.post(factory.get_url(instance, action), payload)
        self.assertIn(response.status_code, (200, 201), response.data)

    def add_component(self):
        self.post(
            marketplace_factories.OfferingFactory,
            self.resource.offering,
            "create_offering_component",
            {
                "type": GPU,
                "name": "NVIDIA B200",
                "measured_unit": "GPU-hours",
                "billing_type": BillingTypes.USAGE,
            },
        )

    def set_gpu_price(self, plan, price):
        prices = {c.component.type: str(c.price) for c in plan.components.all()}
        self.post(
            marketplace_factories.PlanFactory,
            plan,
            "update_prices",
            {"prices": {**prices, GPU: price}},
        )

    def enable(self):
        self.post(
            marketplace_factories.OfferingFactory,
            self.resource.offering,
            "update_integration",
            {"plugin_options": {"bill_flavor_gpus": True}},
        )

    def poll(self, when):
        with freeze_time(when):
            utils.import_usage(
                marketplace_models.Resource.objects.get(pk=self.resource.pk)
            )

    def gpu_items(self, month):
        return invoice_models.InvoiceItem.objects.filter(
            resource=self.resource,
            invoice__month=month,
            details__offering_component_type=GPU,
        )


class EnableGpuBillingForExistingTenantTest(EnableGpuBillingForExistingTenantBase):
    def test_component_without_the_option_bills_nothing(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_component()
            self.set_gpu_price(self.plan, "5")
        self.poll("2026-11-10T11:00:00Z")
        self.assertFalse(self.gpu_items(11).exists())

    def test_option_without_a_component_bills_nothing_and_keeps_polling(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.enable()
        self.poll("2026-11-10T11:00:00Z")
        self.assertFalse(self.gpu_items(11).exists())
        # Only the missing component is skipped; the others are still polled.
        self.resource.refresh_from_db()
        self.assertIn(CORES_TYPE, self.resource.current_usages)

    def test_price_added_to_a_plan_in_use_applies_from_the_next_month(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_component()
            self.set_gpu_price(self.plan, "5")
            self.enable()
        self.poll("2026-11-10T11:00:00Z")
        self.poll("2026-11-10T12:00:00Z")
        november = self.gpu_items(11).get()
        self.assertEqual(november.quantity, 4)
        # Existing tenants are not charged for a price their plan did not have.
        self.assertEqual(november.unit_price, 0)

        with freeze_time("2026-12-01T00:10:00Z"):
            create_monthly_invoices()
        self.poll("2026-12-01T01:00:00Z")
        december = self.gpu_items(12).get()
        self.assertEqual(december.unit_price, Decimal(5))
        self.assertGreater(december.quantity, 0)
        self.assertEqual(self.gpu_items(11).get().unit_price, 0)

    def test_limit_components_are_billed_as_before(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_component()
            self.set_gpu_price(self.plan, "5")
            self.enable()
            create_monthly_invoices()
        self.poll("2026-11-10T11:00:00Z")
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits["cores"], 8)
        cores = invoice_models.InvoiceItem.objects.filter(
            resource=self.resource,
            invoice__month=11,
            details__offering_component_type=CORES_TYPE,
        )
        self.assertEqual(cores.count(), 1)
        self.assertEqual(cores.get().quantity, 8)

    def test_moving_to_a_new_plan_bills_gpus_at_once(self):
        with freeze_time("2026-11-01T00:10:00Z"):
            create_monthly_invoices()
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_component()
            new_plan = marketplace_factories.PlanFactory(
                offering=self.resource.offering,
                name="VPC with GPUs",
                billing_mode=BillingModes.LIMIT,
            )
            for plan_component in self.plan.components.exclude(component__type=GPU):
                marketplace_factories.PlanComponentFactory(
                    plan=new_plan, component=plan_component.component, price=1
                )
            self.set_gpu_price(new_plan, "5")
            self.enable()
            self.post(
                marketplace_factories.ResourceFactory,
                self.resource,
                "switch_plan",
                {"plan": marketplace_factories.PlanFactory.get_public_url(new_plan)},
            )
            order = marketplace_models.Order.objects.get(resource=self.resource)
            process_order(order, structure_factories.UserFactory(is_staff=True))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.plan, new_plan)
        self.poll("2026-11-10T11:00:00Z")
        self.assertEqual(self.gpu_items(11).get().unit_price, Decimal(5))
        # A monthly fee is not prorated, so in the month of the move the limits
        # are charged under both plans.
        cores = invoice_models.InvoiceItem.objects.filter(
            resource=self.resource,
            invoice__month=11,
            details__offering_component_type=CORES_TYPE,
        )
        self.assertEqual([item.total for item in cores], [Decimal(8), Decimal(8)])
        self.assertCountEqual(
            [item.details["plan_uuid"] for item in cores],
            [self.plan.uuid.hex, new_plan.uuid.hex],
        )
