from unittest import mock

from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core import utils as core_utils
from waldur_mastermind.common.utils import parse_datetime
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    BillingTypes,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import (
    CORES_TYPE,
    RAM_TYPE,
    STORAGE_MODE_DYNAMIC,
    STORAGE_MODE_FIXED,
    STORAGE_TYPE,
)
from waldur_openstack.tests.fixtures import (
    OpenStackFixture,
)


@freeze_time("2019-09-10")
class BaseTenantInvoiceTest(test.APITestCase):
    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING
        )
        self.limits = {
            RAM_TYPE: 1 * 1024,
            CORES_TYPE: 2,
            STORAGE_TYPE: 3 * 1024,
        }
        self.prices = {
            RAM_TYPE: 10,
            CORES_TYPE: 100,
            STORAGE_TYPE: 1,
        }
        for ct in [RAM_TYPE, CORES_TYPE, STORAGE_TYPE]:
            marketplace_factories.OfferingComponentFactory(
                offering=self.offering,
                type=ct,
                billing_type=BillingTypes.LIMIT,
            )

    def create_plan(self, prices, unit=marketplace_models.Plan.Units.PER_DAY):
        plan = marketplace_factories.PlanFactory(offering=self.offering, unit=unit)
        for ct in prices.keys():
            marketplace_factories.PlanComponentFactory(
                plan=plan,
                component=self.offering.components.get(type=ct),
                price=prices[ct],
            )
        return plan

    def create_resource(
        self, prices, limits, unit=marketplace_models.Plan.Units.PER_DAY
    ) -> marketplace_models.Resource:
        plan = self.create_plan(prices, unit)
        resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            plan=plan,
            limits=limits,
            state=ResourceStates.CREATING,
        )
        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.CREATE
        )
        return resource

    def update_resource_limits(self, resource: marketplace_models.Resource, new_limits):
        order = marketplace_factories.OrderFactory(
            project=resource.project,
            offering=self.offering,
            resource=resource,
            # As resource_changes builds a limit change: on the resource's own
            # plan. A different one would settle as a plan switch.
            plan=resource.plan,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
            limits=new_limits,
        )
        resource.set_state_updating()
        resource.save()
        orders_services.complete_order(order_or_resource=order)

    def delete_resource(self, resource):
        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.TERMINATE
        )


class TenantInvoiceTest(BaseTenantInvoiceTest):
    def test_when_resource_is_created_invoice_is_updated(self):
        resource = self.create_resource(self.prices, self.limits)
        invoice_items = invoices_models.InvoiceItem.objects.filter(resource=resource)
        self.assertEqual(invoice_items.count(), 3)

    def test_when_resource_limits_are_updated_invoice_items_are_updated(self):
        new_limits = {
            RAM_TYPE: 10 * 1024,
            CORES_TYPE: 20,
            STORAGE_TYPE: 30 * 1024,
        }
        with freeze_time("2017-01-01"):
            resource = self.create_resource(self.prices, self.limits)

        with freeze_time("2017-01-10"):
            self.update_resource_limits(resource, new_limits)

        invoice_items = invoices_models.InvoiceItem.objects.filter(resource=resource)
        self.assertEqual(invoice_items.count(), 3)

    def test_resource_with_zero_limits_is_not_invoiced(self):
        resource = self.create_resource(
            self.prices, {RAM_TYPE: 0, CORES_TYPE: 0, STORAGE_TYPE: 0}
        )
        self.assertFalse(
            invoices_models.InvoiceItem.objects.filter(resource=resource).exists()
        )

    def test_limit_raised_from_zero_is_invoiced_from_the_day_of_the_change(self):
        with freeze_time("2019-09-01"):
            resource = self.create_resource(self.prices, {**self.limits, CORES_TYPE: 0})

        with freeze_time("2019-09-15"):
            self.update_resource_limits(resource, {**self.limits, CORES_TYPE: 4})

        invoice_item = invoices_models.InvoiceItem.objects.get(
            resource=resource, details__offering_component_type=CORES_TYPE
        )
        self.assertEqual(invoice_item.start, parse_datetime("2019-09-15T00:00:00Z"))
        # 4 cores for the 16 days from the 15th to the 30th
        self.assertEqual(invoice_item.quantity, 64)
        self.assertEqual(invoice_item.unit_price, self.prices[CORES_TYPE])

    def test_limit_raised_from_zero_is_invoiced_like_any_other_raise(self):
        with freeze_time("2019-09-01"):
            from_zero = self.create_resource(
                self.prices, {**self.limits, CORES_TYPE: 0}
            )
            from_one = self.create_resource(self.prices, {**self.limits, CORES_TYPE: 1})

        with freeze_time("2019-09-15"):
            self.update_resource_limits(from_zero, {**self.limits, CORES_TYPE: 4})
            self.update_resource_limits(from_one, {**self.limits, CORES_TYPE: 5})

        def cores_quantity(resource):
            return invoices_models.InvoiceItem.objects.get(
                resource=resource, details__offering_component_type=CORES_TYPE
            ).quantity

        # The second resource differs only by one core held for all 30 days.
        self.assertEqual(cores_quantity(from_one) - cores_quantity(from_zero), 30)

    def test_limit_lowered_to_zero_and_raised_again_keeps_one_invoice_item(self):
        with freeze_time("2019-09-01"):
            resource = self.create_resource(self.prices, self.limits)

        with freeze_time("2019-09-10"):
            self.update_resource_limits(resource, {**self.limits, CORES_TYPE: 0})

        with freeze_time("2019-09-20"):
            self.update_resource_limits(resource, {**self.limits, CORES_TYPE: 4})

        invoice_item = invoices_models.InvoiceItem.objects.get(
            resource=resource, details__offering_component_type=CORES_TYPE
        )
        # 2 cores for 10 days, none for 9 days, 4 cores for 11 days
        self.assertEqual(invoice_item.quantity, 2 * 10 + 4 * 11)

    def test_when_resource_is_deleted_invoice_is_updated(self):
        resource = self.create_resource(self.prices, self.limits)
        with freeze_time("2019-09-18"):
            resource.set_state_terminating()
            resource.save()
            self.delete_resource(resource)
        invoice_item = invoices_models.InvoiceItem.objects.filter(
            resource=resource
        ).last()
        assert invoice_item is not None
        self.assertEqual(invoice_item.end.day, 18)

    def test_resource_limit_period_is_updated_when_resource_is_terminated(self):
        resource = self.create_resource(self.prices, self.limits)
        with freeze_time("2019-09-18"):
            resource.set_state_terminating()
            resource.save()
            resource.set_state_terminated()
            resource.save()
            invoice_item = invoices_models.InvoiceItem.objects.filter(
                resource=resource
            ).last()
            assert invoice_item is not None
            self.assertEqual(
                parse_datetime(
                    invoice_item.details["resource_limit_periods"][-1]["end"]
                ),
                timezone.now(),
            )
            self.assertEqual(
                invoice_item.quantity,
                24,  # From 2019-09-18 to 2019-09-10 => 8 days, 3 gb of storage per day
            )


class StorageModeInvoiceTest(BaseTenantInvoiceTest):
    def setUp(self):
        # Arrange
        super().setUp()
        fixture = OpenStackFixture()
        tenant = fixture.tenant
        offering_component = marketplace_models.OfferingComponent.objects.create(
            offering=self.offering,
            type="gigabytes_gpfs",
            billing_type=BillingTypes.LIMIT,
        )

        plan = self.create_plan(self.prices)
        marketplace_models.PlanComponent.objects.create(
            component=offering_component,
            plan=plan,
            price=10,
        )
        self.resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            plan=plan,
            limits=self.limits,
            state=ResourceStates.CREATING,
        )

        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.CREATE
        )
        self.resource.scope = tenant
        self.resource.save()
        tenant.set_quota_limit("vcpu", 6)
        tenant.set_quota_limit("ram", 10 * 1024)
        tenant.set_quota_usage("storage", 30 * 1024)
        tenant.set_quota_usage("gigabytes_gpfs", 100 * 1024)

    def test_when_storage_mode_is_switched_to_dynamic_limits_are_updated(self):
        # Act
        with freeze_time("2019-09-20"):
            self.offering.plugin_options["storage_mode"] = STORAGE_MODE_DYNAMIC
            self.offering.save()

        # Assert
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits.get("cores"), 6)
        self.assertEqual(self.resource.limits.get("ram"), 10 * 1024)
        self.assertEqual(self.resource.limits.get("storage"), None)
        self.assertEqual(self.resource.limits.get("gigabytes_gpfs"), 100 * 1024)

        invoice_item = invoices_models.InvoiceItem.objects.filter(
            resource=self.resource, details__offering_component_type="gigabytes_gpfs"
        ).get()
        last_period = invoice_item.details["resource_limit_periods"][-1]
        self.assertEqual(last_period["quantity"], 100 * 1024)

    def test_when_storage_mode_is_switched_to_fixed_limits_are_updated(self):
        # Act
        with freeze_time("2019-09-20"):
            self.offering.plugin_options["storage_mode"] = STORAGE_MODE_FIXED
            self.offering.save()

        # Assert
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits.get("cores"), 6)
        self.assertEqual(self.resource.limits.get("ram"), 10 * 1024)
        self.assertEqual(self.resource.limits.get("storage"), 30 * 1024)
        self.assertEqual(self.resource.limits.get("gigabytes_gpfs"), None)

        invoice_item = invoices_models.InvoiceItem.objects.filter(
            resource=self.resource
        ).last()
        assert invoice_item is not None
        last_period = invoice_item.details["resource_limit_periods"][-1]
        self.assertEqual(last_period["quantity"], 30)

    @mock.patch(
        "waldur_mastermind.marketplace_openstack.handlers.tasks.push_tenant_limits.delay"
    )
    def test_when_storage_mode_is_switched_limits_of_every_resource_are_pushed(
        self, mocked_delay
    ):
        other = marketplace_factories.ResourceFactory(
            offering=self.offering, state=ResourceStates.OK
        )
        other.scope = OpenStackFixture().tenant
        other.save()

        with self.captureOnCommitCallbacks(execute=True):
            self.offering.plugin_options["storage_mode"] = STORAGE_MODE_DYNAMIC
            self.offering.save()

        self.assertCountEqual(
            [call.args[0] for call in mocked_delay.call_args_list],
            [
                core_utils.serialize_instance(self.resource),
                core_utils.serialize_instance(other),
            ],
        )

    @mock.patch(
        "waldur_mastermind.marketplace_openstack.utils.import_limits_when_storage_mode_is_switched"
    )
    def test_when_storage_mode_is_not_switched_limits_are_not_updated(
        self, mocked_utils
    ):
        # Act
        with freeze_time("2019-09-20"):
            self.offering.plugin_options["FOO"] = "BAR"
            self.offering.save()

        # Assert
        self.assertEqual(mocked_utils.call_count, 0)
