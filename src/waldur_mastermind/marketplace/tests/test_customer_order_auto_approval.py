"""An organization's order auto-approval rule (#1407).

It applies to each of the organization's projects that has no rule of its own:
a project's rule replaces it, whatever either limit, and a disabled project rule
turns auto-approval off for the project.
"""

from decimal import Decimal
from unittest import mock

from django.urls import reverse
from rest_framework import status, test

from waldur_core.core.middleware import skip_side_effects
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import BillingTypes, OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import order_approval
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.tests import factories

LIST_URL = "http://testserver" + reverse(
    "marketplace-customer-order-auto-approval-list"
)


def detail_url(rule):
    return "http://testserver" + reverse(
        "marketplace-customer-order-auto-approval-detail",
        kwargs={"uuid": rule.uuid.hex},
    )


def customer_url(customer):
    return "http://testserver" + reverse(
        "customer-detail", kwargs={"uuid": customer.uuid.hex}
    )


class CustomerRuleMixin:
    """An offering whose plan costs 50 a month, and helpers for both rules."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        self.owner = self.fixture.owner
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        factories.OfferingComponentFactory(
            offering=self.offering, type="cpu", billing_type=BillingTypes.FIXED
        )
        self.plan = factories.PlanFactory(
            offering=self.offering, unit_price=Decimal("50")
        )

    def customer_rule(self, limit="100", enabled=True, created_by=None, customer=None):
        return models.CustomerOrderAutoApproval.objects.create(
            customer=customer or self.fixture.customer,
            monthly_cost_limit=Decimal(limit),
            enabled=enabled,
            created_by=created_by or self.owner,
        )

    def project_rule(self, limit="100", enabled=True, created_by=None):
        return models.ProjectOrderAutoApproval.objects.create(
            project=self.fixture.project,
            monthly_cost_limit=Decimal(limit),
            enabled=enabled,
            created_by=created_by or self.owner,
        )

    def order(self, **kwargs):
        kwargs.setdefault("project", self.fixture.project)
        kwargs.setdefault("offering", self.offering)
        kwargs.setdefault("plan", self.plan)
        kwargs.setdefault("created_by", self.fixture.user)
        with skip_side_effects():
            return factories.OrderFactory(**kwargs)


class EffectiveRuleTest(CustomerRuleMixin, test.APITestCase):
    def test_organization_rule_applies_to_a_project_without_one(self):
        rule = self.customer_rule(limit="100")
        self.assertEqual(order_approval.evaluate_auto_approval(self.order()), rule)

    def test_organization_rule_limit_is_inclusive(self):
        rule = self.customer_rule(limit="50")
        self.assertEqual(order_approval.evaluate_auto_approval(self.order()), rule)

    def test_order_over_the_organization_limit_is_not_approved(self):
        self.customer_rule(limit="10")
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_disabled_organization_rule_does_not_apply(self):
        self.customer_rule(limit="100", enabled=False)
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_another_organizations_rule_does_not_apply(self):
        other = structure_factories.CustomerFactory()
        self.customer_rule(limit="100", customer=other)
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_project_rule_with_a_lower_limit_replaces_the_organizations(self):
        self.customer_rule(limit="100")
        self.project_rule(limit="10")
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_project_rule_with_a_higher_limit_replaces_the_organizations(self):
        self.customer_rule(limit="10")
        rule = self.project_rule(limit="100")
        self.assertEqual(order_approval.evaluate_auto_approval(self.order()), rule)

    def test_disabled_project_rule_opts_the_project_out(self):
        self.customer_rule(limit="100")
        self.project_rule(limit="100", enabled=False)
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_usage_component_disqualifies(self):
        factories.OfferingComponentFactory(
            offering=self.offering, type="storage", billing_type=BillingTypes.USAGE
        )
        self.customer_rule(limit="9999")
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_purchase_order_hold_blocks_it(self):
        self.offering.plugin_options = {"require_purchase_order_upload": True}
        self.offering.save()
        self.customer_rule(limit="9999")
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_disabled_auto_approval_on_the_offering_blocks_it(self):
        self.offering.plugin_options = {"disable_autoapprove": True}
        self.offering.save()
        self.customer_rule(limit="9999")
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_rule_keeps_its_promise_after_its_creator_loses_approve_order(self):
        # Who may set a rule up is checked when it is saved, not on each order.
        rule = self.customer_rule(limit="100", created_by=self.fixture.member)
        self.assertEqual(order_approval.evaluate_auto_approval(self.order()), rule)

    def test_rule_without_a_creator_is_not_promised(self):
        rule = self.customer_rule(limit="100")
        # The creator was deleted (the foreign key is SET_NULL).
        models.CustomerOrderAutoApproval.objects.filter(pk=rule.pk).update(
            created_by=None
        )
        self.assertIsNone(order_approval.evaluate_auto_approval(self.order()))

    def test_termination_is_approved_whatever_the_limit(self):
        # A termination counts as costing nothing, so any enabled rule approves
        # it. Intended, and stated in the UI and the help text.
        rule = self.customer_rule(limit="1")
        order = self.order(type=OrderTypes.TERMINATE)
        self.assertEqual(order_approval.evaluate_auto_approval(order), rule)


class ApplyCustomerRuleTest(CustomerRuleMixin, test.APITestCase):
    @mock.patch("waldur_mastermind.marketplace.orders.tasks.process_order.delay")
    def test_organization_rule_approves_and_is_recorded(self, _delay):
        rule = self.customer_rule(limit="100")
        order = self.order()

        self.assertTrue(orders_services.try_apply_auto_approval(order.pk))

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(order.auto_approved_by_customer_rule_id, rule.id)
        self.assertIsNone(order.auto_approved_by_rule_id)
        self.assertEqual(order.auto_approved_cost_limit_snapshot, Decimal("100"))
        self.assertEqual(order.consumer_reviewed_by, self.owner)

    def apply_after_rule_was_chosen(self, chosen, order):
        """Apply as if ``chosen`` had been picked before a concurrent change."""
        # The plan costs 50 a month (see CustomerRuleMixin).
        with mock.patch.object(
            order_approval, "_eligible_rule", return_value=(chosen, Decimal("50"))
        ):
            return orders_services.try_apply_auto_approval(order.pk)

    def test_project_that_opted_out_meanwhile_is_not_approved(self):
        chosen = self.customer_rule(limit="100")
        order = self.order()
        self.project_rule(limit="100", enabled=False)

        self.assertFalse(self.apply_after_rule_was_chosen(chosen, order))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_CONSUMER)

    def test_project_rule_created_meanwhile_replaces_the_organizations(self):
        chosen = self.customer_rule(limit="100")
        order = self.order()
        self.project_rule(limit="100")

        self.assertFalse(self.apply_after_rule_was_chosen(chosen, order))
        order.refresh_from_db()
        self.assertIsNone(order.auto_approved_by_customer_rule_id)

    def test_limit_lowered_meanwhile_counts(self):
        chosen = self.customer_rule(limit="100")
        order = self.order()
        models.CustomerOrderAutoApproval.objects.filter(pk=chosen.pk).update(
            monthly_cost_limit=Decimal("10")
        )

        self.assertFalse(self.apply_after_rule_was_chosen(chosen, order))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_CONSUMER)

    @mock.patch("waldur_mastermind.marketplace.orders.tasks.process_order.delay")
    def test_rule_keeps_approving_after_its_creator_loses_approve_order(self, _delay):
        creator = self.fixture.member  # no APPROVE_ORDER anywhere
        self.customer_rule(limit="100", created_by=creator)
        order = self.order()

        self.assertTrue(orders_services.try_apply_auto_approval(order.pk))

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(order.consumer_reviewed_by, creator)

    def test_rule_without_a_creator_approves_nothing(self):
        rule = self.customer_rule(limit="100")
        models.CustomerOrderAutoApproval.objects.filter(pk=rule.pk).update(
            created_by=None
        )
        order = self.order()
        self.assertFalse(orders_services.try_apply_auto_approval(order.pk))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_CONSUMER)

    @mock.patch("waldur_mastermind.marketplace.orders.tasks.process_order.delay")
    def test_order_creation_triggers_the_organization_rule(self, _delay):
        rule = self.customer_rule(limit="100")
        order = factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            created_by=self.fixture.user,
        )
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(order.auto_approved_by_customer_rule_id, rule.id)


class CustomerOrderAutoApprovalApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        ProjectRole.MANAGER.add_permission(PermissionEnum.APPROVE_ORDER)

    def payload(self, **overrides):
        return {
            "customer": customer_url(self.customer),
            "monthly_cost_limit": "100",
            "enabled": True,
            **overrides,
        }

    def rule(self, **kwargs):
        kwargs.setdefault("monthly_cost_limit", Decimal("100"))
        kwargs.setdefault("created_by", self.fixture.owner)
        return models.CustomerOrderAutoApproval.objects.create(
            customer=self.customer, **kwargs
        )

    def test_owner_can_create(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        rule = models.CustomerOrderAutoApproval.objects.get(customer=self.customer)
        self.assertEqual(rule.created_by, self.fixture.owner)
        self.assertEqual(rule.monthly_cost_limit, Decimal("100"))

    def test_project_manager_cannot_create_for_the_organization(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_can_create_without_a_role(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_support_cannot_create(self):
        self.client.force_authenticate(self.fixture.global_support)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.CustomerOrderAutoApproval.objects.exists())

    def test_outsider_learns_nothing_about_another_organizations_rule(self):
        # Without APPROVE_ORDER on the organization the answer is 403 whether
        # or not it has a rule or is blocked, never the serializer's 400.
        outsider = structure_factories.UserFactory()
        self.client.force_authenticate(outsider)

        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.rule()
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.customer.blocked = True
        self.customer.save()
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_missing_organization_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(LIST_URL, {"monthly_cost_limit": "100"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_one_rule_per_organization(self):
        self.rule()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_limit_must_be_positive(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(LIST_URL, self.payload(monthly_cost_limit="0"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_blocked_organization_is_refused(self):
        self.customer.blocked = True
        self.customer.save()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(LIST_URL, self.payload())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_owner_can_update_and_disable(self):
        rule = self.rule()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            detail_url(rule), {"monthly_cost_limit": "250", "enabled": False}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rule.refresh_from_db()
        self.assertEqual(rule.monthly_cost_limit, Decimal("250"))
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.modified_by, self.fixture.owner)

    def test_update_keeps_the_rules_organization(self):
        rule = self.rule()
        other = structure_factories.CustomerFactory(blocked=True)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            detail_url(rule),
            {"customer": customer_url(other), "monthly_cost_limit": "200"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rule.refresh_from_db()
        self.assertEqual(rule.customer, self.customer)
        self.assertEqual(rule.monthly_cost_limit, Decimal("200"))

    def test_archived_organization_cannot_re_enable_or_raise_its_rule(self):
        rule = self.rule(enabled=False)
        self.customer.archived = True
        self.customer.save()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.patch(detail_url(rule), {"enabled": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        models.CustomerOrderAutoApproval.objects.filter(pk=rule.pk).update(enabled=True)
        response = self.client.patch(detail_url(rule), {"monthly_cost_limit": "999"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_archived_organization_can_turn_its_rule_off(self):
        rule = self.rule()
        self.customer.archived = True
        self.customer.save()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.patch(detail_url(rule), {"enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)

    def test_update_keeps_the_creator_and_records_the_editor(self):
        rule = self.rule(created_by=self.fixture.member)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(detail_url(rule), {"monthly_cost_limit": "150"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn("is_effective", response.data)
        rule.refresh_from_db()
        self.assertEqual(rule.created_by, self.fixture.member)
        self.assertEqual(rule.modified_by, self.fixture.owner)

    def test_owner_can_delete(self):
        rule = self.rule()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.delete(detail_url(rule))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.CustomerOrderAutoApproval.objects.exists())

    def test_project_member_can_read_but_not_change_it(self):
        rule = self.rule()
        self.client.force_authenticate(self.fixture.member)

        response = self.client.get(LIST_URL, {"customer_uuid": self.customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["uuid"] for r in response.data], [rule.uuid.hex])

        response = self.client.patch(detail_url(rule), {"monthly_cost_limit": "1"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_user_without_a_role_in_the_organization_does_not_see_it(self):
        self.rule()
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(LIST_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_member_of_two_projects_sees_the_rule_once(self):
        rule = self.rule()
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        other_project.add_user(self.fixture.member, ProjectRole.MEMBER)
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(LIST_URL)
        self.assertEqual([r["uuid"] for r in response.data], [rule.uuid.hex])


class AutoApprovedOrderApiTest(CustomerRuleMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.by_customer_rule = self.order()
        self.by_customer_rule.auto_approved_by_customer_rule = self.customer_rule()
        self.by_customer_rule.save()
        self.by_project_rule = self.order()
        self.by_project_rule.auto_approved_by_rule = self.project_rule()
        self.by_project_rule.save()
        self.not_auto_approved = self.order()
        self.client.force_authenticate(self.fixture.owner)

    def get_order(self, order):
        url = "http://testserver" + reverse(
            "marketplace-order-detail", kwargs={"uuid": order.uuid.hex}
        )
        return self.client.get(url).data

    def test_order_says_which_rule_approved_it(self):
        data = self.get_order(self.by_customer_rule)
        self.assertTrue(data["auto_approved"])
        self.assertEqual(data["auto_approved_by_rule_scope"], "customer")
        self.assertEqual(
            data["auto_approved_by_rule_uuid"],
            self.by_customer_rule.auto_approved_by_customer_rule.uuid.hex,
        )

        data = self.get_order(self.by_project_rule)
        self.assertTrue(data["auto_approved"])
        self.assertEqual(data["auto_approved_by_rule_scope"], "project")

        data = self.get_order(self.not_auto_approved)
        self.assertFalse(data["auto_approved"])
        self.assertIsNone(data["auto_approved_by_rule_scope"])
        self.assertIsNone(data["auto_approved_by_rule_uuid"])

    def test_was_auto_approved_filter_covers_both_rules(self):
        url = "http://testserver" + reverse("marketplace-order-list")

        approved = self.client.get(url, {"was_auto_approved": "true"}).data
        self.assertEqual(
            {o["uuid"] for o in approved},
            {self.by_customer_rule.uuid.hex, self.by_project_rule.uuid.hex},
        )

        not_approved = self.client.get(url, {"was_auto_approved": "false"}).data
        self.assertEqual(
            {o["uuid"] for o in not_approved}, {self.not_auto_approved.uuid.hex}
        )
