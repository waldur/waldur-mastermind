from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures
from waldur_mastermind.booking import models as booking_models
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BOOKING_OFFERING,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


class OrderProcessedTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.ProjectFixture()
        self.offering = marketplace_factories.OfferingFactory(type=BOOKING_OFFERING)

    def test_resource_is_created_when_order_is_processed(self):
        order = marketplace_factories.OrderFactory(
            offering=self.offering,
            attributes={
                "name": "item_name",
                "description": "Description",
                "schedules": [
                    {
                        "start": "2021-02-05T10:00:00.000000+00:00",
                        "end": "2021-02-05T15:00:00.000000+00:00",
                    }
                ],
            },
            state=OrderStates.EXECUTING,
        )

        orders_utils.process_order(order, self.fixture.staff)

        self.assertEqual(order.resource.state, ResourceStates.CREATING)

    def test_resource_is_terminated_when_order_is_processed(self):
        resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            state=ResourceStates.OK,
        )

        order = marketplace_factories.OrderFactory(
            offering=self.offering,
            type=OrderTypes.TERMINATE,
            resource=resource,
            state=OrderStates.EXECUTING,
        )

        orders_utils.process_order(order, self.fixture.staff)

        resource.refresh_from_db()
        self.assertEqual(ResourceStates.TERMINATED, resource.state)


@freeze_time("2018-12-01")
class OrderCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.user = self.fixture.admin
        self.offering = marketplace_factories.OfferingFactory(
            type=BOOKING_OFFERING,
            attributes={
                "schedules": [
                    {
                        "start": "2018-11-01T00:00:00.000000Z",
                        "end": "2018-11-01T23:59:59.000000Z",
                    },
                    {
                        "start": "2019-01-01T00:00:00.000000Z",
                        "end": "2019-01-01T23:59:59.000000Z",
                    },
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                    {
                        "start": "2019-01-03T00:00:00.000000Z",
                        "end": "2019-01-03T23:59:59.000000Z",
                    },
                ]
            },
            state=OfferingStates.ACTIVE,
        )

        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.ADMIN.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.MEMBER.add_permission(PermissionEnum.CREATE_ORDER)

    def test_create_order_if_schedule_is_valid(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            marketplace_models.Order.objects.filter(created_by=self.user).exists()
        )

    def test_do_not_create_order_if_schedule_is_not_valid_for_selected_offering(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-05T00:00:00.000000Z",
                        "end": "2019-01-05T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["Time period from {} to {} is not available for selected offering."]'.format(
                "2019-01-05T00:00:00.000000Z", "2019-01-05T23:59:59.000000Z"
            ),
        )

    def test_do_not_create_order_if_schedule_is_empty(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {"schedules": []},
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(str(response.content, "utf-8"), '["Schedules are required."]')

    def test_do_not_create_order_if_schedule_item_has_not_got_key_start(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {"end": "2019-01-05T23:59:59.000000Z"},
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            "[\"Key 'start' or 'end' does not exist in schedules item.\"]",
        )

    def test_do_not_create_order_if_end_is_none(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {"start": "2019-01-05T23:59:59.000000Z", "end": None},
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            "[\"Value 'start' or 'end' does not exist in schedules item.\"]",
        )

    def test_do_not_create_order_if_schedule_item_does_not_match_format(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-05T00:00:00",
                        "end": "2019-01-05T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["The value 2019-01-05T00:00:00 does not match the format."]',
        )

    def test_do_not_create_order_if_schedule_item_is_not_a_date(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {"start": "tomorrow", "end": "2019-01-05T23:59:59.000000Z"},
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["The value tomorrow does not match the format."]',
        )

    def test_do_not_create_order_if_schedules_are_not_valid(self):
        resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            state=ResourceStates.OK,
            attributes={
                "schedules": [
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                ]
            },
        )

        self.slot_1 = booking_models.BookingSlot.objects.create(
            resource=resource,
            start=resource.attributes["schedules"][0]["start"],
            end=resource.attributes["schedules"][0]["end"],
        )

        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["Time period from {} to {} is not available."]'.format(
                "2019-01-02T00:00:00.000000Z", "2019-01-02T23:59:59.000000Z"
            ),
        )

    def test_do_not_create_order_if_busy_slot_covers_period(self):
        booking_models.BusySlot.objects.create(
            offering=self.offering,
            start="2019-01-02T00:00:00.000000Z",
            end="2019-01-02T23:59:59.000000Z",
            backend_id="busy",
        )

        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["Time period from {} to {} is not available."]'.format(
                "2019-01-02T00:00:00.000000Z", "2019-01-02T23:59:59.000000Z"
            ),
        )

    def test_past_slots_are_not_available(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2018-11-01T00:00:00.000000Z",
                        "end": "2018-11-01T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.content, "utf-8"),
            '["Past slots are not available for selection."]',
        )

    def test_do_not_create_order_if_other_booking_request_exists(self):
        add_payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "attributes": {
                "schedules": [
                    {
                        "start": "2019-01-02T00:00:00.000000Z",
                        "end": "2019-01-02T23:59:59.000000Z",
                    },
                ]
            },
        }
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            marketplace_models.Order.objects.filter(created_by=self.user).exists()
        )

        # We try to create another order.
        response = self.create_order(
            self.user, offering=self.offering, add_payload=add_payload
        )
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertEqual(
            str(response.content, "utf-8"),
            '["Time period from {} to {} is not available. Other booking request exists."]'.format(
                "2019-01-02T00:00:00.000000Z", "2019-01-02T23:59:59.000000Z"
            ),
        )

    def create_order(self, user, offering=None, add_payload=None):
        if offering is None:
            offering = marketplace_factories.OfferingFactory(
                state=OfferingStates.ACTIVE
            )

        self.client.force_authenticate(user)
        url = marketplace_factories.OrderFactory.get_list_url()
        payload = {
            "project": structure_factories.ProjectFactory.get_url(self.project),
            "offering": marketplace_factories.OfferingFactory.get_public_url(offering),
            "attributes": {},
        }

        if add_payload:
            payload.update(add_payload)

        if "plan" not in payload:
            plan = offering.plans.filter(archived=False).first()
            if plan:
                payload["plan"] = marketplace_factories.PlanFactory.get_public_url(plan)
            else:
                plan = marketplace_factories.PlanFactory(offering=offering)
                payload["plan"] = marketplace_factories.PlanFactory.get_public_url(plan)

        return self.client.post(url, payload)
