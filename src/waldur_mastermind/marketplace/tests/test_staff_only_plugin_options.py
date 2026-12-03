"""Every staff-only plugin option is refused from non-staff on every path that
writes plugin options: offering create, update_integration, and import of a new
offering or over an existing one."""

import yaml
from django.urls import reverse
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    SUPPORT_OFFERING,
    LimitDecreasePolicies,
)
from waldur_mastermind.marketplace.tests import factories

# A value that differs from what an offering without the option has. A key
# added to STAFF_ONLY_PLUGIN_OPTIONS needs one here, so that it is tested.
CHANGED_VALUES = {
    "disabled_resource_actions": ["terminate"],
    "auto_approve_for_roles": [RoleEnum.PROJECT_MANAGER.value],
    "disable_grace_period": True,
    "grace_period_days": 5,
    "resource_expiration_reminders": [3],
    "include_purchase_orders_in_operator_report": True,
    "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM,
}


class StaffOnlyPluginOptionsListTest(test.APISimpleTestCase):
    def test_every_staff_only_option_is_tested(self):
        self.assertEqual(
            set(CHANGED_VALUES), set(catalog_serializers.STAFF_ONLY_PLUGIN_OPTIONS)
        )


class StaffOnlyPluginOptionsWritePathsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        ProjectRole.MANAGER  # materialize the role so name validation passes
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        # Importing over an offering also takes what updating it takes.
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.customer = self.fixture.customer
        factories.ServiceProviderFactory(customer=self.customer)
        self.category = factories.CategoryFactory()

    def create(self, plugin_options, name="New offering"):
        return self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": name,
                "category": factories.CategoryFactory.get_url(self.category),
                "customer": structure_factories.CustomerFactory.get_url(self.customer),
                "type": SUPPORT_OFFERING,
                "plans": [{"name": "Small"}],
                "plugin_options": plugin_options,
            },
            format="json",
        )

    def import_offering(self, name, plugin_options, overwrite=False):
        document = {
            "offering": {"name": name, "type": SUPPORT_OFFERING},
            "plugin_options": plugin_options,
        }
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "overwrite_existing": overwrite,
                "offering_data": yaml.safe_dump(document),
            },
        )

    def existing_offering(self, name="Existing offering"):
        # A draft, which a provider may change while offering management is
        # left to staff.
        return factories.OfferingFactory(
            customer=self.customer,
            category=self.category,
            name=name,
            state=models.Offering.States.DRAFT,
        )

    def assert_refused(self, response):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("plugin_options", response.data)

    def test_owner_cannot_create_an_offering_with_a_staff_only_option(self):
        self.client.force_authenticate(self.fixture.owner)
        for name, value in CHANGED_VALUES.items():
            with self.subTest(option=name):
                self.assert_refused(self.create({name: value}, name=name))
                self.assertFalse(models.Offering.objects.filter(name=name).exists())

    def test_owner_cannot_change_a_staff_only_option_by_update_integration(self):
        offering = self.existing_offering()
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(offering, "update_integration")
        for name, value in CHANGED_VALUES.items():
            with self.subTest(option=name):
                response = self.client.post(
                    url, {"plugin_options": {name: value}}, format="json"
                )
                self.assert_refused(response)
                offering.refresh_from_db()
                self.assertNotIn(name, offering.plugin_options)

    def test_owner_cannot_import_a_new_offering_with_a_staff_only_option(self):
        self.client.force_authenticate(self.fixture.owner)
        for name, value in CHANGED_VALUES.items():
            with self.subTest(option=name):
                self.assert_refused(self.import_offering(name, {name: value}))
                self.assertFalse(models.Offering.objects.filter(name=name).exists())

    def test_owner_cannot_import_a_staff_only_option_over_an_offering(self):
        offering = self.existing_offering()
        self.client.force_authenticate(self.fixture.owner)
        for name, value in CHANGED_VALUES.items():
            with self.subTest(option=name):
                response = self.import_offering(
                    offering.name, {name: value}, overwrite=True
                )
                self.assert_refused(response)
                offering.refresh_from_db()
                self.assertNotIn(name, offering.plugin_options)

    def test_staff_can_create_an_offering_with_staff_only_options(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.create({"disabled_resource_actions": ["terminate"]})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(uuid=response.data["uuid"])
        self.assertEqual(
            offering.plugin_options["disabled_resource_actions"], ["terminate"]
        )

    def test_owner_can_create_an_offering_with_no_disabled_actions(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.create({"disabled_resource_actions": []})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_owner_can_resend_the_stored_disabled_actions(self):
        offering = self.existing_offering()
        offering.plugin_options = {"disabled_resource_actions": ["terminate"]}
        offering.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.OfferingFactory.get_url(offering, "update_integration"),
            {"plugin_options": {"disabled_resource_actions": ["terminate"]}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @override_config(PAT_ENABLED=True)
    def test_staff_token_without_staff_scope_cannot_create_with_disabled_actions(
        self,
    ):
        staff = structure_factories.UserFactory(is_staff=True)
        self.customer.add_user(staff, CustomerRole.OWNER)
        use_pat(self.client, staff, PermissionEnum.CREATE_OFFERING.value)
        self.assert_refused(self.create({"disabled_resource_actions": ["terminate"]}))
