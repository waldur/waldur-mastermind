"""A resource is billed from the moment it goes into service to the moment it
ends, whichever way its state gets there, and its plan period agrees.

A fixed monthly component, created on 2026-11-10 and terminated on
2026-11-15: the paths the issue's probe found billed wrong (#1478).
"""

import datetime
from unittest import mock

from freezegun import freeze_time
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories

S = ResourceStates
CREATED = "2026-11-10 12:00"
TERMINATED = "2026-11-15 12:00"
MONTH_END = datetime.date(2026, 11, 30)


class LifecycleBillingTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        factories.PlanComponentFactory(
            plan=self.plan,
            component=factories.OfferingComponentFactory(
                offering=self.offering, billing_type=BillingTypes.FIXED, type="seat"
            ),
            price=30,
        )
        with freeze_time(CREATED):
            self.resource = factories.ResourceFactory(
                offering=self.offering, plan=self.plan, state=S.CREATING
            )

    def move(self, at, *states):
        with freeze_time(at):
            for state in states:
                # As marketplace_remote does: the state is assigned, not
                # transitioned.
                self.resource.state = state
                self.resource.save()

    def items(self):
        return list(invoices_models.InvoiceItem.objects.filter(resource=self.resource))

    def periods(self):
        return list(models.ResourcePlanPeriod.objects.filter(resource=self.resource))

    def assert_billed(self, end):
        (item,) = self.items()
        self.assertEqual(item.start.date(), datetime.date(2026, 11, 10))
        self.assertEqual(item.end.date(), end)
        (period,) = self.periods()
        self.assertEqual(period.start.date(), datetime.date(2026, 11, 10))
        self.assertEqual(
            period.end and period.end.date(),
            None if end == MONTH_END else end,
        )

    def test_created(self):
        self.move(CREATED, S.OK)
        self.assert_billed(MONTH_END)

    def test_created_after_an_error(self):
        self.move(CREATED, S.ERRED, S.OK)
        self.assert_billed(MONTH_END)

    def test_terminated_through_terminating(self):
        self.move(CREATED, S.OK)
        self.move(TERMINATED, S.TERMINATING, S.TERMINATED)
        self.assert_billed(datetime.date(2026, 11, 15))

    def test_terminated_at_once(self):
        self.move(CREATED, S.OK)
        self.move(TERMINATED, S.TERMINATED)
        self.assert_billed(datetime.date(2026, 11, 15))

    def test_terminated_after_an_error(self):
        self.move(CREATED, S.OK)
        self.move(TERMINATED, S.ERRED, S.TERMINATED)
        self.assert_billed(datetime.date(2026, 11, 15))

    def test_a_resource_in_service_is_not_billed_again(self):
        self.move(CREATED, S.OK)
        self.move(TERMINATED, S.UPDATING, S.OK)
        self.move(TERMINATED, S.ERRED, S.OK)
        self.move(TERMINATED, S.OK)

        self.assert_billed(MONTH_END)

    def test_a_resource_billed_without_a_plan_period_is_not_billed_again(self):
        # Imported in service: no plan period, the monthly invoice bills it.
        with freeze_time(CREATED):
            imported = factories.ResourceFactory(
                offering=self.offering, plan=self.plan, state=S.OK
            )
            MarketplaceBillingService._register(imported)

        with freeze_time(TERMINATED):
            imported.state = S.ERRED
            imported.save()
            imported.state = S.OK
            imported.save()

        self.assertEqual(
            invoices_models.InvoiceItem.objects.filter(resource=imported).count(), 1
        )
        # Its missing plan period is opened as it goes back into service.
        self.assertTrue(imported.has_open_plan_period())

    def test_a_retried_terminate_order_does_not_end_it_again(self):
        self.move(CREATED, S.OK)
        with freeze_time("2026-11-14"):
            # The order the resource ended by, run again later.
            factories.OrderFactory(
                resource=self.resource,
                offering=self.offering,
                project=self.resource.project,
                type=OrderTypes.TERMINATE,
                state=OrderStates.DONE,
            )
        self.move(TERMINATED, S.TERMINATING, S.TERMINATED)

        self.move("2026-11-20", S.TERMINATING, S.TERMINATED)

        self.assert_billed(datetime.date(2026, 11, 15))

    def test_a_failed_restore_does_not_end_it_again(self):
        self.move(CREATED, S.OK)
        self.move(TERMINATED, S.TERMINATING, S.TERMINATED)
        with freeze_time("2026-11-20"):
            factories.OrderFactory(
                resource=self.resource,
                offering=self.offering,
                project=self.resource.project,
                type=OrderTypes.RESTORE,
                state=OrderStates.EXECUTING,
            )

        self.move("2026-11-20", S.CREATING, S.TERMINATED)

        self.assert_billed(datetime.date(2026, 11, 15))

    def test_the_state_change_rolls_back_when_billing_fails(self):
        self.move(CREATED, S.OK)

        with mock.patch.object(
            MarketplaceBillingService,
            "handle_resource_termination",
            side_effect=RuntimeError("billing is down"),
        ):
            # No transaction of the test's own: the save's must undo it.
            with self.assertRaises(RuntimeError):
                self.move(TERMINATED, S.TERMINATED)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, S.OK)
        self.assertIsNone(self.resource.terminated_at)
        self.assert_billed(MONTH_END)

    def test_a_limits_change_is_billed_from_the_limits_it_replaced(self):
        self.move(CREATED, S.OK)
        replaced = dict(self.resource.limits)

        with mock.patch.object(
            MarketplaceBillingService, "handle_limits_change"
        ) as handle:
            with freeze_time(TERMINATED):
                self.resource.limits = {"seat": 2}
                self.resource.save()

        handle.assert_called_once_with(self.resource, old_limits=replaced)
