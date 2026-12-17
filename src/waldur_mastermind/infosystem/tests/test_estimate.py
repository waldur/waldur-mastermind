import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import bindings, enums, estimate
from waldur_mastermind.invoices import billing_simulation
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories

JANUARY = "2027-01-01"


@freeze_time("2026-12-10")
class EstimateTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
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
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, project=self.project
        )
        self.web = factories.ComponentFactory(
            environment=self.environment,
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
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "estimate/",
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
            Decimal(response.data["environment_current_monthly"]), Decimal("24.80")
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
            environment=self.environment,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post([{"action": "add", "component": lb.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Decimal(response.data["monthly"]["difference"]), Decimal("99.20")
        )

    def test_resource_not_bound_to_the_environment_is_refused(self):
        response = self.post([{"action": "remove", "resource": self.other.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_outside_the_environment_is_refused(self):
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
            Decimal(response.data["environment_current_monthly"]), Decimal("24.80")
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

    def test_not_estimated_is_limited_to_the_environment(self):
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
            environment=self.environment,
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

    # A resize is an update order on the resource: as the marketplace's
    # update_limits, it is not stopped by an archived plan the resource keeps,
    # or by a blocked provider.

    def test_resize_on_an_archived_plan_is_estimated(self):
        self.add_limit_component("cores", max_value=8)
        self.small.archived = True
        self.small.save()
        response = self.resize_cores()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_resize_with_a_blocked_provider_is_estimated(self):
        self.add_limit_component("cores", max_value=8)
        self.small.offering.customer.blocked = True
        self.small.offering.customer.save()
        response = self.resize_cores()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_switch_to_an_archived_plan_is_refused(self):
        self.ha.archived = True
        self.ha.save()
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
        self.assertIn("is archived", str(response.data))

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
            Decimal(response.data["environment_current_monthly"]), Decimal("34.80")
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
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(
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
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(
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

    def test_concealed_prices_switch_the_estimation_off_for_everyone(self):
        Feature.objects.update_or_create(
            key="marketplace.conceal_prices", defaults={"value": True}
        )
        support = structure_factories.UserFactory(is_support=True)
        for user in (self.fixture.owner, self.fixture.staff, support):
            self.client.force_authenticate(user)
            response = self.post([])
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_hidden_while_cost_estimation_is_disabled(self):
        Feature.objects.filter(key=enums.COST_ESTIMATION).update(value=False)
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(self.post([]).status_code, status.HTTP_404_NOT_FOUND)

    def test_billing_hidden_in_projects_refuses_project_members(self):
        self.customer.project_billing_visibility = (
            structure_models.ProjectBillingVisibility.NONE
        )
        self.customer.save(update_fields=["project_billing_visibility"])
        for user in (self.fixture.member, self.fixture.manager):
            self.client.force_authenticate(user)
            response = self.post([])
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertIn("does not show billing", str(response.data))
        self.client.force_authenticate(self.fixture.owner)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNotNone(response.data["monthly"])

    def test_billing_shown_to_managers_refuses_other_project_members(self):
        self.customer.project_billing_visibility = (
            structure_models.ProjectBillingVisibility.MANAGERS
        )
        self.customer.save(update_fields=["project_billing_visibility"])
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.fixture.manager)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Decimal(response.data["environment_current_monthly"]), Decimal("24.80")
        )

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
            Decimal(response.data["environment_current_monthly"]), Decimal("24.80")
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

    def test_project_member_loses_the_environment_figure_beyond_their_projects(self):
        # A bound resource moved to a project the member has no role in.
        self.another_project()
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(
            project=self.elsewhere
        )
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["environment_current_monthly"])
        self.assertNotIn(self.vm.uuid.hex, str(response.data))
        response = self.post([{"action": "remove", "resource": self.vm.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("your projects", str(response.data))
        # The owner still sees it.
        self.client.force_authenticate(self.fixture.owner)
        response = self.post([])
        self.assertEqual(
            Decimal(response.data["environment_current_monthly"]), Decimal("24.80")
        )

    def test_project_member_is_not_told_what_another_project_has_bound(self):
        self.another_project()
        self.environment.project = None
        self.environment.save()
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
        self.assertIsNone(response.data["environment_current_monthly"])
        self.assertNotIn("far-db", str(response.data))

    def test_planned_component_reaching_another_project_is_not_priced(self):
        self.another_project()
        self.environment.project = None
        self.environment.save()
        hidden = factories.ComponentFactory(
            environment=self.environment,
            name="far-lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
            selector={"type": "resource", "project_uuid": self.elsewhere.uuid.hex},
        )
        shown = factories.ComponentFactory(
            environment=self.environment,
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
        self.environment.project = None
        self.environment.save()
        visible = {self.project.id}
        with self.assertRaisesMessage(estimate.EstimateError, "your projects"):
            estimate.estimate(
                self.environment,
                [{"action": "add", "plan": self.small, "project": self.elsewhere}],
                datetime.date(2027, 1, 1),
                visible,
            )
        result = estimate.estimate(
            self.environment,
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
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(
            project=foreign_project
        )
        self.assertTrue(
            self.environment.components.filter(
                bindings__resource=self.vm, bindings__unbound_at__isnull=True
            ).exists()
        )
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["environment_current_monthly"]), 0)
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

    def test_retired_environment_can_still_be_estimated(self):
        # Retiring ends the bindings, so nothing is the infosystem's any more,
        # but an addition can still be priced, for instance to revive it.
        self.environment.state = enums.InfosystemStates.RETIRED
        self.environment.save()
        with self.captureOnCommitCallbacks(execute=True):
            bindings.sync_environment(self.environment)
        response = self.post([{"action": "add", "plan": self.small.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Decimal(response.data["environment_current_monthly"]), 0)

    # The infosystem's own breakdown.

    def resources(self, response):
        return {row["name"]: row for row in response.data["resources"]}

    def test_unchanged_environment_lists_its_resources_and_cost(self):
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = self.resources(response)
        # The organization's other resource is not the infosystem's.
        self.assertEqual(set(rows), {"kp-web-1"})
        row = rows["kp-web-1"]
        self.assertEqual(row["uuid"], self.vm.uuid.hex)
        self.assertEqual(row["status"], estimate.UNCHANGED)
        self.assertEqual(row["component_uuid"], self.web.uuid.hex)
        self.assertEqual(row["component_name"], "web")
        self.assertEqual(row["project_uuid"], self.project.uuid.hex)
        self.assertEqual(row["plan_name"], "Small")
        self.assertEqual(row["changed_plan_name"], "Small")
        self.assertEqual(row["plan_unit"], "day")
        self.assertEqual(Decimal(row["current"]), Decimal("24.80"))
        self.assertEqual(Decimal(row["difference"]), 0)
        self.assertFalse(row["unpriced"])
        self.assertEqual(
            [(price["type"], Decimal(price["unit_price"])) for price in row["prices"]],
            [("vm", Decimal("0.80"))],
        )
        self.assertEqual(
            response.data["environment_monthly"],
            {"current": "24.80", "changed": "24.80", "difference": "0.00"},
        )
        self.assertEqual(
            Decimal(response.data["other_resources_monthly_difference"]), 0
        )

    def test_switch_is_shown_on_the_resource(self):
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
        row = self.resources(response)["kp-web-1"]
        self.assertEqual(row["status"], estimate.SWITCHED)
        self.assertEqual(row["plan_uuid"], self.small.uuid.hex)
        self.assertEqual(row["changed_plan_uuid"], self.ha.uuid.hex)
        # 3.20 x 31; the switch fee is a one-off, not monthly.
        self.assertEqual(Decimal(row["changed"]), Decimal("99.20"))
        self.assertEqual(Decimal(row["difference"]), Decimal("74.40"))
        self.assertEqual(
            Decimal(response.data["environment_monthly"]["difference"]),
            Decimal("74.40"),
        )
        # A per-day plan over 365 days: (3.20 - 0.80) x 365.
        self.assertEqual(
            response.data["environment_yearly"],
            {"current": "292.00", "changed": "1168.00", "difference": "876.00"},
        )
        # Nothing else of the organization changes.
        self.assertEqual(
            Decimal(response.data["other_resources_monthly_difference"]), 0
        )

    def test_resize_shows_limits_and_line_costs(self):
        self.add_limit_component("cores", max_value=8)
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(
            limits={"cores": 4}
        )
        response = self.resize_cores()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.resources(response)["kp-web-1"]
        self.assertEqual(row["status"], estimate.RESIZED)
        self.assertEqual(row["limits"], {"cores": 4})
        self.assertEqual(row["changed_limits"], {"cores": 6})
        cores = {price["type"]: price for price in row["prices"]}["cores"]
        self.assertEqual(cores["billing_type"], BillingTypes.LIMIT)
        # 4, then 6, cores at 1 a day for 31 days.
        self.assertEqual(Decimal(cores["current"]), Decimal("124.00"))
        self.assertEqual(Decimal(cores["changed"]), Decimal("186.00"))
        self.assertEqual(Decimal(cores["difference"]), Decimal("62.00"))
        self.assertEqual(Decimal(row["difference"]), Decimal("62.00"))

    def test_removed_resource_costs_nothing_after(self):
        response = self.post([{"action": "remove", "resource": self.vm.uuid.hex}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.resources(response)["kp-web-1"]
        self.assertEqual(row["status"], estimate.REMOVED)
        self.assertEqual(Decimal(row["changed"]), 0)
        self.assertEqual(Decimal(row["difference"]), Decimal("-24.80"))
        self.assertEqual(
            response.data["environment_monthly"],
            {"current": "24.80", "changed": "0.00", "difference": "-24.80"},
        )

    def test_added_planned_component_is_listed_with_its_change(self):
        lb = factories.ComponentFactory(
            environment=self.environment,
            name="lb",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.ha,
        )
        response = self.post(
            [
                {"action": "remove", "resource": self.vm.uuid.hex},
                {"action": "add", "component": lb.uuid.hex},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.resources(response)["lb"]
        self.assertIsNone(row["uuid"])
        self.assertEqual(row["change_index"], 1)
        self.assertEqual(row["status"], estimate.ADDED)
        self.assertEqual(row["component_uuid"], lb.uuid.hex)
        self.assertIsNone(row["plan_uuid"])
        self.assertEqual(row["changed_plan_uuid"], self.ha.uuid.hex)
        self.assertEqual(Decimal(row["current"]), 0)
        self.assertEqual(Decimal(row["changed"]), Decimal("99.20"))
        # The removed VM's 24.80 against the added 99.20.
        self.assertEqual(
            response.data["environment_monthly"],
            {"current": "24.80", "changed": "99.20", "difference": "74.40"},
        )

    def test_plan_without_prices_is_marked_unpriced(self):
        free = self._plan(
            self.small.offering,
            "Free",
            [("vm", BillingTypes.FIXED, "0"), ("setup", BillingTypes.ONE_TIME, "9")],
        )
        usage = marketplace_factories.OfferingComponentFactory(
            offering=self.small.offering,
            type="traffic",
            name="Traffic",
            measured_unit="GB",
            billing_type=BillingTypes.USAGE,
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.small, component=usage, price=Decimal("0.10")
        )
        resources_models.Resource.objects.filter(pk=self.vm.pk).update(plan=free)
        response = self.post([])
        row = self.resources(response)["kp-web-1"]
        # A one-time fee is not a monthly price.
        self.assertTrue(row["unpriced"])
        self.assertEqual(row["usage_components"], [])
        response = self.post(
            [
                {
                    "action": "switch",
                    "resource": self.vm.uuid.hex,
                    "plan": self.small.uuid.hex,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.resources(response)["kp-web-1"]
        # Priced on the plan it moves to.
        self.assertFalse(row["unpriced"])
        self.assertEqual(
            [
                (item["type"], item["name"], item["measured_unit"])
                for item in row["usage_components"]
            ],
            [("traffic", "Traffic", "GB")],
        )
        self.assertEqual(
            Decimal(row["usage_components"][0]["unit_price"]), Decimal("0.10")
        )

    def test_refused_change_names_its_position(self):
        response = self.post(
            [
                {"action": "remove", "resource": self.vm.uuid.hex},
                {"action": "remove", "resource": self.other.uuid.hex},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(str(response.data["change_index"]), "1")

    def test_project_member_gets_no_figures_beyond_their_projects(self):
        self.another_project()
        self.environment.project = None
        self.environment.save()
        # Limited to the member's project, so its connections stay visible.
        self.web.selector = {**self.web.selector, "project_uuid": self.project.uuid.hex}
        self.web.save()
        db = factories.ComponentFactory(
            environment=self.environment,
            name="db",
            selector={"type": "resource", "name_glob": "far-*"},
        )
        with self.captureOnCommitCallbacks(execute=True):
            bindings.sync_environment(self.environment)
        self.assertTrue(db.bindings.filter(resource=self.far).exists())
        # The owner sees both, and the organization's other resources.
        response = self.post([])
        self.assertEqual(set(self.resources(response)), {"kp-web-1", "far-db"})
        self.assertEqual(
            Decimal(response.data["environment_monthly"]["current"]), Decimal("49.60")
        )
        self.assertIsNotNone(response.data["other_resources_monthly_difference"])
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(set(self.resources(response)), {"kp-web-1"})
        self.assertIsNone(response.data["environment_monthly"])
        self.assertIsNone(response.data["environment_yearly"])
        self.assertIsNone(response.data["other_resources_monthly_difference"])
        self.assertNotIn("far-db", str(response.data))
        self.assertNotIn(db.uuid.hex, str(response.data))

    def test_project_member_is_not_shown_resources_of_hidden_components(self):
        # The web component also binds a resource of another project, so a
        # member is told its name only, and none of its resources.
        self.another_project()
        self.environment.project = None
        self.environment.save()
        factories.BindingFactory(
            component=self.web, resource=self.far, resource_uuid=self.far.uuid.hex
        )
        self.client.force_authenticate(self.fixture.member)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["resources"], [])
