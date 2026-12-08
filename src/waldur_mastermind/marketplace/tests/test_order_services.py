"""orders.services: what each way of making an order checks, and what the
callers that skip checks still get."""

import datetime
from unittest import mock

from django.utils import timezone
from rest_framework import serializers, status
from rest_framework import test as rf_test
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import resource_changes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.orders.services import (
    CheckedNewOrder,
    OrderActor,
    OrderCheckSkip,
)
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.services import NewOrderStage
from waldur_mastermind.marketplace.tests import factories

UNIQUE_NAME = {
    "order": ["name"],
    "options": {"name": {"type": "string", "label": "Name", "unique": True}},
}


class ServiceTestMixin:
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.robot = structure_factories.UserFactory()
        self.offering = factories.OfferingFactory(
            state=OfferingStates.ACTIVE,
            options=UNIQUE_NAME,
            customer=self.fixture.customer,
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def place(self, project=None, name="alpha", **kwargs):
        kwargs.setdefault("actor", OrderActor.system(self.robot))
        kwargs.setdefault("skip", OrderCheckSkip.DECIDED_ELSEWHERE)
        return orders_services.place_order(
            project=project or self.project,
            offering=self.offering,
            plan=self.plan,
            attributes={"name": name},
            end_date=None,
            **kwargs,
        )


class PlaceOrderTest(ServiceTestMixin, rf_test.APITestCase):
    def test_a_new_resource_is_created_with_its_order(self):
        order = self.place()

        self.assertIsNotNone(order.pk)
        self.assertEqual(order.type, OrderTypes.CREATE)
        self.assertEqual(order.created_by, self.robot)
        self.assertEqual(order.resource.name, "alpha")
        self.assertEqual(order.resource.plan, self.plan)
        self.assertIsNotNone(order.resource.pk)

    def test_a_unique_value_is_refused_whatever_is_skipped(self):
        self.place(
            project=structure_factories.ProjectFactory(customer=self.fixture.customer)
        )

        with self.assertRaises(serializers.ValidationError):
            self.place()

        self.assertEqual(
            models.Resource.objects.filter(project=self.project).count(), 0
        )

    def test_skipped_checks_are_skipped_one_by_one(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        self.place()

        with self.assertRaises(serializers.ValidationError):
            self.place(
                name="beta",
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.AVAILABILITY,
            )

    def test_a_check_that_reads_the_call_cannot_run_for_a_system_actor(self):
        with self.assertRaisesRegex(RuntimeError, "Skip it"):
            self.place(
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.OFFERING_ACCESS
            )

    def test_consumer_review_is_recorded_with_its_time(self):
        order = self.place(consumer_reviewed_by=self.robot)

        self.assertEqual(order.consumer_reviewed_by, self.robot)
        self.assertIsNotNone(order.consumer_reviewed_at)

    def test_an_order_placed_in_a_state_keeps_it(self):
        order = self.place(state=OrderStates.EXECUTING)

        self.assertEqual(order.state, OrderStates.EXECUTING)

    def test_an_order_on_a_resource_does_not_build_one(self):
        resource = self.place().resource
        resource.state = ResourceStates.OK
        resource.save()

        order = orders_services.place_order(
            project=self.project,
            offering=self.offering,
            resource=resource,
            actor=OrderActor.system(self.robot),
            type=OrderTypes.TERMINATE,
            skip=OrderCheckSkip.DECIDED_ELSEWHERE,
        )

        self.assertEqual(order.resource, resource)
        self.assertEqual(
            models.Resource.objects.filter(project=self.project).count(), 1
        )


class DraftNewOrderTest(ServiceTestMixin, rf_test.APITestCase):
    def draft(self, name="alpha", **kwargs):
        kwargs.setdefault("actor", OrderActor.system(self.robot))
        kwargs.setdefault("skip", OrderCheckSkip.DECIDED_ELSEWHERE)
        return resources_services.draft_new_resource_order(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            attributes={"name": name},
            end_date=None,
            **kwargs,
        )

    def test_the_order_place_order_would_place_is_built_unsaved(self):
        draft = self.draft()

        self.assertTrue(draft.accepted)
        self.assertEqual(
            draft.passed,
            (NewOrderStage.ORDER_FORM, NewOrderStage.RESOURCE, NewOrderStage.ORDER),
        )
        self.assertIsNone(draft.order.pk)
        self.assertIsNone(draft.order.resource.pk)
        self.assertEqual(draft.order.type, OrderTypes.CREATE)
        self.assertEqual(draft.order.resource.name, "alpha")
        self.assertIsNotNone(draft.order.cost)
        self.assertFalse(models.Order.objects.exists())
        self.assertFalse(models.Resource.objects.exists())

    def test_a_refused_order_form_stops_it_before_the_order_is_built(self):
        self.place(
            project=structure_factories.ProjectFactory(customer=self.fixture.customer)
        )

        draft = self.draft()

        self.assertEqual(draft.refused, NewOrderStage.ORDER_FORM)
        self.assertIsInstance(draft.error, serializers.ValidationError)
        self.assertEqual(draft.passed, ())
        self.assertIsNone(draft.order)

    def test_a_refused_order_is_still_priced(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        draft = self.draft(
            skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.AVAILABILITY
        )

        self.assertEqual(draft.refused, NewOrderStage.ORDER)
        self.assertEqual(
            draft.passed, (NewOrderStage.ORDER_FORM, NewOrderStage.RESOURCE)
        )
        self.assertIsNotNone(draft.order.cost)

    def test_quotas_are_checked_unless_skipped(self):
        with mock.patch.object(orders_services, "check_quotas") as check_quotas:
            draft = self.draft(
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.QUOTAS
            )

        check_quotas.assert_called_once_with(draft.order, mock.ANY)
        self.assertEqual(draft.passed[-1], NewOrderStage.QUOTAS)

    def test_an_order_form_checked_by_the_caller_is_not_checked_again(self):
        checked = CheckedNewOrder({"name": "checked"}, None)

        with mock.patch.object(orders_services, "check_new_order") as check:
            draft = self.draft(checked=checked)

        check.assert_not_called()
        self.assertEqual(draft.passed[0], NewOrderStage.RESOURCE)
        self.assertEqual(draft.order.attributes, {"name": "checked"})

    def test_a_previewed_order_is_marked_as_such(self):
        skipped = []

        self.assertTrue(
            orders_utils.order_is_previewed(
                self.draft(preview_skipped_checks=skipped).order
            )
        )
        self.assertFalse(orders_utils.order_is_previewed(self.draft().order))


class GrantedLimitOrderTest(ServiceTestMixin, rf_test.APITestCase):
    def setUp(self):
        super().setUp()
        self.resource = factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.OK,
        )

    def test_a_granted_order_is_placed_for_a_system_actor(self):
        order = resource_changes.create_limit_update_order(
            self.resource, {}, OrderActor.system(self.robot)
        )

        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(order.attributes, {"old_limits": self.resource.limits})

    def test_a_granted_order_still_needs_the_organization_to_take_it(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        with self.assertRaises(serializers.ValidationError):
            resource_changes.create_limit_update_order(
                self.resource, {}, OrderActor.system(self.robot)
            )


class RecordedOrderTest(ServiceTestMixin, rf_test.APITestCase):
    def setUp(self):
        super().setUp()
        self.resource = factories.ResourceFactory(
            project=self.project, offering=self.offering, state=ResourceStates.OK
        )

    def record(self, **kwargs):
        return orders_services.record_executed_order(
            project=self.project,
            offering=self.offering,
            resource=self.resource,
            created_by=self.robot,
            **kwargs,
        )

    def test_a_record_is_done_and_not_priced(self):
        order = self.record()

        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.cost, models.Order._meta.get_field("cost").get_default())

    def test_a_record_is_saved_even_where_placing_would_be_refused(self):
        # Blocked organization and a value another order already holds.
        self.place(
            project=structure_factories.ProjectFactory(customer=self.fixture.customer),
            name="taken",
        )
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        order = self.record(attributes={"name": "taken"})

        self.assertEqual(order.attributes, {"name": "taken"})

    def test_a_mirror_keeps_the_remote_state_and_time(self):
        created = timezone.now() - datetime.timedelta(days=3)

        order = self.record(
            state=OrderStates.PENDING_PROVIDER, created=created, backend_id="remote"
        )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
        self.assertEqual(order.created, created)
        self.assertEqual(order.backend_id, "remote")


class OrderPreviewTest(ServiceTestMixin, rf_test.APITestCase):
    def test_a_preview_is_never_saved(self):
        order = orders_services.order_preview(
            project=self.project, offering=self.offering, created_by=self.robot
        )

        self.assertIsNone(order.pk)
        self.assertEqual(order.type, OrderTypes.CREATE)


class OrderApiErrorTest(ServiceTestMixin, rf_test.APITestCase):
    """The order API answers a refusal when and as it always has: what the
    order's form and project break while the request is validated, field by
    field; what the organization, offering and resource refuse when the order
    is placed."""

    def setUp(self):
        super().setUp()
        self.offering.shared = True
        self.offering.save()
        self.client.force_authenticate(self.fixture.staff)

    def create_order(self, **payload):
        return self.client.post(
            factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(self.project),
                "offering": factories.OfferingFactory.get_public_url(self.offering),
                "attributes": {"name": "alpha"},
                **payload,
            },
            format="json",
        )

    def test_a_form_refusal_is_answered_by_field(self):
        response = self.create_order()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("plan", response.data)

    def test_a_placement_refusal_is_answered_as_a_list(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        response = self.create_order(
            plan=factories.PlanFactory.get_public_url(self.plan)
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIsInstance(response.data, list)


class QuotaCheckContextTest(ServiceTestMixin, rf_test.APITestCase):
    def test_the_offering_serializer_sees_the_view_the_order_came_through(self):
        seen = []

        class RecordingSerializer(serializers.Serializer):
            def __init__(self, *args, **kwargs):
                seen.append(kwargs.get("context"))
                super().__init__(*args, **kwargs)

            def create(self, validated_data):
                return object()

        class Processor(CreateResourceProcessor):
            def get_serializer_class(self):
                return RecordingSerializer

            def get_post_data(self):
                return {}

        view = object()
        request = Request(APIRequestFactory().post("/"), parser_context={"view": view})
        request.user = self.fixture.staff
        self.offering.scope = self.fixture.customer
        order = orders_services.order_preview(
            project=self.project, offering=self.offering
        )

        with mock.patch.object(
            orders_services.plugins.manager, "get_processor", return_value=Processor
        ):
            orders_services.check_quotas(order, OrderActor.from_request(request))

        self.assertIs(seen[0]["view"], view)
