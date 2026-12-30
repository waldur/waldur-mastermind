"""A limit-based OpenStack offering in use gains GPU models one after another.

The usual way to start charging for GPUs: tenants stay on their plan, and the
provider adds a component and a price for each GPU model as it is installed.
"""

from decimal import Decimal

from ddt import data, ddt
from freezegun import freeze_time

from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.tasks import create_monthly_invoices
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BillingModes,
    BillingTypes,
    LimitPeriods,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import CORES_TYPE, models

from .test_enable_gpu_billing import EnableGpuBillingForExistingTenantBase
from .test_pci_alias_billing import GPU, gpu_server

L40S = "L40S_48G"


class AddGpuModelsBase(EnableGpuBillingForExistingTenantBase):
    def setUp(self):
        super().setUp()
        self.list_servers.return_value = [
            gpu_server("a", "ACTIVE", {GPU: 2}),
            gpu_server("b", "ACTIVE", {L40S: 1}),
        ]

    def add_model(self, component_type, name):
        self.post(
            marketplace_factories.OfferingFactory,
            self.resource.offering,
            "create_offering_component",
            {
                "type": component_type,
                "name": name,
                "measured_unit": "GPU-hours",
                "billing_type": BillingTypes.USAGE,
            },
        )

    def set_prices(self, plan, **changes):
        """Send every price, scheduled ones included, as the price form does."""
        prices = {
            row.component.type: str(
                row.price if row.future_price is None else row.future_price
            )
            for row in plan.components.all()
        }
        self.post(
            marketplace_factories.PlanFactory,
            plan,
            "update_prices",
            {"prices": {**prices, **changes}},
        )

    def start_month(self, when):
        with freeze_time(when):
            create_monthly_invoices()

    def items(self, month):
        """Quantity and unit price of each line of the tenant, by component."""
        return {
            item.details["offering_component_type"]: (item.quantity, item.unit_price)
            for item in invoice_models.InvoiceItem.objects.filter(
                resource=self.resource, invoice__month=month
            )
        }

    def limit_lines(self, month):
        return {k: v for k, v in self.items(month).items() if k not in (GPU, L40S)}


@ddt
class AddGpuModelsTest(AddGpuModelsBase):
    def use_mode(self, mode):
        """The two ways an offering ends up limit-based: its plan says so, or the
        plan inherits components that are limit-based themselves."""
        self.plan.billing_mode = mode
        self.plan.save()
        self.resource.offering.components.all().update(
            billing_type=BillingTypes.LIMIT, limit_period=LimitPeriods.MONTH
        )

    @data(BillingModes.LIMIT, BillingModes.INHERIT)
    def test_models_added_in_different_months(self, mode):
        self.use_mode(mode)
        self.start_month("2026-10-01T00:10:00Z")
        self.start_month("2026-11-01T00:10:00Z")
        fee = self.limit_lines(11)
        self.assertEqual(fee[CORES_TYPE], (8, 1))

        # November: the first model.
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
            self.enable()
        self.poll("2026-11-10T11:00:00Z")
        self.assertEqual(self.items(11), {**fee, GPU: (2, 0)})

        # December: the first model is charged, and the second one is added.
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        with freeze_time("2026-12-10T10:00:00Z"):
            self.add_model(L40S, "NVIDIA L40S")
            self.set_prices(self.plan, **{L40S: "2"})
        self.poll("2026-12-10T11:00:00Z")
        december = self.items(12)
        self.assertEqual(december[GPU][1], 5)
        self.assertEqual(december[L40S], (1, 0))
        self.assertEqual(self.limit_lines(12), fee)

        # January: both are charged, each at its own price.
        self.start_month("2027-01-01T00:10:00Z")
        self.poll("2027-01-01T01:00:00Z")
        self.poll("2027-01-01T02:00:00Z")
        january = self.items(1)
        self.assertEqual(january[GPU][1], 5)
        self.assertEqual(january[L40S][1], 2)
        self.assertEqual(january[GPU][0], 2 * january[L40S][0])
        self.assertEqual(self.limit_lines(1), fee)
        # What was invoiced before does not change.
        self.assertEqual(self.items(11)[GPU], (2, 0))
        self.assertEqual(self.items(12)[L40S], (1, 0))

    def test_two_models_added_in_one_month_start_together(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
        with freeze_time("2026-11-20T10:00:00Z"):
            self.add_model(L40S, "NVIDIA L40S")
            self.set_prices(self.plan, **{L40S: "2"})
            self.enable()
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        december = self.items(12)
        self.assertEqual(december[GPU], (2, 5))
        self.assertEqual(december[L40S], (1, 2))

    def test_model_without_a_price_is_free_and_disturbs_nothing(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
            self.enable()
            self.add_model(L40S, "NVIDIA L40S")
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        december = self.items(12)
        self.assertEqual(december[GPU], (2, 5))
        self.assertEqual(december[L40S], (1, 0))

    def test_model_without_a_component_does_not_stop_the_others(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
            self.enable()
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        self.assertEqual(self.items(12)[GPU], (2, 5))
        self.assertNotIn(L40S, self.items(12))

        # Hours before the component existed are not charged afterwards.
        with freeze_time("2026-12-10T10:00:00Z"):
            self.add_model(L40S, "NVIDIA L40S")
        self.poll("2026-12-10T10:30:00Z")
        self.assertEqual(self.items(12)[L40S][0], 1)

    def test_hours_of_each_model_are_split_by_server(self):
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.add_model(L40S, "NVIDIA L40S")
            self.enable()
        self.poll("2026-11-10T11:00:00Z")
        self.assertCountEqual(
            models.ServerComponentUsage.objects.values_list(
                "component_usage__component__type", "server_name", "usage"
            ),
            [(GPU, "vm-a", Decimal(2)), (L40S, "vm-b", Decimal(1))],
        )

    def test_limits_can_still_be_changed(self):
        with freeze_time("2026-11-01T00:10:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
            self.enable()
            self.post(
                marketplace_factories.ResourceFactory,
                self.resource,
                "update_limits",
                {"limits": {"cores": 16, "ram": 8192, "storage": 10240}},
            )
        order = marketplace_models.Order.objects.get(resource=self.resource)
        self.assertEqual(order.limits["cores"], 16)
        self.assertNotIn(GPU, order.limits)

    def test_tenant_on_an_archived_plan_gets_the_price_too(self):
        self.plan.archived = True
        self.plan.save()
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.set_prices(self.plan, **{GPU: "5"})
            self.enable()
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        self.assertEqual(self.items(12)[GPU], (2, 5))

    def test_price_left_out_of_an_update_becomes_zero(self):
        # Prices are replaced as a whole. A script that sends only the GPU price
        # makes the cores free from the next month.
        with freeze_time("2026-11-10T10:00:00Z"):
            self.add_model(GPU, "NVIDIA B200")
            self.enable()
            self.post(
                marketplace_factories.PlanFactory,
                self.plan,
                "update_prices",
                {"prices": {GPU: "5"}},
            )
        self.start_month("2026-12-01T00:10:00Z")
        self.poll("2026-12-01T01:00:00Z")
        self.assertEqual(self.items(12)[GPU], (2, 5))
        self.assertEqual(self.items(12)[CORES_TYPE], (8, 0))
