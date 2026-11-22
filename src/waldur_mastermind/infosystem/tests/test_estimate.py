import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import bindings, enums, estimate
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.marketplace import billing_simulation
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories

JANUARY = "2027-01-01"


@freeze_time("2026-12-10")
class EstimateTest(test.APITestCase):
    def setUp(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": True}
        )
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        offering = marketplace_factories.OfferingFactory(
            customer=self.customer, billable=True
        )
        self.small = self._plan(offering, "Small", [("vm", BillingTypes.FIXED, "0.80")])
        self.ha = self._plan(
            offering,
            "HA",
            [
                ("vm", BillingTypes.FIXED, "3.20"),
                ("switch", BillingTypes.ON_PLAN_SWITCH, "50"),
            ],
        )
        self.infosystem = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        self.web = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="web",
            selector={"type": "resource", "name_glob": "kp-web-*"},
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.vm = marketplace_factories.ResourceFactory(
                name="kp-web-1",
                project=self.project,
                offering=offering,
                plan=self.small,
                state=ResourceStates.CREATING,
            )
            self.vm.state = ResourceStates.OK
            self.vm.save()
            # Not part of the infosystem, but billed to the same organisation.
            self.other = marketplace_factories.ResourceFactory(
                name="mail",
                project=self.project,
                offering=offering,
                plan=self.small,
                state=ResourceStates.OK,
            )
        self.client.force_authenticate(self.fixture.owner)

    def _plan(self, offering, name, components):
        plan = marketplace_factories.PlanFactory(
            offering=offering, name=name, unit="day"
        )
        for type_, billing_type, price in components:
            offering_component = offering.components.filter(type=type_).first()
            if not offering_component:
                offering_component = marketplace_factories.OfferingComponentFactory(
                    offering=offering, type=type_, billing_type=billing_type
                )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=offering_component, price=Decimal(price)
            )
        return plan

    def post(self, changes, month=JANUARY):
        return self.client.post(
            factories.InfosystemFactory.get_url(self.infosystem) + "estimate/",
            {"changes": changes, "month": month},
            format="json",
        )

    def foreign_plan(self, price="1", **offering_kwargs):
        """A plan of another provider's billable offering."""
        offering = marketplace_factories.OfferingFactory(
            billable=True, **offering_kwargs
        )
        return self._plan(offering, "Secret", [("vm", BillingTypes.FIXED, price)])

    def add_limit_component(self, type_, price="1", plan=None, **kwargs):
        plan = plan or self.small
        component = marketplace_factories.OfferingComponentFactory(
            offering=plan.offering,
            type=type_,
            billing_type=BillingTypes.LIMIT,
            **kwargs,
        )
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, price=Decimal(price)
        )
        return component

    def test_switch_matches_the_simulation(self):
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": self.ha.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        expected = billing_simulation.estimate(
            self.customer,
            [billing_simulation.Change("switch", resource=self.vm, plan=self.ha)],
            datetime.date(2027, 1, 1),
        )
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]),
            expected.monthly_difference,
        )
        # (3.20 - 0.80) x 31 days; the switch fee is a one-off.
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("74.40")
        )
        self.assertEqual(Decimal(response.data["one_off"]), Decimal("50.00"))
        # Only the bound VM counts as the infosystem's: 0.80 x 31.
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("24.80")
        )
        self.assertEqual(Decimal(response.data["monthly"]["current"]), Decimal("49.60"))

    def test_add_and_remove(self):
        response = self.post(
            [
                {"action": "add", "plan": self.small.uuid.hex, "name": "kp-web-2"},
                {"action": "remove", "resource": self.vm.uuid.hex},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["monthly"]["difference"]), 0)

    def test_planned_component_is_priced_on_its_plan(self):
        lb = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post([{"action": "add", "component": lb.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("99.20")
        )

    def test_resource_not_bound_to_the_infosystem_is_refused(self):
        response = self.post([{"action": "remove", "resource": self.other.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_outside_the_infosystem_is_refused(self):
        other = structure_factories.ProjectFactory(customer=self.customer)
        response = self.post(
            [{"action": "add", "plan": self.small.uuid.hex, "project": other.uuid.hex}]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_switch_to_another_offering_is_refused(self):
        foreign = marketplace_factories.PlanFactory()
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": foreign.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_action_is_refused(self):
        response = self.post([{"action": "grow"}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nothing_is_saved(self):
        before = invoice_models.InvoiceItem.objects.count()
        self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(invoice_models.InvoiceItem.objects.count(), before)
        self.assertFalse(
            invoice_models.Invoice.objects.filter(year=2027, month=1).exists()
        )

    # Who may estimate: it is a read-only simulation, so whoever sees the
    # infosystem may price changes to it.

    def test_project_member_may_estimate(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("24.80")
        )

    def test_project_manager_and_organization_roles_may_estimate(self):
        reader = structure_factories.UserFactory()
        self.customer.add_user(reader, CustomerRole.READER)
        for user in (self.fixture.manager, self.fixture.customer_support, reader):
            self.client.force_authenticate(user)
            response = self.post(
                [
                    {
                        "action": "switch",
                        "resource": self.vm.uuid.hex,
                        "plan": self.ha.uuid.hex,
                    }
                ]
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_user_without_a_role_cannot_estimate(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_not_estimated_is_limited_to_the_infosystem(self):
        usage = marketplace_factories.OfferingComponentFactory(
            offering=self.small.offering,
            type="traffic",
            billing_type=BillingTypes.USAGE,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.small, component=usage, price=Decimal("0.10")
        )
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [row["resource_name"] for row in response.data["not_estimated"]],
            ["kp-web-1"],
        )

    def test_added_usage_component_is_listed_as_not_estimated(self):
        usage = marketplace_factories.OfferingComponentFactory(
            offering=self.ha.offering,
            type="nodes",
            billing_type=BillingTypes.USAGE,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.ha, component=usage, price=Decimal("18")
        )
        lb = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post([{"action": "add", "component": lb.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn(
            ("lb", "nodes"),
            [
                (row["resource_name"], row["component_type"])
                for row in response.data["not_estimated"]
            ],
        )

    def test_change_the_marketplace_would_refuse_is_refused(self):
        self.small.offering.customer.blocked = True
        self.small.offering.customer.save()
        response = self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("is blocked", str(response.data))

    def test_limits_outside_the_component_bounds_are_refused(self):
        cores = marketplace_factories.OfferingComponentFactory(
            offering=self.small.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            min_value=1,
            max_value=8,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.small, component=cores, price=Decimal("1")
        )
        response = self.post(
            [
                {
                    "action": "resize",
                    "resource": self.vm.uuid.hex,
                    "limits": {"cores": 32},
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not accept the limits", str(response.data))

    # Plans the organization may not order are not priced: the estimate would
    # otherwise disclose them.

    def test_plan_of_another_providers_private_offering_is_refused(self):
        secret = self.foreign_plan(shared=False)
        response = self.post([{"action": "add", "plan": secret.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("monthly", response.data)

    def test_own_private_offering_is_priced(self):
        own = self.foreign_plan(shared=False, customer=self.customer)
        response = self.post([{"action": "add", "plan": own.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_plan_restricted_to_other_organization_groups_is_refused(self):
        secret = self.foreign_plan()
        secret.organization_groups.add(structure_factories.OrganizationGroupFactory())
        response = self.post([{"action": "add", "plan": secret.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_offering_restricted_to_other_organization_groups_is_refused(self):
        secret = self.foreign_plan()
        secret.offering.organization_groups.add(
            structure_factories.OrganizationGroupFactory()
        )
        response = self.post([{"action": "add", "plan": secret.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_plan_restricted_to_the_organizations_group_is_priced(self):
        group = structure_factories.OrganizationGroupFactory()
        self.customer.organization_groups.add(group)
        plan = self.foreign_plan()
        plan.organization_groups.add(group)
        plan.offering.organization_groups.add(group)
        response = self.post([{"action": "add", "plan": plan.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_switch_to_a_restricted_plan_is_refused(self):
        self.ha.organization_groups.add(structure_factories.OrganizationGroupFactory())
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": self.ha.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # The infosystem's own figure.

    def test_quarterly_limit_counts_its_monthly_share(self):
        offering = marketplace_factories.OfferingFactory(
            customer=self.customer, billable=True
        )
        plan = marketplace_factories.PlanFactory(offering=offering, unit="month")
        self.add_limit_component(
            "cores", price="10", plan=plan, limit_period=LimitPeriods.QUARTERLY
        )
        with self.captureOnCommitCallbacks(execute=True):
            db = marketplace_factories.ResourceFactory(
                name="kp-web-db",
                project=self.project,
                offering=offering,
                plan=plan,
                limits={"cores": 3},
                state=ResourceStates.CREATING,
            )
            db.state = ResourceStates.OK
            db.save()
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # The quarter bills 3 x 10 once; a month carries a third of it.
        self.assertEqual(Decimal(response.data["monthly"]["current"]), Decimal("59.60"))
        # 0.80 x 31 for the VM plus the month's share of the quarter.
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("34.80")
        )

    # The reference month.

    def test_month_must_be_the_first_of_a_month(self):
        response = self.post([], month="2027-01-15")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("month", response.data)

    def test_past_month_is_refused(self):
        response = self.post([], month="2020-01-01")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("month", response.data)

    def test_default_month_is_the_next_one(self):
        response = self.post([], month=None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual((response.data["year"], response.data["month"]), (2027, 1))

    # Resizes are checked on the limits they change.

    def resize_cores(self):
        return self.post(
            [
                {
                    "action": "resize",
                    "resource": self.vm.uuid.hex,
                    "limits": {"cores": 6},
                }
            ]
        )

    def test_resize_ignores_a_stored_limit_that_is_no_longer_a_component(self):
        self.add_limit_component("cores", max_value=8)
        marketplace_models.Resource.objects.filter(pk=self.vm.pk).update(
            limits={"cores": 4, "old": 1}
        )
        response = self.resize_cores()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # (6 - 4) x 1 a day for 31 days.
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("62.00")
        )

    def test_resize_ignores_a_stored_limit_above_a_lowered_maximum(self):
        self.add_limit_component("cores", max_value=8)
        self.add_limit_component("ram", price="0", max_value=32)
        marketplace_models.Resource.objects.filter(pk=self.vm.pk).update(
            limits={"cores": 4, "ram": 64}
        )
        response = self.resize_cores()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # A limit the resize does change is still held to the bounds.
        response = self.post(
            [
                {
                    "action": "resize",
                    "resource": self.vm.uuid.hex,
                    "limits": {"ram": 48},
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # Price concealment and billing visibility.

    def test_concealed_prices_refuse_everyone_but_staff_and_support(self):
        Feature.objects.update_or_create(
            key="marketplace.conceal_prices", defaults={"value": True}
        )
        for user in (self.fixture.member, self.fixture.owner):
            self.client.force_authenticate(user)
            response = self.post([])
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertIn("Prices are not shown", str(response.data))
        support = structure_factories.UserFactory(is_support=True)
        for user in (self.fixture.staff, support):
            self.client.force_authenticate(user)
            response = self.post([])
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertIsNotNone(response.data["monthly"])

    def test_billing_hidden_in_projects_refuses_project_members(self):
        self.customer.display_billing_info_in_projects = False
        self.customer.save(update_fields=["display_billing_info_in_projects"])
        for user in (self.fixture.member, self.fixture.manager):
            self.client.force_authenticate(user)
            response = self.post([])
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertIn("does not show billing", str(response.data))
        self.client.force_authenticate(self.fixture.owner)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNotNone(response.data["monthly"])

    def another_project(self):
        """A second project of the organization, with a resource of its own,
        that the fixture's project members have no role in."""
        self.elsewhere = structure_factories.ProjectFactory(customer=self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            self.far = marketplace_factories.ResourceFactory(
                name="far-db",
                project=self.elsewhere,
                offering=self.vm.offering,
                plan=self.small,
                state=ResourceStates.OK,
            )

    def test_project_member_sees_only_their_projects(self):
        self.another_project()
        self.client.force_authenticate(self.fixture.member)
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": self.ha.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["monthly"])
        self.assertIsNone(response.data["yearly"])
        resources = {row["resource_uuid"] for row in response.data["lines"]}
        self.assertEqual(resources, {self.vm.uuid.hex, self.other.uuid.hex})
        self.assertNotIn(self.far.uuid.hex, str(response.data))
        self.assertNotIn("far-db", str(response.data))
        # All of the infosystem's resources are in their project.
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("24.80")
        )
        # Their own change still shows in full.
        self.assertEqual(Decimal(response.data["one_off"]), Decimal("50.00"))
        self.assertEqual(len(response.data["one_off_lines"]), 1)

    def test_owner_sees_lines_of_every_project(self):
        self.another_project()
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # 0.80 x 31 for each of the three VMs.
        self.assertEqual(Decimal(response.data["monthly"]["current"]), Decimal("74.40"))
        self.assertIsNotNone(response.data["yearly"])
        resources = {row["resource_uuid"] for row in response.data["lines"]}
        self.assertEqual(
            resources, {self.vm.uuid.hex, self.other.uuid.hex, self.far.uuid.hex}
        )

    def test_project_member_loses_the_infosystem_figure_beyond_their_projects(self):
        # A bound resource moved to a project the member has no role in.
        self.another_project()
        marketplace_models.Resource.objects.filter(pk=self.vm.pk).update(
            project=self.elsewhere
        )
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["infosystem_current_monthly"])
        self.assertNotIn(self.vm.uuid.hex, str(response.data))
        response = self.post([{"action": "remove", "resource": self.vm.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("your projects", str(response.data))
        # The owner still sees it.
        self.client.force_authenticate(self.fixture.owner)
        response = self.post([])
        self.assertEqual(
            Decimal(response.data["infosystem_current_monthly"]), Decimal("24.80")
        )

    def test_project_member_is_not_told_what_another_project_has_bound(self):
        self.another_project()
        self.infosystem.project = None
        self.infosystem.save()
        factories.BindingFactory(
            component=self.web, resource=self.far, resource_uuid=self.far.uuid.hex
        )
        with self.captureOnCommitCallbacks(execute=True):
            unbound = marketplace_factories.ResourceFactory(
                name="far-mail",
                project=self.elsewhere,
                offering=self.vm.offering,
                plan=self.small,
                state=ResourceStates.OK,
            )
        self.client.force_authenticate(self.fixture.member)
        answers = []
        for resource in (self.far, unbound):
            response = self.post([{"action": "remove", "resource": resource.uuid.hex}])
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            answers.append(response.data)
        self.assertEqual(answers[0], answers[1])
        self.assertIn("your projects", str(answers[0]))
        # The web component now reaches another project: no figure for it.
        response = self.post([])
        self.assertIsNone(response.data["infosystem_current_monthly"])
        self.assertNotIn("far-db", str(response.data))

    def test_planned_component_reaching_another_project_is_not_priced(self):
        self.another_project()
        self.infosystem.project = None
        self.infosystem.save()
        hidden = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="far-lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
            selector={"type": "resource", "project_uuid": self.elsewhere.uuid.hex},
        )
        shown = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        foreign = factories.ComponentFactory(
            kind=enums.ComponentKinds.PLANNED, intended_plan=self.ha
        )
        self.client.force_authenticate(self.fixture.member)
        add = {"action": "add", "project": self.project.uuid.hex}
        response = self.post([{**add, "component": hidden.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        refused = self.post([{**add, "component": foreign.uuid.hex}])
        self.assertEqual(response.data, refused.data)
        response = self.post([{**add, "component": shown.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.fixture.owner)
        response = self.post([{**add, "component": hidden.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_additions_are_limited_to_the_given_projects(self):
        # An organization-wide infosystem: the caller names the project.
        self.another_project()
        self.infosystem.project = None
        self.infosystem.save()
        visible = {self.project.id}
        with self.assertRaisesMessage(estimate.EstimateError, "your projects"):
            estimate.estimate(
                self.infosystem,
                [{"action": "add", "plan": self.small, "project": self.elsewhere}],
                datetime.date(2027, 1, 1),
                visible,
            )
        result = estimate.estimate(
            self.infosystem,
            [
                {
                    "action": "add",
                    "plan": self.small,
                    "project": self.project,
                    "name": "kp-web-new",
                }
            ],
            datetime.date(2027, 1, 1),
            visible,
        )
        self.assertIsNone(result["monthly"])
        names = {row["resource_name"] for row in result["lines"]}
        self.assertEqual(names, {"kp-web-1", "mail", "kp-web-new"})

    # A binding left behind by a resource that moved to another organization.

    def test_stale_cross_organization_binding_is_ignored(self):
        foreign_project = structure_factories.ProjectFactory()
        marketplace_models.Resource.objects.filter(pk=self.vm.pk).update(
            project=foreign_project
        )
        self.assertTrue(
            self.infosystem.components.filter(
                bindings__resource=self.vm, bindings__unbound_at__isnull=True
            ).exists()
        )
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["infosystem_current_monthly"]), 0)
        self.assertNotIn(self.vm.uuid.hex, str(response.data))
        for action in ("remove", "switch"):
            response = self.post(
                [
                    {
                        "action": action,
                        "resource": self.vm.uuid.hex,
                        "plan": self.ha.uuid.hex,
                    }
                ]
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertNotIn(foreign_project.customer.name, str(response.data))
            self.assertNotIn("another customer", str(response.data))

    # Feature flag and lifecycle.

    def test_feature_disabled_returns_404(self):
        Feature.objects.filter(key="infosystem.enabled").update(value=False)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_retired_infosystem_can_still_be_estimated(self):
        # Retiring ends the bindings, so nothing is the infosystem's any more,
        # but an addition can still be priced, for instance to revive it.
        self.infosystem.state = enums.InfosystemStates.RETIRED
        self.infosystem.save()
        with self.captureOnCommitCallbacks(execute=True):
            bindings.sync_infosystem(self.infosystem)
        response = self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["infosystem_current_monthly"]), 0)
