"""A remote resource the pull finds terminated stops being billed then, even
though its state is assigned without passing through TERMINATING (#1478)."""

import datetime
from unittest import mock

from freezegun import freeze_time
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import (
    REMOTE_OFFERING,
    BillingTypes,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_remote import tasks


class PulledTerminationBillingTest(test.APITestCase):
    def setUp(self):
        offering = factories.OfferingFactory(
            type=REMOTE_OFFERING, state=OfferingStates.ACTIVE
        )
        plan = factories.PlanFactory(offering=offering)
        factories.PlanComponentFactory(
            plan=plan,
            component=factories.OfferingComponentFactory(
                offering=offering, billing_type=BillingTypes.FIXED, type="seat"
            ),
            price=30,
        )
        with freeze_time("2026-11-10 12:00"):
            self.resource = factories.ResourceFactory(
                offering=offering,
                plan=plan,
                state=ResourceStates.CREATING,
                backend_id="remote-uuid",
                effective_id="remote-backend",
            )
            self.resource.state = ResourceStates.OK
            self.resource.save()

    def pull(self, state):
        remote = mock.Mock(backend_id="remote-backend")
        remote.to_dict.return_value = {}
        remote.state.value = dict(ResourceStates.CHOICES)[state]
        with (
            mock.patch.object(tasks, "get_client_for_offering"),
            mock.patch.object(tasks.utils, "import_resource_orders"),
            mock.patch(
                "waldur_api_client.api.marketplace_resources."
                "marketplace_resources_retrieve.sync",
                return_value=remote,
            ),
        ):
            tasks.ResourcePullTask().pull(self.resource)

    def test_a_pulled_termination_ends_the_invoice_item(self):
        with freeze_time("2026-11-15 12:00"):
            self.pull(ResourceStates.TERMINATED)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)
        (item,) = invoices_models.InvoiceItem.objects.filter(resource=self.resource)
        self.assertEqual(item.end.date(), datetime.date(2026, 11, 15))
