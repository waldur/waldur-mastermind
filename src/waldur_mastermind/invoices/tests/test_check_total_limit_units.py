from io import StringIO

from django.core.management import call_command
from freezegun import freeze_time
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import fixtures
from waldur_mastermind.marketplace.tests.factories import ResourceFactory


@freeze_time("2020-11-01")
class CheckTotalLimitUnitsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.offering.type = OPENSTACK_TENANT_OFFERING
        self.fixture.offering.save()
        self.component = self.fixture.offering_component
        self.component.type = "storage"
        self.component.billing_type = BillingTypes.LIMIT
        self.component.limit_period = LimitPeriods.TOTAL
        self.component.save()

    def _resource(self, limit):
        resource = ResourceFactory(
            offering=self.fixture.offering,
            plan=self.fixture.plan,
            project=self.fixture.project,
            limits={"storage": limit},
        )
        resource.set_state_ok()
        resource.save()
        return resource

    def _items(self, resource):
        return invoices_models.InvoiceItem.objects.filter(
            resource=resource, details__offering_component_type="storage"
        )

    def _run(self):
        out = StringIO()
        call_command("check_total_limit_units", stdout=out)
        return out.getvalue()

    def _raw_billed(self):
        resource = self._resource(10240)
        first = self._items(resource).get()
        # What a raise to 20480 MB used to bill: the raw limit minus the
        # converted first charge.
        invoices_models.InvoiceItem.objects.create(
            invoice=first.invoice,
            resource=resource,
            project=first.project,
            plan_component=first.plan_component,
            unit_price=first.unit_price,
            unit=invoices_models.InvoiceItem.Units.QUANTITY,
            quantity=20470,
            start=first.start,
            end=first.end,
            details={"offering_component_type": "storage"},
        )
        resource.limits["storage"] = 20480
        type(resource).objects.filter(pk=resource.pk).update(limits=resource.limits)
        return resource

    def test_resource_billed_on_raw_limit_is_reported(self):
        resource = self._raw_billed()

        output = self._run()

        self.assertIn(
            f"{resource.uuid.hex} {resource.project.customer.name} / {resource.name} "
            "(OK) storage: limit 20480 (bills as 20), billed 20480, excess 20460, "
            "next limit change credits 20460 [raw limit billed]",
            output,
        )
        self.assertIn(" +20470", output)
        self.assertIn(
            "1 live resource component(s) billed on the raw limit; "
            "their resource's next limit change credits the excess.",
            output,
        )
        self.assertIn(
            "0 resource component(s) billed off their converted limit "
            "for another reason.",
            output,
        )

    def test_mismatch_not_matching_raw_limit_is_marked_for_manual_check(self):
        resource = self._resource(10240)
        # The raise was not billed, e.g. it was made while the resource was
        # not OK.
        resource.limits["storage"] = 20480
        type(resource).objects.filter(pk=resource.pk).update(limits=resource.limits)

        output = self._run()

        self.assertIn(
            "billed 10, excess -10 [other cause, check by hand]",
            output,
        )
        self.assertIn(
            "0 live resource component(s) billed on the raw limit; "
            "their resource's next limit change credits the excess.",
            output,
        )

    def test_terminated_resource_is_marked_for_a_refund_by_hand(self):
        # Its limits never change again, so billing never credits it.
        resource = self._raw_billed()
        type(resource).objects.filter(pk=resource.pk).update(
            state=ResourceStates.TERMINATED
        )

        output = self._run()

        self.assertIn(
            "(Terminated) storage: limit 20480 (bills as 20), billed 20480, "
            "excess 20460, never credited: refund 20460 by hand "
            "[raw limit billed, terminated: refund by hand]",
            output,
        )
        self.assertIn("0 live resource component(s) billed on the raw limit; ", output)
        self.assertIn(
            "1 terminated resource component(s) billed on the raw limit; "
            "never credited automatically, refund by hand.",
            output,
        )

    def test_resource_not_ok_is_credited_once_it_is_ok_again(self):
        resource = self._raw_billed()
        type(resource).objects.filter(pk=resource.pk).update(state=ResourceStates.ERRED)

        self.assertIn(
            "first limit change once OK credits 20460 [raw limit billed]",
            self._run(),
        )

    def test_correctly_billed_resource_is_not_reported(self):
        resource = self._resource(10240)
        resource.limits["storage"] = 20480
        resource.save()

        output = self._run()

        self.assertNotIn(resource.uuid.hex, output)
        self.assertIn("No TOTAL-period limit billed off its converted limit.", output)

    def test_offering_without_conversion_is_not_checked(self):
        self.fixture.offering.type = "Marketplace.Basic"
        self.fixture.offering.save()
        resource = self._resource(10)
        self._items(resource).update(quantity=99)

        self.assertNotIn(resource.uuid.hex, self._run())
