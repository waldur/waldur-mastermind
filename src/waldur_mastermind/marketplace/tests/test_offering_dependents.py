from types import SimpleNamespace
from unittest import mock

from rest_framework import status, test

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.common.mixins import UnitPriceMixin
from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import offering_dependents
from waldur_mastermind.marketplace.tests import factories

Changes = dependents.Changes


class PreviewedChangesTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.fixture.staff)

    def preview(self, change):
        return self.client.get(
            factories.OfferingFactory.get_url(self.offering, "dependents"),
            {"change": change},
        )

    def test_previewed_changes_are_changes(self):
        changes = {value for key, value in vars(Changes).items() if key.isupper()}
        self.assertLessEqual(set(dependents.PREVIEWED), changes)

    def test_changes_refused_where_requested_are_not_previewed(self):
        for change in (
            Changes.BILLING_MODE_SWITCHED,
            Changes.PLAN_UNIT_CHANGED,
            Changes.OPTION_UNPAIRED,
        ):
            response = self.preview(change)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, change)

    def test_deletion_restricted_by_live_resources_is_previewed(self):
        self.offering.plugin_options = {"restrict_deletion_with_active_resources": True}
        self.offering.save()
        factories.ResourceFactory(offering=self.offering, state=ResourceStates.OK)

        response = self.preview(Changes.OFFERING_DELETED)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        (dependent,) = response.data
        self.assertTrue(dependent["blocks_staff"])

    def test_deletion_without_restriction_is_not_refused(self):
        factories.ResourceFactory(offering=self.offering, state=ResourceStates.OK)

        response = self.preview(Changes.OFFERING_DELETED)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])


class ResourcesProviderTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory()
        self.plan = factories.PlanFactory(offering=self.offering)

    def resource(self, **kwargs):
        return factories.ResourceFactory(
            offering=self.offering, plan=self.plan, **kwargs
        )

    def test_billing_mode_is_switched_while_resources_are_being_created(self):
        self.resource(state=ResourceStates.CREATING)
        self.resource(state=ResourceStates.TERMINATED)

        self.assertIsNone(
            offering_dependents.provider(Changes.BILLING_MODE_SWITCHED, self.offering)
        )

    def test_billing_mode_is_not_switched_under_resources_past_creation(self):
        self.resource(state=ResourceStates.OK)

        dependent = offering_dependents.provider(
            Changes.BILLING_MODE_SWITCHED, self.offering
        )

        self.assertTrue(dependent.blocks_staff)

    def test_unit_of_an_unused_plan_changes(self):
        self.assertIsNone(
            offering_dependents.provider(Changes.PLAN_UNIT_CHANGED, self.plan)
        )

    def test_unit_of_a_plan_terminated_resources_used_does_not_change(self):
        self.resource(state=ResourceStates.TERMINATED)

        dependent = offering_dependents.provider(Changes.PLAN_UNIT_CHANGED, self.plan)

        self.assertTrue(dependent.blocks_staff)

    def test_option_holding_ordered_values_is_unpaired(self):
        self.resource(options={"ram": "4"}, attributes={"ram": "4"})

        self.assertIsNone(
            offering_dependents.provider(
                Changes.OPTION_UNPAIRED,
                dependents.OfferingOption(self.offering, "ram"),
            )
        )

    def test_option_holding_a_changed_value_is_not_unpaired(self):
        self.resource(options={"ram": "8"}, attributes={"ram": "4"})
        self.resource(
            options={"ram": "8"},
            attributes={"ram": "4"},
            state=ResourceStates.TERMINATED,
        )

        dependent = offering_dependents.provider(
            Changes.OPTION_UNPAIRED, dependents.OfferingOption(self.offering, "ram")
        )

        self.assertIn("1 resource(s)", dependent.summary)


class RefusalsTest(test.APITestCase):
    """A provider that refuses everyone but staff lets staff through."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.plan = factories.PlanFactory(
            offering=self.offering, unit=UnitPriceMixin.Units.PER_MONTH
        )

        def provider(change, obj, user):
            if change == Changes.PLAN_UNIT_CHANGED:
                return dependents.Dependent("A call bills by it.", blocks=True)

        patcher = mock.patch.object(dependents, "_providers", [provider])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_refusals_follow_the_user(self):
        staff = SimpleNamespace(is_staff=True)
        owner = SimpleNamespace(is_staff=False)

        self.assertEqual(
            dependents.refusals(Changes.PLAN_UNIT_CHANGED, self.plan, staff), []
        )
        self.assertEqual(
            len(dependents.refusals(Changes.PLAN_UNIT_CHANGED, self.plan, owner)), 1
        )
        self.assertEqual(
            len(dependents.refusals(Changes.PLAN_UNIT_CHANGED, self.plan)), 1
        )

    def test_staff_changes_the_unit_through_the_api(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.patch(
            factories.PlanFactory.get_url(self.plan),
            {"unit": UnitPriceMixin.Units.PER_DAY},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.unit, UnitPriceMixin.Units.PER_DAY)
