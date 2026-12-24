"""Direct tests of ``marketplace.resources.services``."""

import datetime
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import exceptions, test
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from waldur_core.core import events as domain_events
from waldur_core.core.enums import CoreStates, ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.tests.concurrency import capture_row_locks, stale_instance
from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.user_actions.models import UserAction
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders.services import OrderActor
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import option_secrets, services
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories, fixtures


def actor_for(user) -> OrderActor:
    """An order actor carrying a request, as a view would pass it."""
    django_request = APIRequestFactory().post("/")
    force_authenticate(django_request, user=user)
    return OrderActor.from_request(Request(django_request))


def stale_copy(change_request, state):
    """``change_request`` as a view loaded it, after the database moved on."""
    return stale_instance(change_request, state=state)


class LimitChangeRequestServicesTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.limits = {"storage": 100}
        self.resource.save()
        self.offering = self.resource.offering
        self.offering.shared = True
        self.offering.plugin_options = {
            **self.offering.plugin_options,
            "enable_resource_limit_change_requests": True,
        }
        self.offering.save()
        factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        self.approver = self.fixture.staff

    def pending(self, limits=None, created_by=None):
        return factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=created_by or self.fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits=limits or {"storage": 500},
        )

    def update_orders(self):
        return models.Order.objects.filter(
            resource=self.resource, type=OrderTypes.UPDATE
        )

    def approve(self, change_request, approver=None, **kwargs):
        return services.approve_limit_change_request(
            change_request=change_request,
            actor=actor_for(approver or self.approver),
            **kwargs,
        )

    def test_approve_places_an_update_order_and_records_the_review(self):
        change_request = self.pending()

        order = self.approve(change_request, comment="Granted")

        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(order.resource, self.resource)
        self.assertEqual(order.limits["storage"], 500)
        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.APPROVED)
        self.assertEqual(change_request.reviewed_by, self.approver)
        self.assertEqual(change_request.review_comment, "Granted")

    def test_approving_a_withdrawn_request_places_no_order(self):
        change_request = stale_copy(self.pending(), ReviewStates.CANCELED)

        with self.assertRaises(IncorrectStateException):
            self.approve(change_request)

        self.assertFalse(self.update_orders().exists())
        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.CANCELED)

    def test_second_approval_on_an_updating_resource_is_refused(self):
        first = self.pending()
        second = self.pending({"storage": 700}, created_by=self.fixture.admin)
        # Loaded, as a second view would, before the first approval moves the
        # resource on.
        second = models.ResourceLimitChangeRequest.objects.select_related(
            "resource"
        ).get(pk=second.pk)
        self.approve(first)

        with self.assertRaisesMessage(
            exceptions.ValidationError, "Resource is not in OK state."
        ):
            self.approve(second)

        self.assertEqual(self.update_orders().count(), 1)
        second.refresh_from_db()
        self.assertEqual(second.state, ReviewStates.PENDING)

    def test_only_an_exempt_approver_lowers_an_increase_only_limit(self):
        self.offering.components.filter(type="storage").update(limit_increase_only=True)
        change_request = self.pending({"storage": 50})

        # The consumer's owner is bound by the rule.
        with self.assertRaises(exceptions.ValidationError):
            self.approve(change_request, approver=self.fixture.owner)
        self.assertFalse(self.update_orders().exists())

        # Staff are exempt.
        order = self.approve(change_request)
        self.assertEqual(order.limits["storage"], 50)

    def test_exemption_is_decided_on_the_plan_read_under_the_lock(self):
        change_request = models.ResourceLimitChangeRequest.objects.select_related(
            "resource"
        ).get(pk=self.pending().pk)
        # Which components may only grow follows the plan. The resource
        # switched plans after the view loaded the request.
        new_plan = factories.PlanFactory(offering=self.offering)
        models.Resource.objects.filter(pk=self.resource.pk).update(plan=new_plan)

        with mock.patch.object(
            orders_permissions,
            "may_lower_increase_only_limits",
            wraps=orders_permissions.may_lower_increase_only_limits,
        ) as decided:
            self.approve(change_request)

        checked_resource = decided.call_args.args[1]
        self.assertEqual(checked_resource.plan_id, new_plan.id)

    def test_approve_locks_the_resource_before_the_request(self):
        change_request = self.pending()

        with capture_row_locks() as locks:
            self.approve(change_request)

        locks.assert_order(
            [models.Resource, models.ResourceLimitChangeRequest], prefix=True
        )

    def test_reject_records_the_review(self):
        change_request = self.pending()

        services.reject_limit_change_request(
            change_request=change_request, user=self.approver, comment="No"
        )

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.REJECTED)
        self.assertEqual(change_request.reviewed_by, self.approver)
        self.assertEqual(change_request.review_comment, "No")

    def test_rejecting_an_approved_request_is_refused(self):
        change_request = stale_copy(self.pending(), ReviewStates.APPROVED)

        with self.assertRaises(IncorrectStateException):
            services.reject_limit_change_request(
                change_request=change_request, user=self.approver
            )

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.APPROVED)

    def test_cancel_withdraws_the_request(self):
        change_request = self.pending()

        services.cancel_limit_change_request(change_request=change_request)

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.CANCELED)

    def test_withdrawing_an_approved_request_is_refused(self):
        change_request = stale_copy(self.pending(), ReviewStates.APPROVED)

        with self.assertRaises(IncorrectStateException):
            services.cancel_limit_change_request(change_request=change_request)

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.APPROVED)


class EndDateChangeRequestServicesTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.offering.type = BASIC_OFFERING
        self.offering.plugin_options = {
            "enable_resource_end_date_change_requests": True
        }
        self.offering.save()
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.fixture.plan,
            project=self.fixture.project,
            state=ResourceStates.OK,
            end_date=timezone.now().date() + timedelta(days=30),
        )
        self.requested_end_date = timezone.now().date() + timedelta(days=120)
        self.approver = self.fixture.owner

    def pending(self):
        return models.ResourceEndDateChangeRequest.objects.create(
            resource=self.resource,
            requested_end_date=self.requested_end_date,
            created_by=self.fixture.member,
            state=ReviewStates.PENDING,
        )

    def test_approve_writes_the_date_and_records_the_review(self):
        change_request = self.pending()

        services.approve_end_date_change_request(
            change_request=change_request, user=self.approver, comment="Fine"
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, self.requested_end_date)
        self.assertEqual(self.resource.end_date_requested_by, self.approver)
        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.APPROVED)
        self.assertEqual(change_request.reviewed_by, self.approver)
        self.assertEqual(change_request.review_comment, "Fine")

    def test_approving_a_rejected_request_leaves_the_date(self):
        original_end_date = self.resource.end_date
        change_request = stale_copy(self.pending(), ReviewStates.REJECTED)

        with self.assertRaises(IncorrectStateException):
            services.approve_end_date_change_request(
                change_request=change_request, user=self.approver
            )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, original_end_date)

    def test_approve_locks_the_resource_before_the_request(self):
        change_request = self.pending()

        with capture_row_locks() as locks:
            services.approve_end_date_change_request(
                change_request=change_request, user=self.approver
            )

        locks.assert_order(
            [models.Resource, models.ResourceEndDateChangeRequest], prefix=True
        )

    def test_reject_records_the_review(self):
        change_request = self.pending()

        services.reject_end_date_change_request(
            change_request=change_request, user=self.approver, comment="No"
        )

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.REJECTED)
        self.assertEqual(change_request.review_comment, "No")

    def test_withdrawing_a_rejected_request_is_refused(self):
        change_request = stale_copy(self.pending(), ReviewStates.REJECTED)

        with self.assertRaises(IncorrectStateException):
            services.cancel_end_date_change_request(change_request=change_request)

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.REJECTED)

    def test_cancel_withdraws_the_request(self):
        change_request = self.pending()

        services.cancel_end_date_change_request(change_request=change_request)

        change_request.refresh_from_db()
        self.assertEqual(change_request.state, ReviewStates.CANCELED)


class OrderBackedCommandsTest(test.APITestCase):
    """Each command re-checks the resource's state under its lock.

    The view's validators ran on the copy it loaded; ``stale`` is that copy,
    taken before the database moved on.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.limits = {"storage": 100}
        self.resource.save()
        self.offering = self.resource.offering
        self.offering.shared = True
        self.offering.save()
        factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        self.actor = actor_for(self.fixture.staff)

    def stale(self):
        return models.Resource.objects.get(pk=self.resource.pk)

    def move_on(self, state):
        models.Resource.objects.filter(pk=self.resource.pk).update(state=state)

    def orders(self, order_type):
        return models.Order.objects.filter(resource=self.resource, type=order_type)

    def update_limits(self, resource, limits=None):
        return services.request_limit_update(
            resource=resource, actor=self.actor, limits=limits or {"storage": 500}
        )

    def test_limit_update_places_an_update_order(self):
        order = self.update_limits(self.stale())

        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(order.limits["storage"], 500)
        self.assertEqual(order.attributes["old_limits"], {"storage": 100})

    def test_limit_update_to_the_same_limits_is_refused(self):
        with self.assertRaises(exceptions.ValidationError):
            self.update_limits(self.stale(), {"storage": 100})

        self.assertFalse(self.orders(OrderTypes.UPDATE).exists())

    def test_second_limit_update_on_one_resource_is_refused(self):
        stale = self.stale()
        self.update_limits(self.stale())

        with self.assertRaises(IncorrectStateException):
            self.update_limits(stale, {"storage": 700})

        self.assertEqual(self.orders(OrderTypes.UPDATE).count(), 1)

    def test_limit_update_locks_the_resource_first(self):
        with capture_row_locks() as locks:
            self.update_limits(self.stale())

        locks.assert_order([models.Resource], prefix=True)

    def test_plan_switch_on_a_resource_that_moved_on_is_refused(self):
        stale = self.stale()
        self.move_on(ResourceStates.UPDATING)

        with self.assertRaises(IncorrectStateException):
            services.request_plan_switch(
                resource=stale,
                actor=self.actor,
                plan=factories.PlanFactory(offering=self.offering),
            )

        self.assertFalse(self.orders(OrderTypes.UPDATE).exists())

    def test_renewal_of_a_terminated_resource_is_refused(self):
        stale = self.stale()
        self.move_on(ResourceStates.TERMINATED)

        with self.assertRaises(IncorrectStateException):
            services.request_renewal(
                resource=stale, actor=self.actor, extension_months=12
            )

        self.assertFalse(self.orders(OrderTypes.UPDATE).exists())

    def test_termination_places_a_terminate_order(self):
        order = services.request_termination(resource=self.stale(), actor=self.actor)

        self.assertEqual(order.type, OrderTypes.TERMINATE)
        self.assertFalse(order.placed_automatically)

    def test_termination_for_somebody_else_is_approved_by_the_actor(self):
        order = services.request_termination(
            resource=self.stale(),
            actor=self.actor,
            order_author=self.fixture.manager,
        )

        self.assertEqual(order.created_by, self.fixture.manager)
        self.assertTrue(order.placed_automatically)
        self.assertEqual(order.consumer_reviewed_by, self.fixture.staff)

    def test_termination_of_a_terminated_resource_is_refused(self):
        stale = self.stale()
        self.move_on(ResourceStates.TERMINATED)

        with self.assertRaises(IncorrectStateException):
            services.request_termination(resource=stale, actor=self.actor)

        self.assertFalse(self.orders(OrderTypes.TERMINATE).exists())

    def pending_termination(self):
        """A termination waiting for consumer approval, as the provider's
        offering routes it."""
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.offering,
            type=OrderTypes.TERMINATE,
            state=OrderStates.PENDING_CONSUMER,
        )
        self.move_on(ResourceStates.TERMINATING)
        return order

    def test_termination_confirms_the_one_waiting_instead_of_doubling_it(self):
        pending = self.pending_termination()

        order = services.request_termination(resource=self.stale(), actor=self.actor)

        self.assertEqual(order.pk, pending.pk)
        order.refresh_from_db()
        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        self.assertEqual(self.orders(OrderTypes.TERMINATE).count(), 1)

    def test_waiting_termination_is_confirmed_only_by_who_may_approve_it(self):
        pending = self.pending_termination()

        with self.assertRaisesMessage(
            exceptions.ValidationError, "Pending order for resource already exists."
        ):
            services.request_termination(
                resource=self.stale(), actor=actor_for(self.fixture.member)
            )

        pending.refresh_from_db()
        self.assertEqual(pending.state, OrderStates.PENDING_CONSUMER)

    def test_restore_takes_the_unique_options_lock_before_the_resource(self):
        self.offering.options = {
            "options": {"key": {"type": "string", "label": "Key", "unique": True}}
        }
        self.offering.save()
        self.move_on(ResourceStates.TERMINATED)

        with capture_row_locks() as locks:
            services.request_restore(resource=self.stale(), actor=self.actor)

        locks.assert_order([models.Offering, models.Resource], prefix=True)

    def test_restore_brings_a_terminated_resource_back_to_creating(self):
        self.move_on(ResourceStates.TERMINATED)

        order = services.request_restore(resource=self.stale(), actor=self.actor)

        self.assertEqual(order.type, OrderTypes.RESTORE)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.CREATING)

    def test_restore_of_a_resource_restored_meanwhile_is_refused(self):
        self.move_on(ResourceStates.TERMINATED)
        stale = self.stale()
        self.move_on(ResourceStates.OK)

        with self.assertRaises(IncorrectStateException):
            services.request_restore(resource=stale, actor=self.actor)

        self.assertFalse(self.orders(OrderTypes.RESTORE).exists())
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)


class RenewalCommandTest(test.APITestCase):
    def setUp(self):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        component = factories.OfferingComponentFactory(
            offering=offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="storage",
            name="Storage",
        )
        plan = factories.PlanFactory(
            offering=offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        factories.PlanComponentFactory(
            plan=plan, component=component, price=Decimal("4.5")
        )
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = factories.ResourceFactory(
            offering=offering,
            plan=plan,
            project=self.fixture.project,
            limits={"storage": 50},
            end_date=timezone.localdate() + datetime.timedelta(days=10),
        )
        self.resource.set_state_ok()
        self.resource.save()

    def expiring_reminder(self):
        return UserAction.objects.create(
            user=self.fixture.owner,
            action_type="expiring_resource",
            title="Resource expires soon",
            description="Renew it",
            urgency=UserAction.UrgencyChoices.HIGH,
            content_type=ContentType.objects.get_for_model(self.resource),
            object_id=self.resource.id,
            resource_uuid=self.resource.uuid,
        )

    def test_renewal_orders_an_update_priced_at_the_quote(self):
        reminder = self.expiring_reminder()

        order = services.request_renewal(
            resource=self.resource,
            actor=actor_for(self.fixture.staff),
            extension_months=12,
        )

        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(order.attributes["action"], "renew")
        self.assertEqual(order.attributes["extension_months"], 12)
        self.assertEqual(set(order.attributes["unit_prices"]), {"storage"})
        self.assertGreater(present(order.cost), 0)
        reminder.refresh_from_db()
        self.assertTrue(reminder.is_silenced)


class OptionsAndReallocationCommandsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.limits = {"storage": 100}
        self.resource.save()
        self.offering = self.resource.offering
        self.offering.shared = True
        self.offering.resource_options = {
            "options": {
                "ram": {"type": "integer", "label": "RAM"},
                "key": {"type": "string", "label": "Key", "unique": True},
            }
        }
        self.offering.save()
        factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        self.actor = actor_for(self.fixture.staff)

    def stale(self, resource=None):
        return models.Resource.objects.get(pk=(resource or self.resource).pk)

    def update_options(self, options, resource=None):
        return services.update_resource_options(
            resource=resource or self.stale(),
            actor=self.actor,
            options=options,
            submitted=list(options),
        )

    def other_resource(self, **kwargs):
        resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.resource.plan,
            project=self.resource.project,
            **kwargs,
        )
        resource.set_state_ok()
        resource.save()
        return resource

    def test_options_are_written_at_once_when_the_offering_does_not_order_them(self):
        order = self.update_options({"ram": 4})

        self.assertIsNone(order)
        self.resource.refresh_from_db()
        self.assertEqual(present(self.resource.options)["ram"], 4)

    def test_no_options_change_nothing(self):
        self.resource.options = {"ram": 4}
        self.resource.save()

        order = services.update_resource_options(
            resource=self.stale(), actor=self.actor, options=None, submitted=[]
        )

        self.assertIsNone(order)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.options, {"ram": 4})

    def test_request_without_options_keeps_them(self):
        self.resource.options = {"ram": 4}
        self.resource.save()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "update_options"),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.options, {"ram": 4})

    def test_secrets_are_stored_with_the_change(self):
        services.update_resource_options(
            resource=self.stale(),
            actor=self.actor,
            options={"ram": 4},
            submitted=["ram"],
            secrets={"psk": "s3cret"},
        )

        self.assertIsNotNone(option_secrets.get_secret(self.resource, "psk"))

    def test_a_refused_change_stores_no_secret(self):
        stale = self.stale()
        self.other_resource(options={"key": "shared"})

        with self.assertRaises(exceptions.ValidationError):
            services.update_resource_options(
                resource=stale,
                actor=self.actor,
                options={"key": "shared"},
                submitted=["key"],
                secrets={"psk": "s3cret"},
            )

        self.assertIsNone(option_secrets.get_secret(self.resource, "psk"))

    def test_options_are_ordered_when_the_offering_orders_them(self):
        self.offering.plugin_options = {
            **self.offering.plugin_options,
            "create_orders_on_resource_option_change": True,
        }
        self.offering.save()

        order = self.update_options({"ram": 4})

        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(order.attributes["new_options"], {"ram": 4})
        self.resource.refresh_from_db()
        self.assertNotIn("ram", self.resource.options or {})

    def test_option_change_ordered_meanwhile_blocks_another(self):
        stale = self.stale()
        factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.offering,
            type=OrderTypes.UPDATE,
            state=OrderStates.PENDING_PROVIDER,
            attributes={"old_options": {}, "new_options": {"ram": 2}},
        )
        # The resource itself stays OK, so it is the order that refuses.
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.OK
        )

        with self.assertRaisesMessage(
            IncorrectStateException, "pending order for changing resource options"
        ):
            self.update_options({"ram": 4}, resource=stale)

    def test_unique_value_taken_meanwhile_is_refused(self):
        stale = self.stale()
        self.other_resource(options={"key": "shared"})

        with self.assertRaises(exceptions.ValidationError):
            self.update_options({"key": "shared"}, resource=stale)

        self.resource.refresh_from_db()
        self.assertNotEqual((self.resource.options or {}).get("key"), "shared")

    def test_options_take_the_unique_options_lock_before_the_resource(self):
        with capture_row_locks() as locks:
            self.update_options({"key": "mine"})

        locks.assert_order([models.Offering, models.Resource], prefix=True)

    def write_options(self, options, resource=None):
        services.write_resource_options(
            resource=resource or self.stale(),
            actor=self.fixture.staff,
            options=options,
            submitted=list(options or {}),
        )

    def test_provider_writes_options_in_any_state(self):
        self.write_state(ResourceStates.ERRED)

        self.write_options({"ram": 8})

        self.resource.refresh_from_db()
        self.assertEqual(present(self.resource.options)["ram"], 8)

    def test_provider_write_without_options_changes_nothing(self):
        self.resource.options = {"ram": 4}
        self.resource.save()

        self.write_options(None)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.options, {"ram": 4})

    def test_provider_write_waits_for_an_ordered_option_change(self):
        stale = self.stale()
        factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.offering,
            type=OrderTypes.UPDATE,
            state=OrderStates.PENDING_PROVIDER,
            attributes={"old_options": {}, "new_options": {"ram": 2}},
        )

        with self.assertRaises(IncorrectStateException):
            self.write_options({"ram": 8}, resource=stale)

    def test_provider_write_takes_the_unique_options_lock_first(self):
        with capture_row_locks() as locks:
            self.write_options({"key": "provider"})

        locks.assert_order([models.Offering, models.Resource], prefix=True)

    def write_state(self, state):
        models.Resource.objects.filter(pk=self.resource.pk).update(state=state)

    def reallocate(self, target, amount=30, source=None):
        return services.reallocate_limits(
            source=source or self.stale(),
            targets=[
                {"resource_uuid": target.uuid, "allocated_limits": {"storage": amount}}
            ],
            target_resources={target.uuid: target},
            limits={"storage": amount},
            actor=self.actor,
        )

    def test_reallocation_lowers_the_source_and_raises_the_target(self):
        target = self.other_resource(limits={"storage": 10})

        source_order, target_orders = self.reallocate(self.stale(target))

        self.assertEqual(source_order.limits["storage"], 70)
        self.assertEqual([order.limits["storage"] for order in target_orders], [40])

    def test_reallocation_to_a_target_that_moved_on_places_nothing(self):
        target = self.other_resource(limits={"storage": 10})
        stale_target = self.stale(target)
        models.Resource.objects.filter(pk=target.pk).update(
            state=ResourceStates.UPDATING
        )

        with self.assertRaises(exceptions.ValidationError):
            self.reallocate(stale_target)

        self.assertFalse(
            models.Order.objects.filter(
                resource__in=[self.resource, target], type=OrderTypes.UPDATE
            ).exists()
        )

    def test_reallocation_locks_every_resource_at_once_by_primary_key(self):
        target = self.other_resource(limits={"storage": 10})

        with capture_row_locks() as locks:
            self.reallocate(self.stale(target))

        locks.assert_order([models.Resource], prefix=True)
        self.assertTrue(locks.select_events[0].ordered)
        self.assertIn(
            'ORDER BY "marketplace_resource"."id"', locks.select_events[0].sql
        )


class DirectCommandsTest(test.APITestCase):
    """Direct commands compare and write the copy read under the lock.

    ``stale`` is the copy a view loaded before the database moved on.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.backend_id = ""
        self.resource.save()
        self.staff = self.fixture.staff

    def stale(self):
        return models.Resource.objects.get(pk=self.resource.pk)

    def write(self, **fields):
        models.Resource.objects.filter(pk=self.resource.pk).update(**fields)

    def test_move_takes_the_resource_and_its_orders_along(self):
        project = structure_factories.ProjectFactory(
            customer=self.resource.project.customer
        )

        services.move_resource(resource=self.stale(), project=project, actor=self.staff)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.project, project)
        self.assertFalse(
            models.Order.objects.filter(resource=self.resource)
            .exclude(project=project)
            .exists()
        )

    def test_refused_move_moves_nothing(self):
        old_project = self.resource.project
        project = structure_factories.ProjectFactory(customer=old_project.customer)

        with mock.patch(
            "waldur_mastermind.marketplace.hooks.move_resource_invoice_items",
            side_effect=resources_utils.MoveResourceException("No invoice"),
        ):
            with self.assertRaises(resources_utils.MoveResourceException):
                services.move_resource(resource=self.stale(), project=project)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.project, old_project)

    def test_refused_move_through_the_api_moves_nothing(self):
        old_project = self.resource.project
        project = structure_factories.ProjectFactory(customer=old_project.customer)
        self.client.force_authenticate(self.staff)

        with mock.patch(
            "waldur_mastermind.marketplace.hooks.move_resource_invoice_items",
            side_effect=resources_utils.MoveResourceException("No invoice"),
        ):
            response = self.client.post(
                factories.ResourceFactory.get_url(self.resource, "move_resource"),
                {
                    "project": {
                        "url": structure_factories.ProjectFactory.get_url(project)
                    }
                },
                format="json",
            )

        self.assertEqual(response.status_code, 409, response.content)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.project, old_project)

    def test_flag_is_compared_with_the_locked_copy(self):
        stale = self.stale()
        self.write(downscaled=True)

        changed = services.set_downscaled(
            resource=stale, downscaled=False, actor=self.staff
        )

        self.assertTrue(changed)
        self.resource.refresh_from_db()
        self.assertFalse(self.resource.downscaled)

    def test_unchanged_flag_writes_nothing(self):
        self.assertFalse(
            services.set_restrict_member_access(
                resource=self.stale(), restrict=False, actor=self.staff
            )
        )

    def test_pause_is_taken_over_from_the_grace_period(self):
        self.write(paused=True, paused_by_grace_period=True)

        changed = services.set_paused(
            resource=self.stale(), paused=True, actor=self.staff
        )

        self.assertFalse(changed)
        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused)
        self.assertFalse(self.resource.paused_by_grace_period)
        # The pause is staff's now.
        entry = self.resource.attributes["_policy_attribution"]["paused"]
        self.assertEqual(entry["source"], services.STAFF_ATTRIBUTION_SOURCE)
        self.assertEqual(entry["user_uuid"], self.staff.uuid.hex)

    def test_slug_of_a_provisioned_resource_is_changed_by_staff_only(self):
        stale = self.stale()
        # Provisioned after the view loaded it.
        self.write(backend_id="account-1")

        with self.assertRaises(exceptions.ValidationError):
            services.set_slug(resource=stale, slug="new-slug", actor=self.staff)

        self.assertTrue(
            services.set_slug(
                resource=stale, slug="new-slug", actor=self.staff, by_staff=True
            )
        )
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.slug, "new-slug")

    def test_unchanged_slug_is_not_written(self):
        self.assertFalse(
            services.set_slug(
                resource=self.stale(), slug=self.resource.slug, actor=self.staff
            )
        )

    def test_prepaid_dates_move_the_start_and_the_end_together(self):
        factories.OfferingComponentFactory(
            offering=self.resource.offering, type="prepaid", is_prepaid=True
        )
        # The first order that created the resource is the one moved.
        creation_order = (
            models.Order.objects.filter(resource=self.resource, type=OrderTypes.CREATE)
            .order_by("created")
            .first()
        ) or factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.resource.offering,
            type=OrderTypes.CREATE,
            state=OrderStates.DONE,
        )
        start_date = timezone.now().date() + timedelta(days=5)
        end_date = start_date + timedelta(days=365)

        services.adjust_prepaid_dates(
            resource=self.stale(),
            start_date=start_date,
            end_date=end_date,
            actor=self.staff,
        )

        creation_order.refresh_from_db()
        self.assertEqual(creation_order.start_date, start_date)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, end_date)
        self.assertEqual(self.resource.end_date_requested_by, self.staff)

    def test_dates_of_a_resource_terminated_meanwhile_are_not_adjusted(self):
        factories.OfferingComponentFactory(
            offering=self.resource.offering, type="prepaid", is_prepaid=True
        )
        stale = self.stale()
        self.write(state=ResourceStates.TERMINATED)
        end_date = timezone.now().date() + timedelta(days=60)

        with self.assertRaises(exceptions.ValidationError):
            services.adjust_prepaid_dates(
                resource=stale,
                start_date=timezone.now().date(),
                end_date=end_date,
                actor=self.staff,
            )

        self.resource.refresh_from_db()
        self.assertNotEqual(self.resource.end_date, end_date)

    @mock.patch(
        "waldur_mastermind.marketplace.resources.tasks.notify_about_resource_termination"
    )
    def test_end_date_is_written_and_owners_told(self, notify):
        end_date = timezone.now().date() + timedelta(days=30)

        with self.captureOnCommitCallbacks(execute=True):
            services.set_end_date(
                resource=self.stale(),
                actor=self.staff,
                message="End date set. User: %(user)s.",
                end_date=end_date,
                by_staff=True,
            )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, end_date)
        self.assertEqual(self.resource.end_date_requested_by, self.staff)
        notify.delay.assert_called_once_with(
            self.resource.uuid.hex, self.staff.uuid.hex, True
        )

    def test_end_date_bounds_are_checked_when_it_is_written(self):
        stale = self.stale()
        # The project's end moved in after the view loaded the resource.
        project = self.resource.project
        project.end_date = timezone.now().date() + timedelta(days=10)
        project.save()

        with self.assertRaises(exceptions.ValidationError) as caught:
            services.set_end_date(
                resource=stale,
                actor=self.staff,
                message="End date set. User: %(user)s.",
                end_date=timezone.now().date() + timedelta(days=30),
            )

        self.assertIn("end_date", caught.exception.detail)
        self.resource.refresh_from_db()
        self.assertIsNone(self.resource.end_date)

    def test_no_end_date_records_only_who_set_it(self):
        end_date = timezone.now().date() + timedelta(days=30)
        stale = self.stale()
        self.write(end_date=end_date)

        services.set_end_date(
            resource=stale, actor=self.staff, message="End date set. User: %(user)s."
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, end_date)
        self.assertEqual(self.resource.end_date_requested_by, self.staff)

    @mock.patch(
        "waldur_mastermind.marketplace.resources.tasks.notify_about_resource_termination"
    )
    def test_end_date_kept_or_cleared_schedules_no_termination(self, notify):
        end_date = timezone.now().date() + timedelta(days=30)
        self.write(end_date=end_date)

        with self.captureOnCommitCallbacks(execute=True):
            # Left out, set again as it is, then cleared.
            changes: tuple[dict[str, Any], ...] = (
                {},
                {"end_date": end_date},
                {"end_date": None},
            )
            for change in changes:
                services.set_end_date(
                    resource=self.stale(),
                    actor=self.staff,
                    message="End date set. User: %(user)s.",
                    **change,
                )

        notify.delay.assert_not_called()
        self.resource.refresh_from_db()
        self.assertIsNone(self.resource.end_date)


class ProviderCommandsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.actor = self.fixture.staff

    def stale(self):
        return models.Resource.objects.get(pk=self.resource.pk)

    def write(self, **fields):
        models.Resource.objects.filter(pk=self.resource.pk).update(**fields)

    def test_resource_erred_meanwhile_is_set_ok_and_its_error_cleared(self):
        stale = self.stale()
        self.write(state=ResourceStates.ERRED, error_message="Boom")

        self.assertTrue(services.mark_resource_ok(resource=stale, actor=self.actor))

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)
        self.assertEqual(self.resource.error_message, "")

    def test_resource_already_ok_is_left_alone(self):
        self.assertFalse(
            services.mark_resource_ok(resource=self.stale(), actor=self.actor)
        )

    def test_terminated_resource_cannot_be_set_ok(self):
        self.write(state=ResourceStates.TERMINATED)

        with self.assertRaises(exceptions.ValidationError):
            services.mark_resource_ok(resource=self.stale(), actor=self.actor)

    def test_erred_keeps_the_error_it_is_not_given(self):
        self.write(error_message="Earlier")

        services.mark_resource_erred(
            resource=self.stale(), actor=self.actor, error_traceback="Trace"
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.ERRED)
        self.assertEqual(self.resource.error_message, "Earlier")
        self.assertEqual(self.resource.error_traceback, "Trace")

    def scoped(self, state):
        scope = structure_factories.TestNewInstanceFactory(
            state=state, flavor_name="small"
        )
        self.resource.scope = scope
        self.resource.save()
        return scope

    def backend_writes_during(self, scope, transition):
        """A backend task writes the scope after the command has read it."""
        model = type(scope)
        original = getattr(model, transition)

        def write_then_transition(instance):
            model.objects.filter(pk=instance.pk).update(flavor_name="large")
            original(instance)

        return mock.patch.object(model, transition, new=write_then_transition)

    def test_set_ok_writes_the_scope_state_alone(self):
        scope = self.scoped(CoreStates.ERRED)
        self.write(state=ResourceStates.ERRED)

        with self.backend_writes_during(scope, "set_ok"):
            services.mark_resource_ok(resource=self.stale(), actor=self.actor)

        scope.refresh_from_db()
        self.assertEqual(scope.state, CoreStates.OK)
        self.assertEqual(scope.flavor_name, "large")

    def test_set_erred_writes_the_scope_state_alone(self):
        scope = self.scoped(CoreStates.OK)

        with self.backend_writes_during(scope, "set_erred"):
            services.mark_resource_erred(resource=self.stale(), actor=self.actor)

        scope.refresh_from_db()
        self.assertEqual(scope.state, CoreStates.ERRED)
        self.assertEqual(scope.flavor_name, "large")

    def test_report_is_replaced(self):
        report = [{"header": "Usage", "body": "All good"}]

        services.submit_report(resource=self.stale(), report=report, actor=self.actor)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.report, report)

    def test_endpoints_are_replaced_under_the_resource_lock(self):
        models.ResourceAccessEndpoint.objects.create(
            resource=self.resource, name="Old", url="https://old.example.com"
        )

        with capture_row_locks() as locks:
            services.set_endpoints(
                resource=self.stale(),
                endpoints=[{"name": "API", "url": "https://api.example.com"}],
                actor=self.actor,
            )

        locks.assert_order([models.Resource], prefix=True)
        self.assertEqual(
            list(self.resource.endpoints.values_list("name", "url")),
            [("API", "https://api.example.com")],
        )

    @mock.patch("waldur_mastermind.marketplace.resources.tasks.unlink_resource.delay")
    def test_unlink_is_handed_to_the_task(self, delay):
        with self.captureOnCommitCallbacks(execute=True):
            services.unlink_resource(resource=self.stale(), actor=self.actor)

        delay.assert_called_once_with(self.resource.uuid.hex)
        self.assertTrue(models.Resource.objects.filter(pk=self.resource.pk).exists())


class BackendSyncTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.backend_id = "remote-1"
        self.resource.save()

    def stale(self):
        return models.Resource.objects.get(pk=self.resource.pk)

    def test_only_what_differs_is_written_and_mirrored_on_the_callers_copy(self):
        copy = self.stale()

        changed = services.sync_resource_from_backend(
            resource=copy, backend_id="remote-1", effective_id="vm-7"
        )

        self.assertEqual(changed, {"effective_id"})
        self.assertEqual(copy.effective_id, "vm-7")
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.effective_id, "vm-7")

    def test_compares_with_the_stored_resource(self):
        stale = self.stale()
        models.Resource.objects.filter(pk=self.resource.pk).update(backend_id="moved")

        changed = services.sync_resource_from_backend(
            resource=stale, backend_id="remote-1"
        )

        self.assertEqual(changed, {"backend_id"})
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.backend_id, "remote-1")

    def test_a_stale_copy_is_brought_up_to_date_where_nothing_changed(self):
        stale = self.stale()
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.ERRED
        )

        changed = services.sync_resource_from_backend(
            resource=stale, state=ResourceStates.ERRED
        )

        self.assertEqual(changed, set())
        self.assertEqual(stale.state, ResourceStates.ERRED)

    def test_a_reported_state_is_written_as_it_is(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.TERMINATED
        )

        services.sync_resource_from_backend(
            resource=self.stale(), state=ResourceStates.OK
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)

    def test_a_reported_termination_reaches_billing(self):
        seen = []
        domain_events.subscribe_in_transaction(
            resource_events.ResourceLifecycleEvent,
            seen.append,
            dispatch_uid="test-backend-sync",
        )
        self.addCleanup(domain_events.unsubscribe, "test-backend-sync")

        services.sync_resource_from_backend(
            resource=self.stale(), state=ResourceStates.TERMINATED
        )

        self.assertTrue(
            any(isinstance(event, resource_events.ResourceTerminated) for event in seen)
        )

    def test_nothing_else_is_mirrored(self):
        with self.assertRaises(TypeError):
            services.sync_resource_from_backend(resource=self.stale(), slug="other")

    def test_merge_patches_dict_fields_under_lock_without_clobbering_other_keys(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            backend_metadata={"existing": "keep", "hypervisor": "old"}
        )
        stale = self.stale()
        models.Resource.objects.filter(pk=self.resource.pk).update(
            backend_metadata={"existing": "keep", "concurrent": "added"}
        )

        changed = services.sync_resource_from_backend(
            resource=stale,
            merge={"backend_metadata": {"hypervisor": "node-1"}},
        )

        self.assertEqual(changed, {"backend_metadata"})
        expected = {
            "existing": "keep",
            "concurrent": "added",
            "hypervisor": "node-1",
        }
        self.assertEqual(stale.backend_metadata, expected)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.backend_metadata, expected)

    def test_a_merge_leaves_the_record_of_who_holds_the_flags(self):
        recorded = {"paused": {"source": "staff"}}
        models.Resource.objects.filter(pk=self.resource.pk).update(
            attributes={"size": 1, "_policy_attribution": recorded}
        )
        copy = self.stale()

        services.sync_resource_from_backend(
            resource=copy,
            merge={"attributes": {"size": 2, "_policy_attribution": {}}},
        )

        expected = {"size": 2, "_policy_attribution": recorded}
        self.assertEqual(copy.attributes, expected)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.attributes, expected)

    def test_merge_rejects_unknown_or_overlapping_fields(self):
        with self.assertRaises(TypeError):
            services.sync_resource_from_backend(
                resource=self.stale(), merge={"state": {"a": 1}}
            )
        with self.assertRaises(TypeError):
            services.sync_resource_from_backend(
                resource=self.stale(),
                limits={"cpu": 1},
                merge={"limits": {"cpu": 2}},
            )

    def test_apply_policy_flags_updates_flags_attribution_and_clears_grace_pause(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused=True,
            paused_by_grace_period=True,
            attributes={"existing": "value"},
        )
        copy = self.stale()

        written = services.apply_policy_flags(
            resource=copy,
            flags={"paused": False, "downscaled": True},
            attribution={"paused": {"action": "reset_pausing"}},
            actor=self.fixture.staff,
            comment="Policy test comment",
        )

        self.assertEqual(
            written, {"attributes", "paused", "paused_by_grace_period", "downscaled"}
        )
        self.assertFalse(copy.paused)
        self.assertFalse(copy.paused_by_grace_period)
        self.assertTrue(copy.downscaled)
        self.assertEqual(copy.attributes["existing"], "value")
        self.assertEqual(
            copy.attributes["_policy_attribution"]["paused"],
            {"action": "reset_pausing"},
        )
        self.resource.refresh_from_db()
        self.assertFalse(self.resource.paused)
        self.assertFalse(self.resource.paused_by_grace_period)
        self.assertTrue(self.resource.downscaled)

    def test_apply_policy_flags_rejects_non_flag_fields(self):
        with self.assertRaises(TypeError):
            services.apply_policy_flags(
                resource=self.stale(),
                flags={"state": True},
                attribution={},
                actor=self.fixture.staff,
                comment="nope",
            )

    def test_hand_over_pause_to_grace_period_is_idempotent(self):
        copy = self.stale()
        self.assertTrue(services.hand_over_pause_to_grace_period(resource=copy))
        self.assertTrue(copy.paused_by_grace_period)
        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused_by_grace_period)

        self.assertFalse(
            services.hand_over_pause_to_grace_period(resource=self.stale())
        )

    def test_create_and_delete_resource(self):
        created = services.create_resource(
            project=self.fixture.project,
            offering=self.fixture.offering,
            name="imported-res",
            backend_id="ext-123",
            state=ResourceStates.OK,
            attributes={"source": "sync"},
            init_cost=False,
        )
        self.assertTrue(models.Resource.objects.filter(pk=created.pk).exists())
        self.assertEqual(created.name, "imported-res")
        self.assertEqual(created.backend_id, "ext-123")
        self.assertEqual(created.attributes, {"source": "sync"})

        services.delete_resource(resource=created)
        self.assertFalse(models.Resource.objects.filter(pk=created.pk).exists())
