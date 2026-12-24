"""orders.services: what each way of making an order checks, and what the
callers that skip checks still get."""

import datetime
from typing import Any, cast
from unittest import mock

from django.utils import timezone
from rest_framework import serializers, status
from rest_framework import test as rf_test
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models, plugins
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import order_checks, resource_changes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.orders.services import (
    CheckedNewOrder,
    OrderActor,
    OrderCheckSkip,
    OrderStage,
    placement,
)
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


class PreviewNewOrderTest(ServiceTestMixin, rf_test.APITestCase):
    def draft(self, name="alpha", **kwargs):
        kwargs.setdefault("actor", OrderActor.system(self.robot))
        kwargs.setdefault("skip", OrderCheckSkip.DECIDED_ELSEWHERE)
        return orders_services.preview_new_order(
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
            (OrderStage.ORDER_FORM, OrderStage.RESOURCE, OrderStage.ORDER),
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

        self.assertEqual(draft.refused, OrderStage.ORDER_FORM)
        self.assertIsInstance(draft.error, serializers.ValidationError)
        self.assertEqual(draft.passed, ())
        self.assertIsNone(draft.order)

    def test_a_refused_order_is_still_priced(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()

        draft = self.draft(
            skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.AVAILABILITY
        )

        self.assertEqual(draft.refused, OrderStage.ORDER)
        self.assertEqual(draft.passed, (OrderStage.ORDER_FORM, OrderStage.RESOURCE))
        self.assertIsNotNone(draft.order.cost)

    def test_quotas_are_checked_unless_skipped(self):
        with mock.patch.object(order_checks, "check_quotas") as check_quotas:
            draft = self.draft(
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.QUOTAS
            )

        check_quotas.assert_called_once_with(draft.order, mock.ANY, preview=mock.ANY)
        self.assertEqual(draft.passed[-1], OrderStage.QUOTAS)

    def test_an_order_form_checked_by_the_caller_is_not_checked_again(self):
        checked = CheckedNewOrder({"name": "checked"}, None)

        with mock.patch.object(order_checks, "clean_new_order") as check:
            draft = self.draft(checked=checked)

        check.assert_not_called()
        self.assertEqual(draft.passed[0], OrderStage.RESOURCE)
        self.assertEqual(draft.order.attributes, {"name": "checked"})

    def caller(self):
        CloudCheckProcessor.called_cloud = False
        request = Request(APIRequestFactory().post("/"))
        request.user = self.fixture.staff
        return OrderActor.from_request(request)

    def test_the_checks_a_preview_leaves_out_are_named(self):
        with mock.patch.object(
            orders_utils, "get_order_processor", return_value=CloudCheckProcessor
        ):
            draft = self.draft(
                actor=self.caller(),
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.OFFERING_TYPE,
            )

        self.assertTrue(draft.accepted, draft.error)
        self.assertEqual(draft.skipped_checks, ("the live cloud check",))
        self.assertFalse(CloudCheckProcessor.called_cloud)

    def test_an_order_drafted_without_a_preview_runs_every_check(self):
        resource = factories.ResourceFactory(
            project=self.project, offering=self.offering, state=ResourceStates.OK
        )
        with mock.patch.object(
            orders_utils, "get_order_processor", return_value=CloudCheckProcessor
        ):
            orders_services.draft_order(
                resource=resource,
                actor=self.caller(),
                type=OrderTypes.TERMINATE,
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.OFFERING_TYPE,
            )

        self.assertTrue(CloudCheckProcessor.called_cloud)


class CloudCheckProcessor(CreateResourceProcessor):
    """A processor whose validation would call the provider's cloud."""

    called_cloud = False

    def validate_order(self, request):
        if self.skip_in_preview("the live cloud check"):
            return
        type(self).called_cloud = True


# The stages, and the steps only placing takes, in the order they are called.
STAGES = ("clean_new_order", "build_new_resource", "run_order_checks", "check_quotas")
PLACING_ONLY = ("lock_offering_for_unique_options", "lock_release")


class OneSequenceOfStagesTest(ServiceTestMixin, rf_test.APITestCase):
    """place_order, draft_order and preview_new_order run the same stages."""

    def calls(self, run):
        calls = []

        def recording(target, name):
            original = getattr(target, name)

            def record(*args, **kwargs):
                calls.append(name)
                return original(*args, **kwargs)

            return mock.patch.object(target, name, side_effect=record)

        patches = [
            recording(order_checks if hasattr(order_checks, name) else placement, name)
            for name in STAGES
        ]
        patches += [
            recording(placement.orders_unique_options, PLACING_ONLY[0]),
            recording(placement.catalog_releases, PLACING_ONLY[1]),
        ]
        for patch in patches:
            patch.start()
        try:
            run()
        finally:
            for patch in patches:
                patch.stop()
        return calls

    def arguments(self, name="alpha"):
        return {
            "project": self.project,
            "offering": self.offering,
            "plan": self.plan,
            "attributes": {"name": name},
            "end_date": None,
            "actor": OrderActor.system(self.robot),
            "skip": OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.QUOTAS,
        }

    def test_placing_and_previewing_a_new_resource_run_the_same_stages(self):
        previewed = self.calls(
            lambda: orders_services.preview_new_order(**self.arguments("beta"))
        )
        placed = self.calls(lambda: orders_services.place_order(**self.arguments()))

        self.assertEqual(previewed, list(STAGES))
        self.assertEqual([c for c in placed if c not in PLACING_ONLY], list(STAGES))
        self.assertEqual(
            placed,
            ["clean_new_order", *PLACING_ONLY, *STAGES[1:]],
        )

    def test_placing_and_drafting_on_a_resource_run_the_same_stages(self):
        resource = orders_services.place_order(**self.arguments()).resource
        resource.state = ResourceStates.OK
        resource.save()
        on_resource: dict[str, Any] = {
            "resource": resource,
            "actor": OrderActor.system(self.robot),
            "type": OrderTypes.TERMINATE,
            "skip": OrderCheckSkip.DECIDED_ELSEWHERE,
        }

        drafted = self.calls(lambda: orders_services.draft_order(**on_resource))
        placed = self.calls(
            lambda: orders_services.place_order(
                project=self.project, offering=self.offering, **on_resource
            )
        )

        self.assertEqual(drafted, ["run_order_checks"])
        self.assertEqual(placed, drafted)

    def test_a_draft_raises_what_placing_would(self):
        self.fixture.customer.blocked = True
        self.fixture.customer.save()
        resource = factories.ResourceFactory(
            project=self.project, offering=self.offering, state=ResourceStates.OK
        )

        with self.assertRaises(serializers.ValidationError):
            orders_services.draft_order(
                resource=resource,
                actor=OrderActor.system(self.robot),
                type=OrderTypes.TERMINATE,
                skip=OrderCheckSkip.DECIDED_ELSEWHERE & ~OrderCheckSkip.AVAILABILITY,
            )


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
        self.assertEqual(
            order.cost, cast(Any, models.Order._meta.get_field("cost")).get_default()
        )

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
            plugins.manager, "get_processor", return_value=Processor
        ):
            order_checks.check_quotas(order, OrderActor.from_request(request))

        self.assertIs(seen[0]["view"], view)
