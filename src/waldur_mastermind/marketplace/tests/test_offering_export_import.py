import base64
import copy
import textwrap
from decimal import Decimal
from typing import Any
from unittest import mock

import yaml
from ddt import data, ddt
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.db.models.fields.files import FieldFile
from django.urls import reverse
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.test_personal_access_tokens import _create_pat
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.permissions.tests import factories as permission_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import exporting as catalog_exporting
from waldur_mastermind.marketplace.catalog import offering_checks
from waldur_mastermind.marketplace.catalog.serializers import (
    ExportImportOfferingSerializer,
)
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    LEGACY_SITE_AGENT_OFFERING,
    SITE_AGENT_OFFERING,
    BillingTypes,
    LimitPeriods,
)
from waldur_mastermind.marketplace.import_fields import (
    COMPONENT_IMPORT_FIELDS,
    OFFERING_IMPORT_FIELDS,
    PLAN_COMPONENT_IMPORT_FIELDS,
    PLAN_IMPORT_FIELDS,
    TERMS_OF_SERVICE_IMPORT_FIELDS,
)
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.tests.test_derived_limits import (
    PAIRED_RESOURCE_OPTIONS,
)


def make_service_provider(customer):
    """Imports create offerings for service providers only."""
    if not models.ServiceProvider.objects.filter(customer=customer).exists():
        factories.ServiceProviderFactory(customer=customer)


@ddt
class OfferingExportImportTestCase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        make_service_provider(self.customer)
        self.project = self.fixture.project
        self.user = self.fixture.owner
        # Create a category for tests since MarketplaceFixture doesn't provide one
        self.category = factories.CategoryFactory(title="Test Category")
        # Update the fixture offering to use our category
        self.fixture.offering.category = self.category
        self.fixture.offering.save()
        # Ensure user has permission to manage the offering
        self.fixture.offering.customer = self.customer
        self.fixture.offering.save()
        # Add user as customer owner to have permission to create offerings
        self.customer.add_user(self.user, CustomerRole.OWNER)
        # Add CREATE_OFFERING permission to CustomerRole.OWNER for import tests
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        # Owners may read secret options, as permissions.yaml grants them.
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        # Also add as offering manager to have export permissions
        self.fixture.offering.add_user(self.user, OfferingRole.MANAGER)

    def test_export_offering_with_all_components(self):
        """Test exporting offering with all connected components."""
        self.client.force_authenticate(self.user)

        # Create offering with all related components
        offering = self.fixture.offering

        # Use existing component from fixture
        component = offering.components.first()
        if component:
            # Update the existing component to have meaningful values for testing
            component.name = "CPU"
            component.billing_type = "usage"
            component.measured_unit = "hours"
            component.save()

        # Add plan
        plan = factories.PlanFactory(offering=offering)
        factories.PlanComponentFactory(plan=plan, component=component, price=10)

        # Add screenshot
        factories.ScreenshotFactory(offering=offering)

        # Add file
        factories.OfferingFileFactory(offering=offering)

        # Add endpoint manually since factory doesn't exist
        models.OfferingAccessEndpoint.objects.create(
            offering=offering, name="Test API", url="https://api.test.com"
        )

        url = factories.OfferingFactory.get_url(offering, "export_offering")
        response = self.client.post(
            url,
            {
                "include_components": True,
                "include_plans": True,
                "include_screenshots": True,
                "include_files": True,
                "include_endpoints": True,
                "include_attributes": True,
                "include_options": True,
                "include_resource_options": True,
                "include_plugin_options": True,
                "include_secret_options": False,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Get structured response data
        export_data = response.data["export_data"]

        # Verify offering data
        self.assertEqual(export_data["offering"]["name"], offering.name)
        self.assertEqual(export_data["offering"]["type"], offering.type)
        self.assertEqual(export_data["offering"]["state"], offering.get_state_display())
        self.assertEqual(
            export_data["offering"]["category_name"], offering.category.title
        )

        # Verify components (fixture creates multiple components)
        self.assertGreaterEqual(len(export_data["components"]), 1)
        # Find the CPU component we updated
        cpu_component = next(
            (c for c in export_data["components"] if c["type"] == component.type), None
        )
        assert cpu_component is not None
        self.assertEqual(cpu_component["name"], component.name)

        # Verify plans (fixture may create additional plans)
        self.assertGreaterEqual(len(export_data["plans"]), 1)
        # Find the specific plan we created for this test
        test_plan = next(
            (p for p in export_data["plans"] if p["name"] == plan.name), None
        )
        assert test_plan is not None
        self.assertGreaterEqual(len(test_plan["components"]), 1)

        # Verify other components are present
        self.assertIn("screenshots", export_data)
        self.assertIn("files", export_data)
        self.assertIn("endpoints", export_data)

        # Verify exported components list
        exported_components = response.data["exported_components"]
        self.assertIn(component.type, exported_components)  # Use actual component type
        self.assertIn("plans", exported_components)
        self.assertIn("screenshots", exported_components)
        self.assertIn("files", exported_components)
        self.assertIn("endpoints", exported_components)

    def test_export_offering_selective_components(self):
        """Test exporting offering with selective components."""
        self.client.force_authenticate(self.user)

        offering = self.fixture.offering
        # Use existing components from fixture
        component = offering.components.first()
        if not component:
            factories.OfferingComponentFactory(offering=offering)
        plan = offering.plans.first()
        if not plan:
            factories.PlanFactory(offering=offering)

        url = factories.OfferingFactory.get_url(offering, "export_offering")
        response = self.client.post(
            url,
            {
                "include_components": True,
                "include_plans": False,
                "include_screenshots": False,
                "include_files": False,
                "include_endpoints": False,
                "include_secret_options": False,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        export_data = response.data["export_data"]

        # Should have components but not plans
        self.assertIn("components", export_data)
        self.assertNotIn("plans", export_data)
        self.assertNotIn("screenshots", export_data)

        # Should not include secret options
        self.assertNotIn("secret_options", export_data)

    def test_export_offering_includes_secret_options(self):
        """Test exporting offering with secret options when explicitly requested."""
        self.client.force_authenticate(self.user)

        offering = self.fixture.offering
        offering.secret_options = {"api_key": "secret123"}
        offering.save()

        url = factories.OfferingFactory.get_url(offering, "export_offering")
        response = self.client.post(
            url,
            {
                "include_secret_options": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        export_data = response.data["export_data"]
        self.assertEqual(export_data["secret_options"], {"api_key": "secret123"})

    def _offering_manager_without_integration_permission(self):
        user = structure_fixtures.UserFixture().user
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        OfferingRole.MANAGER.delete_permission(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION
        )
        self.fixture.offering.add_user(user, OfferingRole.MANAGER)
        self.fixture.offering.secret_options = {"api_key": "secret123"}
        self.fixture.offering.save()
        return user

    def test_export_of_secret_options_needs_the_integration_permission(self):
        self.client.force_authenticate(
            self._offering_manager_without_integration_permission()
        )
        url = factories.OfferingFactory.get_url(
            self.fixture.offering, "export_offering"
        )

        response = self.client.post(url, {"include_secret_options": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("secret_options", response.data["export_data"])
        self.assertNotIn("secret123", str(response.data))

        response = self.client.post(url, {"include_secret_options": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("secret_options", response.data["export_data"])

    def test_export_of_secret_options_with_the_integration_permission(self):
        user = self._offering_manager_without_integration_permission()
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        self.client.force_authenticate(user)
        url = factories.OfferingFactory.get_url(
            self.fixture.offering, "export_offering"
        )
        response = self.client.post(url, {"include_secret_options": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["export_data"]["secret_options"], {"api_key": "secret123"}
        )

    def test_export_offering_permission_denied_for_unauthorized_user(self):
        """Test that unauthorized users cannot export offerings."""
        unauthorized_user = structure_fixtures.UserFixture().user
        self.client.force_authenticate(unauthorized_user)

        url = factories.OfferingFactory.get_url(
            self.fixture.offering, "export_offering"
        )
        response = self.client.post(url, {})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_import_offering_creates_new_offering(self):
        """Test importing offering creates a new offering with all components."""
        self.client.force_authenticate(self.user)

        # Prepare import data
        import_data = {
            "offering": {
                "name": "Imported Test Offering",
                "description": "Description of imported offering",
                "type": "TEST_TYPE",
                "shared": True,
                "billable": True,
                "state": "Draft",
                "category_name": self.category.title,
                "attributes": {"key": "value"},
                "options": {"form": "data"},
                "resource_options": {"resource": "data"},
                "plugin_options": {"plugin": "data"},
            },
            "components": [
                {
                    "type": "cpu",
                    "name": "CPU",
                    "description": "CPU component",
                    "billing_type": "usage",
                    "measured_unit": "hours",
                    "unit_factor": 1.0,
                    "article_code": "CPU001",
                }
            ],
            "plans": [
                {
                    "name": "Basic Plan",
                    "description": "Basic plan description",
                    "unit_price": 10.0,
                    "unit": "month",
                    "components": [
                        {"component_type": "cpu", "amount": 2, "price": 5.0}
                    ],
                }
            ],
            "endpoints": [{"name": "API Endpoint", "url": "https://api.example.com"}],
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_components": True,
                "import_plans": True,
                "import_endpoints": True,
                "overwrite_existing": False,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify offering was created
        offering = models.Offering.objects.get(name="Imported Test Offering")
        self.assertEqual(offering.description, "Description of imported offering")
        self.assertEqual(offering.type, "TEST_TYPE")
        self.assertEqual(offering.customer, self.customer)
        self.assertEqual(offering.category, self.category)
        self.assertEqual(offering.state, models.Offering.States.DRAFT)
        self.assertEqual(offering.attributes, {"key": "value"})

        # Verify components were created
        self.assertEqual(offering.components.count(), 1)
        component = offering.components.first()
        self.assertEqual(component.type, "cpu")
        self.assertEqual(component.name, "CPU")

        # Verify plans were created
        self.assertEqual(offering.plans.count(), 1)
        plan = offering.plans.first()
        self.assertEqual(plan.name, "Basic Plan")
        self.assertEqual(plan.components.count(), 1)

        # Verify endpoints were created
        self.assertEqual(offering.endpoints.count(), 1)
        endpoint = offering.endpoints.first()
        self.assertEqual(endpoint.name, "API Endpoint")

        # Verify response data
        self.assertEqual(
            response.data["imported_offering_name"], "Imported Test Offering"
        )
        self.assertIn("cpu", response.data["imported_components"])
        self.assertIn("plans", response.data["imported_components"])
        self.assertIn("endpoints", response.data["imported_components"])

    def test_import_refuses_endpoint_outside_the_allowed_domains(self):
        self.client.force_authenticate(self.user)
        service_provider = models.ServiceProvider.objects.get(customer=self.customer)
        service_provider.allowed_domains = ["provider.example"]
        service_provider.save()
        import_data = {
            "offering": {
                "name": "Imported Endpoint Offering",
                "type": "TEST_TYPE",
                "category_name": self.category.title,
            },
            "endpoints": [{"name": "API", "url": "https://attacker.example/"}],
        }
        response = self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_endpoints": True,
                "offering_data": yaml.safe_dump(import_data),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("endpoints[0].url", str(response.data))
        self.assertFalse(
            models.Offering.objects.filter(name="Imported Endpoint Offering").exists()
        )

    def test_import_offering_updates_existing_offering(self):
        """Test importing offering updates existing offering when overwrite is enabled."""
        self.client.force_authenticate(self.user)

        # Create existing offering. Overwriting takes the permission to update
        # it, which an owner holds on a draft.
        existing_offering = factories.OfferingFactory(
            customer=self.customer,
            name="Existing Offering",
            description="Old description",
            state=models.Offering.States.DRAFT,
            type=BASIC_OFFERING,
        )

        import_data = {
            "offering": {
                "name": "Existing Offering",
                "description": "Updated description",
                "type": SITE_AGENT_OFFERING,
            }
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "overwrite_existing": True,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify offering was updated
        existing_offering.refresh_from_db()
        self.assertEqual(existing_offering.description, "Updated description")
        self.assertEqual(existing_offering.type, SITE_AGENT_OFFERING)

    def test_import_refuses_a_type_change_the_offering_api_refuses(self):
        # As change_offering_type: basic and site-agent offerings swap types,
        # no other change is made by an import either.
        self.client.force_authenticate(self.user)
        existing_offering = factories.OfferingFactory(
            customer=self.customer,
            name="Existing Offering",
            state=models.Offering.States.DRAFT,
            type=BASIC_OFFERING,
        )

        response = self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "overwrite_existing": True,
                "offering_data": yaml.safe_dump(
                    {"offering": {"name": "Existing Offering", "type": "OTHER"}}
                ),
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        existing_offering.refresh_from_db()
        self.assertEqual(existing_offering.type, BASIC_OFFERING)

    def test_import_offering_fails_when_existing_offering_and_no_overwrite(self):
        """Test import fails when offering exists and overwrite is disabled."""
        self.client.force_authenticate(self.user)

        # Create existing offering
        factories.OfferingFactory(customer=self.customer, name="Existing Offering")

        import_data = {
            "offering": {
                "name": "Existing Offering",
                "description": "Updated description",
            }
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "overwrite_existing": False,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already exists", str(response.data))

    def test_import_of_an_export_with_the_legacy_type_stores_the_canonical_one(self):
        self.client.force_authenticate(self.user)
        yaml_data = yaml.safe_dump(
            {"offering": {"name": "Legacy export", "type": LEGACY_SITE_AGENT_OFFERING}}
        )

        response = self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        offering = models.Offering.objects.get(name="Legacy export")
        self.assertEqual(offering.type, SITE_AGENT_OFFERING)

    def test_import_offering_always_creates_draft_state(self):
        """Test that all imported offerings are created in DRAFT state for security."""
        self.client.force_authenticate(self.user)

        import_data = {"offering": {"name": "State Test Offering", "state": "Active"}}

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        offering = models.Offering.objects.get(name="State Test Offering")
        # Always DRAFT state regardless of input data
        self.assertEqual(offering.state, models.Offering.States.DRAFT)

    def test_import_offering_terms_of_service_link_null_is_coerced_to_blank(self):
        """Handle case where `terms_of_service_link:` is null in YAML data."""
        self.client.force_authenticate(self.user)

        import_data = {
            "offering": {"name": "ToS Link Null Test"},
            "terms_of_service": [
                {
                    "terms_of_service": "# Sample Terms\n\nThis is the sample ...",
                    "terms_of_service_link": None,
                    "version": "1.0",
                    "is_active": True,
                    "requires_reconsent": False,
                    "grace_period_days": 60,
                }
            ],
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_terms_of_service": True,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        offering = models.Offering.objects.get(name="ToS Link Null Test")
        tos = offering.terms_of_service_configs.get()
        self.assertEqual(tos.terms_of_service_link, "")

    def test_import_offering_with_invalid_yaml(self):
        """Test import fails with invalid YAML data."""
        self.client.force_authenticate(self.user)

        invalid_yaml = "invalid: yaml: data: ["  # Invalid YAML

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": invalid_yaml,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid YAML data", str(response.data))

    def test_import_offering_with_missing_category_fallback(self):
        """Test import handles missing category with fallback."""
        self.client.force_authenticate(self.user)

        # Create another category to use as fallback
        factories.CategoryFactory()

        import_data = {
            "offering": {
                "name": "Category Test Offering",
                "category_name": "Non-existent Category Name",  # Non-existent name
            }
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                # Don't specify category, should fallback to first available
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Should have warning about category not found
        self.assertTrue(
            any(
                "Category with name" in warning and "not found" in warning
                for warning in response.data["warnings"]
            )
        )

    def test_import_offering_ambiguous_category_param_returns_400(self):
        """Ambiguous category title in the 'category' param -> 400, not 500."""
        self.client.force_authenticate(self.user)
        factories.CategoryFactory(title="Duplicate Title")
        factories.CategoryFactory(title="Duplicate Title")

        yaml_data = yaml.safe_dump({"offering": {"name": "Ambiguous Cat Offering"}})
        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": "Duplicate Title",
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Multiple categories", str(response.data))

    def test_import_offering_ambiguous_category_name_returns_400(self):
        """Ambiguous category title from offering_data.category_name -> 400, not 500."""
        self.client.force_authenticate(self.user)
        factories.CategoryFactory(title="Duplicate Title")
        factories.CategoryFactory(title="Duplicate Title")

        yaml_data = yaml.safe_dump(
            {
                "offering": {
                    "name": "Ambiguous Cat Name Offering",
                    "category_name": "Duplicate Title",
                }
            }
        )
        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Multiple categories", str(response.data))

    def test_import_offering_components_with_missing_components_in_plans(self):
        """Test import handles plan components referencing non-existent components."""
        self.client.force_authenticate(self.user)

        import_data = {
            "offering": {
                "name": "Component Warning Test",
            },
            "components": [{"type": "cpu", "name": "CPU"}],
            "plans": [
                {
                    "name": "Test Plan",
                    "components": [
                        {
                            "component_type": "memory",  # This component doesn't exist
                            "amount": 4,
                            "price": 10.0,
                        }
                    ],
                }
            ],
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Should have warning about missing component
        self.assertTrue(
            any(
                "Component type 'memory' not found" in warning
                for warning in response.data["warnings"]
            )
        )

    def test_import_offering_permission_denied_for_unauthorized_user(self):
        """Test that unauthorized users cannot import offerings."""
        unauthorized_user = structure_fixtures.UserFixture().user
        self.client.force_authenticate(unauthorized_user)

        import_data = {"offering": {"name": "Test"}}
        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml_data,
            },
        )

        # Unauthorized users should be denied permission to create offerings
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data("screenshots", "files")
    def test_import_offering_with_unimplemented_components(self, component_type):
        """Test import with components that are not fully implemented (screenshots, files)."""
        self.client.force_authenticate(self.user)

        import_data = {
            "offering": {"name": "Unimplemented Test"},
            component_type: [{"name": f"Test {component_type}"}],
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                f"import_{component_type}": True,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Should either succeed or have warnings about missing content
        # May have warnings about URL reference only or missing content
        if response.data["warnings"]:
            self.assertTrue(
                any(
                    "url reference only" in warning.lower()
                    or "without content" in warning.lower()
                    for warning in response.data["warnings"]
                )
            )

    def test_export_import_roundtrip(self):
        """Test that exported data can be successfully imported back."""
        self.client.force_authenticate(self.user)

        # Create offering with components
        offering = self.fixture.offering
        # Use existing components from fixture to avoid uniqueness constraint
        component = offering.components.first()
        if component:
            component.name = "CPU Core"
            component.save()
        plan = factories.PlanFactory(offering=offering, name="Standard Plan")
        factories.PlanComponentFactory(plan=plan, component=component)

        # Export the offering
        export_url = factories.OfferingFactory.get_url(offering, "export_offering")
        export_response = self.client.post(
            export_url,
            {
                "include_components": True,
                "include_plans": True,
                "include_secret_options": False,
            },
        )

        self.assertEqual(export_response.status_code, status.HTTP_200_OK)

        # Modify the exported data to create a new offering
        export_data = export_response.data["export_data"]
        export_data["offering"]["name"] = "Roundtrip Test Offering"
        modified_yaml = yaml.safe_dump(export_data)

        # Import the modified data
        import_url = reverse("marketplace-provider-offering-import-offering")
        import_response = self.client.post(
            import_url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_components": True,
                "import_plans": True,
                "offering_data": modified_yaml,
            },
        )

        self.assertEqual(import_response.status_code, status.HTTP_201_CREATED)

        # Verify the imported offering matches the original structure
        imported_offering = models.Offering.objects.get(name="Roundtrip Test Offering")
        self.assertGreaterEqual(imported_offering.components.count(), 1)
        self.assertGreaterEqual(imported_offering.plans.count(), 1)

        imported_component = imported_offering.components.first()
        self.assertEqual(imported_component.type, component.type)
        self.assertEqual(imported_component.name, "CPU Core")

        # Find the specific imported plan
        imported_plan = imported_offering.plans.filter(name="Standard Plan").first()
        self.assertIsNotNone(imported_plan)
        self.assertGreaterEqual(imported_plan.components.count(), 1)

    def test_import_offering_category_override(self):
        """Test that explicit category parameter overrides category from export data."""
        self.client.force_authenticate(self.user)

        # Create two categories
        export_category = self.category
        override_category = factories.CategoryFactory(title="Override Category")

        import_data = {
            "offering": {
                "name": "Category Override Test",
                "description": "Testing category override",
                "category_name": export_category.title,  # Category from export
            }
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": override_category.title,  # Explicit category parameter
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the offering was created with the override category, not the export category
        offering = models.Offering.objects.get(name="Category Override Test")
        self.assertEqual(offering.category, override_category)
        self.assertNotEqual(offering.category, export_category)

    def test_import_offering_uses_export_category_when_no_override(self):
        """Test that export category is used when no explicit category is provided."""
        self.client.force_authenticate(self.user)

        # Create a different category for export
        export_category = factories.CategoryFactory(title="Export Category")

        import_data = {
            "offering": {
                "name": "Export Category Test",
                "description": "Testing export category usage",
                "category_name": export_category.title,
            }
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                # No explicit category provided - should use export category
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the offering was created with the export category
        offering = models.Offering.objects.get(name="Export Category Test")
        self.assertEqual(offering.category, export_category)

    def test_export_offering_includes_base64_content(self):
        """Test that exported offerings include base64 encoded file content."""
        self.client.force_authenticate(self.user)

        offering = self.fixture.offering

        # Create a screenshot with actual image content
        factories.ScreenshotFactory(offering=offering)

        # Create a file with actual content
        factories.OfferingFileFactory(offering=offering)

        url = factories.OfferingFactory.get_url(offering, "export_offering")
        response = self.client.post(
            url,
            {
                "include_screenshots": True,
                "include_files": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        export_data = response.data["export_data"]

        # Check screenshots have base64 content or fallback URL
        if export_data.get("screenshots"):
            screenshot_data = export_data["screenshots"][0]
            # Should have either base64 content or fallback URL
            self.assertTrue(
                "image_content" in screenshot_data or "image_url" in screenshot_data
            )
            if "image_content" in screenshot_data:
                # Verify it's valid base64
                self.assertIsInstance(screenshot_data["image_content"], str)
                self.assertIn("content_type", screenshot_data)
                self.assertIn("image_filename", screenshot_data)

        # Check files have base64 content or fallback URL
        if export_data.get("files"):
            file_data = export_data["files"][0]
            # Should have either base64 content or fallback URL
            self.assertTrue("file_content" in file_data or "file_url" in file_data)
            if "file_content" in file_data:
                # Verify it's valid base64
                self.assertIsInstance(file_data["file_content"], str)
                self.assertIn("content_type", file_data)
                self.assertIn("filename", file_data)

    def test_import_offering_with_secret_options(self):
        """Test importing offering with secret_options when explicitly requested."""
        self.client.force_authenticate(self.user)

        # Prepare import data with secret_options at the top level (not inside offering)
        # This matches the export format where secret_options is a sibling of "offering"
        import_data = {
            "offering": {
                "name": "Secret Options Test Offering",
                "description": "Testing secret options import",
                "type": "TEST_TYPE",
            },
            "secret_options": {
                "create": "create_script_content",
                "update": "update_script_content",
                "environ": [{"name": "API_KEY", "value": "secret123"}],
            },
            "plugin_options": {"auto_approve_remote_orders": True},
            "resource_options": {"resource_key": "resource_value"},
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_secret_options": True,
                "import_plugin_options": True,
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify offering was created with secret_options
        offering = models.Offering.objects.get(name="Secret Options Test Offering")
        self.assertEqual(
            offering.secret_options,
            {
                "create": "create_script_content",
                "update": "update_script_content",
                "environ": [{"name": "API_KEY", "value": "secret123"}],
            },
        )
        self.assertEqual(offering.plugin_options, {"auto_approve_remote_orders": True})
        self.assertEqual(offering.resource_options, {"resource_key": "resource_value"})

    def test_import_offering_secret_options_not_imported_by_default(self):
        """Test that secret_options are NOT imported by default (import_secret_options=False)."""
        self.client.force_authenticate(self.user)

        import_data = {
            "offering": {
                "name": "No Secret Options Test",
                "description": "Testing secret options not imported by default",
            },
            "secret_options": {"should": "not be imported"},
        }

        yaml_data = yaml.safe_dump(import_data)

        url = reverse("marketplace-provider-offering-import-offering")
        response = self.client.post(
            url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                # import_secret_options defaults to False
                "offering_data": yaml_data,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify offering was created WITHOUT secret_options
        offering = models.Offering.objects.get(name="No Secret Options Test")
        self.assertEqual(offering.secret_options, {})

    def test_export_import_roundtrip_with_secret_options(self):
        """Test that exported secret_options can be successfully imported back."""
        self.client.force_authenticate(self.user)

        # Create offering with secret_options
        offering = self.fixture.offering
        offering.secret_options = {
            "create": "create_script",
            "terminate": "terminate_script",
            "environ": [{"name": "SECRET_KEY", "value": "test123"}],
        }
        offering.plugin_options = {"auto_approve_remote_orders": True}
        offering.resource_options = {"resource": "config"}
        offering.save()

        # Export the offering with secret_options
        export_url = factories.OfferingFactory.get_url(offering, "export_offering")
        export_response = self.client.post(
            export_url,
            {
                "include_components": True,
                "include_secret_options": True,
                "include_plugin_options": True,
                "include_resource_options": True,
            },
        )

        self.assertEqual(export_response.status_code, status.HTTP_200_OK)

        # Verify export contains secret_options
        export_data = export_response.data["export_data"]
        self.assertEqual(export_data["secret_options"], offering.secret_options)
        self.assertEqual(export_data["plugin_options"], offering.plugin_options)
        self.assertEqual(export_data["resource_options"], offering.resource_options)

        # Modify the exported data to create a new offering
        export_data["offering"]["name"] = "Roundtrip Secret Options Test"
        modified_yaml = yaml.safe_dump(export_data)

        # Import the modified data with secret_options
        import_url = reverse("marketplace-provider-offering-import-offering")
        import_response = self.client.post(
            import_url,
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "import_secret_options": True,
                "import_plugin_options": True,
                "offering_data": modified_yaml,
            },
        )

        self.assertEqual(import_response.status_code, status.HTTP_201_CREATED)

        # Verify the imported offering has the correct secret_options
        imported_offering = models.Offering.objects.get(
            name="Roundtrip Secret Options Test"
        )
        self.assertEqual(
            imported_offering.secret_options,
            {
                "create": "create_script",
                "terminate": "terminate_script",
                "environ": [{"name": "SECRET_KEY", "value": "test123"}],
            },
        )
        self.assertEqual(
            imported_offering.plugin_options, {"auto_approve_remote_orders": True}
        )
        self.assertEqual(imported_offering.resource_options, {"resource": "config"})


def _replace_blank_with_null(value):
    """Mirror exporters that write an empty string as a bare YAML key (null)."""
    if isinstance(value, dict):
        return {k: _replace_blank_with_null(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_blank_with_null(v) for v in value]
    return None if value == "" else value


@ddt
class OfferingImportNullAndInvalidValuesTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        make_service_provider(self.customer)
        self.user = self.fixture.owner
        self.category = factories.CategoryFactory(title="Null Test Category")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        self.client.force_authenticate(self.user)

    def _import(self, offering_data, **params):
        if not isinstance(offering_data, str):
            offering_data = yaml.safe_dump(offering_data)
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": offering_data,
                **params,
            },
        )

    def _full_import_data(self, name, value):
        """Import data where every imported field of every section is `value`."""
        return {
            "offering": {**{f: value for f in OFFERING_IMPORT_FIELDS}, "name": name},
            "components": [
                {"type": "cpu", **{f: value for f in COMPONENT_IMPORT_FIELDS}},
            ],
            "plans": [
                {
                    "name": "Basic",
                    **{f: value for f in PLAN_IMPORT_FIELDS},
                    "components": [
                        {
                            "component_type": "cpu",
                            **{f: value for f in PLAN_COMPONENT_IMPORT_FIELDS},
                        }
                    ],
                }
            ],
            "endpoints": [{"name": "Portal", "url": value}],
            "screenshots": [{"name": "Screen", "description": value}],
            "terms_of_service": [{f: value for f in TERMS_OF_SERVICE_IMPORT_FIELDS}],
        }

    def test_component_with_bare_measured_unit_key_is_imported(self):
        offering_data = textwrap.dedent(
            """
            offering:
              name: Bare Key Offering
            components:
            - type: max_k8s_node_count
              name: Maximal number of user K8s nodes
              measured_unit:
            """
        )

        response = self._import(offering_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        component = models.OfferingComponent.objects.get(
            offering__name="Bare Key Offering", type="max_k8s_node_count"
        )
        self.assertEqual(component.measured_unit, "")

    def test_increase_only_flag_survives_export_and_import(self):
        offering = factories.OfferingFactory(customer=self.customer)
        factories.OfferingComponentFactory(
            offering=offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
            limit_increase_only=True,
        )
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        offering.add_user(self.user, OfferingRole.MANAGER)
        response = self.client.post(
            factories.OfferingFactory.get_url(offering, "export_offering"),
            {"include_components": True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (exported,) = response.data["export_data"]["components"]
        self.assertTrue(exported["limit_increase_only"])

        response = self._import(
            {
                "offering": {"name": "Imported Increase Only"},
                "components": [{**exported}],
            }
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        component = models.OfferingComponent.objects.get(
            offering__name="Imported Increase Only", type="storage"
        )
        self.assertTrue(component.limit_increase_only)

    def test_spending_limits_survive_export_and_import(self):
        offering = factories.OfferingFactory(customer=self.customer)
        factories.OfferingComponentFactory(
            offering=offering,
            type="token_cost",
            billing_type=BillingTypes.USAGE,
            spending_limit_periods={
                "day": {},
                "month": {"default": 50, "maximum": 200},
            },
            default_limit=10,
            max_available_limit=500,
            min_value=1,
            max_value=1000,
        )
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        offering.add_user(self.user, OfferingRole.MANAGER)
        response = self.client.post(
            factories.OfferingFactory.get_url(offering, "export_offering"),
            {"include_components": True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (exported,) = response.data["export_data"]["components"]

        response = self._import(
            {"offering": {"name": "Imported Spending"}, "components": [exported]}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        component = models.OfferingComponent.objects.get(
            offering__name="Imported Spending", type="token_cost"
        )
        source = offering.components.get(type="token_cost")
        self.assertEqual(
            component.spending_limit_periods, source.spending_limit_periods
        )
        self.assertIn("month", component.spending_limit_periods)
        for name in ("default_limit", "max_available_limit", "min_value", "max_value"):
            self.assertEqual(getattr(component, name), getattr(source, name), name)

    def test_spending_limits_on_a_limit_component_are_refused(self):
        response = self._import(
            {
                "offering": {"name": "Bad Spending"},
                "components": [
                    {
                        "type": "cores",
                        "billing_type": BillingTypes.LIMIT.value,
                        "spending_limit_periods": {"month": {}},
                    }
                ],
            }
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("components[0].spending_limit_periods", response.data)
        self.assertFalse(models.Offering.objects.filter(name="Bad Spending").exists())

    def test_import_sets_backend_id(self):
        response = self._import(
            {"offering": {"name": "With Backend ID", "backend_id": "alpha"}}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            models.Offering.objects.get(name="With Backend ID").backend_id, "alpha"
        )

    @data(
        (models.Offering, OFFERING_IMPORT_FIELDS),
        (models.OfferingComponent, COMPONENT_IMPORT_FIELDS),
        (models.Plan, PLAN_IMPORT_FIELDS),
        (models.PlanComponent, PLAN_COMPONENT_IMPORT_FIELDS),
        (models.OfferingAccessEndpoint, ("url",)),
        (models.Screenshot, ("description",)),
        (models.OfferingTermsOfService, TERMS_OF_SERVICE_IMPORT_FIELDS),
    )
    def test_null_value_on_create_gives_model_default(self, case):
        model, field_names = case
        response = self._import(self._full_import_data("Null Offering", None))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="Null Offering")
        instance = {
            models.Offering: offering,
            models.OfferingComponent: offering.components.get(type="cpu"),
            models.Plan: offering.plans.get(name="Basic"),
            models.PlanComponent: models.PlanComponent.objects.get(
                plan__offering=offering
            ),
            models.OfferingAccessEndpoint: offering.endpoints.get(name="Portal"),
            models.Screenshot: offering.screenshots.get(name="Screen"),
            models.OfferingTermsOfService: offering.terms_of_service_configs.get(),
        }[model]
        for name in field_names:
            if model is models.Offering and name == "name":
                continue
            field = model._meta.get_field(name)
            with self.subTest(field=name):
                self.assertEqual(getattr(instance, name), field.get_default())
                # A text column without a model default becomes an empty string.
                if (
                    not field.null
                    and not field.has_default()
                    and field.get_internal_type()
                    in (
                        "CharField",
                        "TextField",
                        "URLField",
                    )
                ):
                    self.assertEqual(getattr(instance, name), "")

    def test_null_value_with_overwrite_existing_keeps_current_value(self):
        offering = factories.OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Existing Offering",
            description="Offering description",
            full_description="Full description",
            vendor_details="Vendor",
            getting_started="Getting started",
            integration_guide="Guide",
            type="Marketplace.Basic",
            shared=False,
            billable=False,
            country="EE",
            access_url="https://example.com",
            paused_reason="Maintenance",
            state=models.Offering.States.DRAFT,
        )
        component = factories.OfferingComponentFactory(
            offering=offering,
            type="cpu",
            name="CPU",
            description="Cores",
            billing_type=BillingTypes.USAGE,
            measured_unit="cores",
            unit_factor=4,
            limit_period=LimitPeriods.TOTAL,
            article_code="AC-1",
            backend_id="cpu-backend",
        )
        plan = factories.PlanFactory(
            offering=offering,
            name="Basic",
            description="Plan description",
            unit_price=7,
            unit=models.Plan.Units.PER_MONTH,
            archived=True,
            article_code="PL-1",
            backend_id="plan-backend",
        )
        plan_component = factories.PlanComponentFactory(
            plan=plan, component=component, amount=3, price=5
        )
        endpoint = models.OfferingAccessEndpoint.objects.create(
            offering=offering, name="Portal", url="https://portal.example.com"
        )
        screenshot = models.Screenshot.objects.create(
            offering=offering, name="Screen", description="Screen description"
        )
        instances = [offering, component, plan, plan_component, endpoint, screenshot]
        expected = {
            (type(instance), field.name): getattr(instance, field.attname)
            for instance in instances
            for field in instance._meta.concrete_fields
        }

        import_data = self._full_import_data("Existing Offering", None)
        del import_data["terms_of_service"]
        response = self._import(import_data, overwrite_existing=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for instance in instances:
            instance.refresh_from_db()
            for field in instance._meta.concrete_fields:
                if field.null or field.name in ("modified", "state"):
                    continue
                with self.subTest(model=type(instance).__name__, field=field.name):
                    self.assertEqual(
                        getattr(instance, field.attname),
                        expected[(type(instance), field.name)],
                    )

    def test_fractional_prices_given_as_numbers_are_imported_exactly(self):
        # The export writes prices as numbers; 0.05 has no exact binary form.
        response = self._import(
            {
                "offering": {"name": "Fractional Prices"},
                "components": [{"type": "cpu"}, {"type": "ram"}],
                "plans": [
                    {
                        "name": "Basic",
                        "unit_price": 1.15,
                        "components": [
                            {"component_type": "cpu", "price": 0.05},
                            {
                                "component_type": "ram",
                                "price": 0.1,
                                "future_price": 1.15,
                            },
                        ],
                    }
                ],
            }
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        plan = models.Plan.objects.get(offering__name="Fractional Prices")
        self.assertEqual(plan.unit_price, Decimal("1.15"))
        prices = {
            pc.component.type: (pc.price, pc.future_price)
            for pc in plan.components.select_related("component")
        }
        self.assertEqual(
            prices,
            {"cpu": (Decimal("0.05"), None), "ram": (Decimal("0.1"), Decimal("1.15"))},
        )

    @data(
        ({"components": [{"name": "No type"}]}, "components[0].type"),
        ({"components": [{"type": None}]}, "components[0].type"),
        (
            {"components": [{"type": "cpu", "unit_factor": "many"}]},
            "components[0].unit_factor",
        ),
        (
            {"components": [{"type": "cpu", "billing_type": "sometimes"}]},
            "components[0].billing_type",
        ),
        (
            {"components": [{"type": "cpu", "measured_unit": "x" * 31}]},
            "components[0].measured_unit",
        ),
        ({"components": "cpu"}, "components"),
        ({"components": ["cpu"]}, "components[0]"),
        ({"plans": [{"description": "No name"}]}, "plans[0].name"),
        ({"plans": [{"name": "Basic", "unit_price": "free"}]}, "plans[0].unit_price"),
        (
            # More decimal places than a price holds is still an error.
            {"plans": [{"name": "Basic", "unit_price": 0.12345678901}]},
            "plans[0].unit_price",
        ),
        (
            {
                "components": [{"type": "cpu"}],
                "plans": [
                    {
                        "name": "Basic",
                        "components": [{"component_type": "cpu", "price": "cheap"}],
                    }
                ],
            },
            "plans[0].components[0].price",
        ),
        (
            {
                "components": [{"type": "cpu"}],
                "plans": [
                    {
                        "name": "Basic",
                        "components": [{"component_type": "cpu", "amount": "lots"}],
                    }
                ],
            },
            "plans[0].components[0].amount",
        ),
        (
            {
                "components": [{"type": "cpu"}],
                "plans": [
                    {
                        "name": "Basic",
                        "components": [{"component_type": "cpu", "amount": -1}],
                    }
                ],
            },
            "plans[0].components[0].amount",
        ),
        ({"endpoints": [{"url": "https://example.com"}]}, "endpoints[0].name"),
        ({"screenshots": [{"description": "No name"}]}, "screenshots[0].name"),
        ({"files": [{"filename": "no-name.txt"}]}, "files[0].name"),
        ({"offering": {"name": "Invalid", "shared": "perhaps"}}, "offering.shared"),
    )
    def test_invalid_value_returns_400_naming_field_and_imports_nothing(self, case):
        sections, field_path = case
        import_data = {"offering": {"name": "Invalid Offering"}, **sections}
        offering_name = import_data["offering"]["name"]

        response = self._import(import_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(field_path, response.data)
        self.assertFalse(models.Offering.objects.filter(name=offering_name).exists())

    @data(
        {},
        {"offering": None},
        {"offering": {}},
        {"offering": {"name": None}},
        {"offering": {"name": ""}},
    )
    def test_offering_without_usable_name_returns_400(self, import_data):
        offering_count = models.Offering.objects.count()

        response = self._import(import_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("offering.name", response.data)
        self.assertEqual(models.Offering.objects.count(), offering_count)

    def test_overwrite_existing_with_null_name_keeps_existing_offering(self):
        offering = factories.OfferingFactory(
            customer=self.customer, category=self.category, name="Existing Offering"
        )

        response = self._import(
            {"offering": {"name": None, "description": "New description"}},
            overwrite_existing=True,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("offering.name", response.data)
        offering.refresh_from_db()
        self.assertEqual(offering.name, "Existing Offering")
        self.assertNotEqual(offering.description, "New description")

    def test_null_section_imports_nothing_from_it(self):
        response = self._import(
            {
                "offering": {"name": "Null Sections"},
                "components": None,
                "plans": None,
                "screenshots": None,
                "files": None,
                "endpoints": None,
                "organization_groups": None,
                "terms_of_service": None,
            },
            import_organization_groups=True,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="Null Sections")
        self.assertEqual(offering.components.count(), 0)
        self.assertEqual(offering.plans.count(), 0)
        self.assertEqual(offering.screenshots.count(), 0)
        self.assertEqual(offering.files.count(), 0)
        self.assertEqual(offering.endpoints.count(), 0)
        self.assertEqual(offering.organization_groups.count(), 0)
        self.assertEqual(offering.terms_of_service_configs.count(), 0)

    def test_organization_group_without_name_returns_400(self):
        response = self._import(
            {
                "offering": {"name": "Group Offering"},
                "organization_groups": [{"parent_name": "Parent"}],
            },
            import_organization_groups=True,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("organization_groups[0].name", response.data)
        self.assertFalse(models.Offering.objects.filter(name="Group Offering").exists())

    def test_non_mapping_offering_data_returns_400(self):
        response = self._import("- just\n- a list\n")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("offering_data", response.data)

    @data(False, True)
    def test_export_with_empty_measured_unit_imports_back(self, blanks_as_null):
        offering = self.fixture.offering
        offering.customer = self.customer
        offering.category = self.category
        offering.save()
        offering.add_user(self.user, OfferingRole.MANAGER)
        component = factories.OfferingComponentFactory(
            offering=offering,
            type="max_k8s_node_count",
            name="Maximal number of user K8s nodes",
            measured_unit="",
        )
        plan = factories.PlanFactory(offering=offering, name="Roundtrip Plan")
        factories.PlanComponentFactory(plan=plan, component=component)

        export_response = self.client.post(
            factories.OfferingFactory.get_url(offering, "export_offering"), {}
        )
        self.assertEqual(export_response.status_code, status.HTTP_200_OK)
        export_data = export_response.data["export_data"]
        exported_component = next(
            c for c in export_data["components"] if c["type"] == component.type
        )
        self.assertEqual(exported_component["measured_unit"], "")
        if blanks_as_null:
            export_data = _replace_blank_with_null(export_data)
        export_data["offering"]["name"] = "Imported Roundtrip"

        response = self._import(export_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        imported = models.OfferingComponent.objects.get(
            offering__name="Imported Roundtrip", type=component.type
        )
        self.assertEqual(imported.measured_unit, "")
        self.assertEqual(imported.name, "Maximal number of user K8s nodes")
        imported_plan = models.Plan.objects.get(
            offering__name="Imported Roundtrip", name="Roundtrip Plan"
        )
        self.assertTrue(imported_plan.components.filter(component=imported).exists())


class PrepaidComponentImportTest(test.APITestCase):
    """Only one-time components can be prepaid, but components kept from
    before that rule must still survive an export and import, and an import
    must not make a prepaid component of another type."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.legacy = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            billing_type=BillingTypes.LIMIT,
            is_prepaid=True,
        )
        self.prepaid = factories.OfferingComponentFactory(
            offering=self.offering,
            type="gpu",
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
        )

    def test_management_import_keeps_existing_prepaid_component_of_another_type(self):
        data = ExportImportOfferingSerializer(self.offering).data
        data["components"] = [
            {**component, "offering_id": self.offering.id}
            for component in data["components"]
        ]
        serializer = ExportImportOfferingSerializer(self.offering, data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def _api_import(self, components):
        self.client.force_authenticate(self.fixture.staff)
        import_data = {
            "offering": {"name": self.offering.name, "type": self.offering.type},
            "components": components,
        }
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.fixture.customer.uuid.hex,
                "category": self.offering.category.title,
                "overwrite_existing": True,
                "offering_data": yaml.safe_dump(import_data),
            },
        )

    def test_api_import_cannot_move_a_prepaid_component_off_one_time(self):
        response = self._api_import(
            [{"type": "gpu", "name": "GPU", "billing_type": BillingTypes.LIMIT.value}]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("billing_type", str(response.data))
        self.prepaid.refresh_from_db()
        self.assertEqual(self.prepaid.billing_type, BillingTypes.ONE_TIME)

    def test_api_import_keeps_existing_prepaid_component_of_another_type(self):
        response = self._api_import(
            [{"type": "cpu", "name": "CPU", "billing_type": BillingTypes.LIMIT.value}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class OfferingImportSafetyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        make_service_provider(self.customer)
        self.owner = self.fixture.owner
        self.category = factories.CategoryFactory(title="Safety Test Category")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        self.offering = factories.OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Existing",
            description="Old description",
            backend_id="alpha",
            state=models.Offering.States.DRAFT,
        )

    def _import(self, offering_data, user=None, **params):
        self.client.force_authenticate(user or self.owner)
        if not isinstance(offering_data, str):
            offering_data = yaml.safe_dump(offering_data)
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": offering_data,
                **params,
            },
        )

    def test_yaml_aliases_are_refused_and_nothing_is_stored(self):
        response = self._import(
            textwrap.dedent(
                """\
                offering:
                  name: Bomb
                  attributes:
                    a: &a [x, x, x, x, x, x, x, x, x, x]
                    b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]
                    c: [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]
                """
            )
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("anchors and aliases", str(response.data["offering_data"]))
        self.assertFalse(models.Offering.objects.filter(name="Bomb").exists())

    def test_plain_yaml_import_still_works(self):
        response = self._import(
            textwrap.dedent(
                """\
                offering:
                  name: Plain
                  attributes:
                    cores: [1, 2, 4]
                """
            )
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="Plain")
        self.assertEqual(offering.attributes, {"cores": [1, 2, 4]})

    def test_document_over_the_size_limit_is_refused(self):
        response = self._import(
            {
                "offering": {
                    "name": "Large",
                    "attributes": {
                        "blob": "x" * offering_checks.OFFERING_IMPORT_MAX_BYTES
                    },
                }
            }
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("larger than 1 MB", str(response.data["offering_data"]))
        self.assertFalse(models.Offering.objects.filter(name="Large").exists())

    def test_file_content_does_not_count_towards_the_size_limit(self):
        content = base64.b64encode(
            b"x" * offering_checks.OFFERING_IMPORT_MAX_BYTES
        ).decode()
        response = self._import(
            {
                "offering": {"name": "With File"},
                "files": [
                    {"name": "Guide", "filename": "guide.txt", "file_content": content}
                ],
            }
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="With File")
        self.assertTrue(offering.files.filter(name="Guide").exists())

    def _overwrite(self, user=None):
        return self._import(
            {
                "offering": {
                    "name": "Existing",
                    "description": "New description",
                    "backend_id": "beta",
                }
            },
            user=user,
            overwrite_existing=True,
        )

    def test_overwrite_needs_permission_to_update_the_offering(self):
        # Holds CREATE_OFFERING on the organization, but not UPDATE_OFFERING.
        creator = structure_factories.UserFactory()
        role = permission_factories.RoleFactory(
            content_type=ContentType.objects.get_for_model(self.customer)
        )
        role.add_permission(PermissionEnum.CREATE_OFFERING)
        self.customer.add_user(creator, role)

        response = self._overwrite(creator)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.description, "Old description")

    def test_overwrite_of_an_active_offering_follows_update_overview(self):
        # While providers may not manage their offerings, only staff change
        # one that is not a draft.
        self.offering.state = models.Offering.States.ACTIVE
        self.offering.save(update_fields=["state"])

        response = self._overwrite()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.state, models.Offering.States.ACTIVE)
        self.assertEqual(self.offering.description, "Old description")

    def test_overwrite_with_permission_keeps_the_backend_id(self):
        response = self._overwrite()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.description, "New description")
        self.assertEqual(self.offering.backend_id, "alpha")
        self.assertIn("backend ID was not imported", str(response.data["warnings"]))


class OfferingExportingTest(test.APITestCase):
    """The export without the API: what callers other than the view read."""

    def setUp(self):
        self.offering = factories.OfferingFactory(backend_id="site-1")
        factories.OfferingComponentFactory(offering=self.offering, type="cores")
        factories.PlanFactory(offering=self.offering)

    def export(self, **params):
        # Without plugin options the request is never read.
        return catalog_exporting.export_offering_document(
            self.offering, {"include_plugin_options": False, **params}, request=None
        )

    def test_the_backend_id_is_left_out_unless_asked_for(self):
        self.assertNotIn("backend_id", self.export()["offering"])
        self.assertEqual(
            self.export(include_backend_id=True)["offering"]["backend_id"], "site-1"
        )

    def test_the_parts_named_are_the_parts_exported(self):
        document = self.export(include_screenshots=False)

        self.assertEqual(
            [component["type"] for component in document["components"]], ["cores"]
        )
        self.assertEqual(len(document["plans"]), 1)
        self.assertNotIn("screenshots", document)
        parts = catalog_exporting.exported_parts(
            self.offering, {"include_screenshots": False}
        )
        self.assertIn("cores", parts)
        self.assertIn("plans", parts)
        self.assertNotIn("screenshots", parts)


# What the import asks for besides CREATE_OFFERING and UPDATE_OFFERING, by the
# part it changes on an existing offering.
CHANGED_PARTS: dict[str, tuple[Any, dict[str, Any]]] = {
    "a component": (
        PermissionEnum.UPDATE_OFFERING_COMPONENTS,
        {"components": [{"type": "cpu", "name": "Renamed"}]},
    ),
    "a new component": (
        PermissionEnum.UPDATE_OFFERING_COMPONENTS,
        {"components": [{"type": "ram", "name": "RAM", "billing_type": "usage"}]},
    ),
    "a plan": (
        PermissionEnum.UPDATE_OFFERING_PLAN,
        {"plans": [{"name": "Default", "max_amount": 7}]},
    ),
    "a price": (
        PermissionEnum.UPDATE_OFFERING_PLAN,
        {
            "plans": [
                {
                    "name": "Default",
                    "components": [{"component_type": "cpu", "price": 9}],
                }
            ]
        },
    ),
    "a new plan": (
        PermissionEnum.CREATE_OFFERING_PLAN,
        {"plans": [{"name": "Second", "unit": "month"}]},
    ),
    "an archived plan": (
        PermissionEnum.ARCHIVE_OFFERING_PLAN,
        {"plans": [{"name": "Default", "archived": True}]},
    ),
    "the order form": (
        PermissionEnum.UPDATE_OFFERING_OPTIONS,
        {
            "offering": {
                "options": {
                    "order": ["note"],
                    "options": {"note": {"type": "string", "label": "Note"}},
                }
            }
        },
    ),
    "the resource options": (
        PermissionEnum.UPDATE_OFFERING_OPTIONS,
        {
            "resource_options": {
                "order": ["note"],
                "options": {"note": {"type": "string", "label": "Note"}},
            }
        },
    ),
    "the attributes": (
        PermissionEnum.UPDATE_OFFERING_ATTRIBUTES,
        {"offering": {"attributes": {"cores": [1]}}},
    ),
    "the location": (
        PermissionEnum.UPDATE_OFFERING_LOCATION,
        {"offering": {"latitude": 59.4, "longitude": 24.7}},
    ),
    "a new screenshot": (
        PermissionEnum.CREATE_OFFERING_SCREENSHOT,
        {"screenshots": [{"name": "New"}]},
    ),
    "a screenshot": (
        PermissionEnum.UPDATE_OFFERING_SCREENSHOT,
        {"screenshots": [{"name": "Front", "description": "Changed"}]},
    ),
    "a new endpoint": (
        PermissionEnum.ADD_OFFERING_ENDPOINT,
        {"endpoints": [{"name": "New", "url": "https://new.example.com"}]},
    ),
    "an endpoint": (
        PermissionEnum.UPDATE_OFFERING_ENDPOINT,
        {"endpoints": [{"name": "API", "url": "https://changed.example.com"}]},
    ),
}


class ExistingOfferingPartsTest(test.APITestCase):
    """An overwriting import changes a part of an offering only for who may
    change that part through the API."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        make_service_provider(self.customer)
        self.category = factories.CategoryFactory(title="Parts")
        self.offering = factories.OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Existing",
            type=BASIC_OFFERING,
            state=models.Offering.States.DRAFT,
        )
        component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            name="CPU",
            billing_type=BillingTypes.USAGE,
        )
        plan = factories.PlanFactory(offering=self.offering, name="Default")
        factories.PlanComponentFactory(plan=plan, component=component, price=5)
        models.Screenshot.objects.create(offering=self.offering, name="Front")
        models.OfferingAccessEndpoint.objects.create(
            offering=self.offering, name="API", url="https://api.example.com"
        )
        self.role = permission_factories.RoleFactory(
            content_type=ContentType.objects.get_for_model(self.customer)
        )
        self.role.add_permission(PermissionEnum.CREATE_OFFERING)
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.user = structure_factories.UserFactory()
        self.customer.add_user(self.user, self.role)

    def import_document(self, document, user=None, **params):
        offering = {"name": "Existing", **document.get("offering", {})}
        self.client.force_authenticate(user or self.user)
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml.safe_dump({**document, "offering": offering}),
                "overwrite_existing": True,
                **params,
            },
        )

    def exported(self):
        return catalog_exporting.export_offering_document(
            self.offering,
            {
                "include_components": True,
                "include_plans": True,
                "include_screenshots": True,
                "include_endpoints": True,
                "include_attributes": True,
                "include_options": True,
                "include_resource_options": True,
                "include_plugin_options": False,
            },
            request=None,
        )

    def test_each_changed_part_needs_its_permission(self):
        for part, (permission, document) in CHANGED_PARTS.items():
            with self.subTest(part=part):
                before = self.exported()

                response = self.import_document(document)

                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN, response.data
                )
                self.assertIn(permission.value, str(response.data))
                self.offering.refresh_from_db()
                self.assertEqual(self.exported(), before)

    def test_each_changed_part_is_imported_with_its_permission(self):
        for part, (permission, document) in CHANGED_PARTS.items():
            with self.subTest(part=part):
                self.role.add_permission(permission)
                before = self.exported()

                response = self.import_document(document)

                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.offering.refresh_from_db()
                self.assertNotEqual(self.exported(), before)

    def test_an_unchanged_export_needs_no_further_permission(self):
        document = yaml.safe_load(yaml.safe_dump(self.exported()))

        response = self.import_document(document)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def export_as_staff(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "export_offering")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["export_data"]

    def test_an_unchanged_default_export_needs_no_further_permission(self):
        """With what the default export holds and the API did not store: an
        image, a file, plugin options, zero coordinates, a fractional limit
        and HTML from before it was cleaned."""
        self.offering.latitude = 51.5
        self.offering.longitude = 0.0
        self.offering.description = "R & D "
        self.offering.plugin_options = {"account_scope": "offering"}
        self.offering.save()
        self.offering.plans.update(description="R & D ")
        self.offering.components.update(limit_amount="7.35")
        screenshot = self.offering.screenshots.get()
        screenshot.image.save("front.png", ContentFile(b"image"), save=True)
        guide = models.OfferingFile.objects.create(offering=self.offering, name="Guide")
        guide.file.save("guide.txt", ContentFile(b"guide"), save=True)
        names = (screenshot.image.name, guide.file.name)

        response = self.import_document(self.export_as_staff())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["warnings"], [])
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.longitude, 0.0)
        self.assertEqual(self.offering.description, "R & D ")
        self.assertEqual(self.offering.components.get().limit_amount, Decimal("7.35"))
        screenshot.refresh_from_db()
        guide.refresh_from_db()
        self.assertEqual((screenshot.image.name, guide.file.name), names)

    def test_changed_content_needs_the_permission(self):
        screenshot = self.offering.screenshots.get()
        screenshot.image.save("front.png", ContentFile(b"image"), save=True)
        guide = models.OfferingFile.objects.create(offering=self.offering, name="Guide")
        guide.file.save("guide.txt", ContentFile(b"guide"), save=True)
        document = self.export_as_staff()
        changed = base64.b64encode(b"other").decode()

        for section, key in (
            ("screenshots", "image_content"),
            ("files", "file_content"),
        ):
            with self.subTest(section=section):
                entry = {**document[section][0], key: changed}

                response = self.import_document({section: [entry]})

                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.assertIn("takes an owner", str(response.data))
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_SCREENSHOT)
        response = self.import_document(
            {"screenshots": [{**document["screenshots"][0], "image_content": changed}]}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        screenshot.refresh_from_db()
        self.assertEqual(screenshot.image.read(), b"other")

    def test_the_same_content_is_not_stored_again(self):
        """Whatever file name the document gives an image, and whatever suffix
        the storage gave a file."""
        content = base64.b64encode(b"content").decode()
        other = models.OfferingFile.objects.create(
            offering=factories.OfferingFactory(), name="Guide"
        )
        other.file.save("my guide.txt", ContentFile(b"other"), save=True)
        document = {
            "screenshots": [
                {"name": "Front", "image_content": content, "image_filename": "a.png"}
            ],
            "files": [
                {"name": "Guide", "file_content": content, "filename": "my guide.txt"}
            ],
        }
        response = self.import_document(document, user=self.fixture.staff)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        screenshot = self.offering.screenshots.get()
        guide = self.offering.files.get()
        self.assertNotEqual(guide.file.name, other.file.name)

        response = self.import_document(document)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_SCREENSHOT)
        document["screenshots"][0]["description"] = "The front page"
        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.offering.screenshots.get().description, "The front page")
        self.assertEqual(self.offering.screenshots.get().image, screenshot.image)
        self.assertEqual(self.offering.files.get().file, guide.file)

        # Under another name it is another file.
        document["files"][0]["filename"] = "manual.txt"
        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_stored_file_is_read_only_for_as_much_content(self):
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_SCREENSHOT)
        screenshot = self.offering.screenshots.get()
        screenshot.image.save("front.png", ContentFile(b"image" * 10), save=True)

        with mock.patch.object(FieldFile, "open") as opened:
            response = self.import_document(
                {
                    "screenshots": [
                        {"name": "Front", "image_content": "a"} for _ in range(3)
                    ]
                }
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data["warnings"]), 3)
        opened.assert_not_called()

    def test_a_guess_of_a_hidden_agent_configuration_is_not_confirmed(self):
        configuration = {"backend_settings": {"default_account": "root"}}
        self.offering.type = SITE_AGENT_OFFERING
        self.offering.agent_configuration = configuration
        self.offering.save()

        for guess in (configuration, {}, {"backend_settings": {}}):
            with self.subTest(guess=guess):
                response = self.import_document({"agent_configuration": guess})
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_stored_legacy_settings_are_moved(self):
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        self.offering.plugin_options = {"default_account": "root"}
        self.offering.save()

        response = self.import_document(
            {
                "offering": {"type": SITE_AGENT_OFFERING},
                "plugin_options": {"default_account": "root"},
            },
            user=self.fixture.staff,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.plugin_options, {})
        self.assertEqual(
            self.offering.agent_configuration,
            {"backend_settings": {"default_account": "root"}},
        )

    def test_the_permission_comes_before_what_cannot_be_paired(self):
        document = {"resource_options": copy.deepcopy(PAIRED_RESOURCE_OPTIONS)}

        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_OPTIONS)
        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_an_infinite_number_is_refused(self):
        response = self.import_document(
            {"components": [{"type": "cpu", "unit_factor": float("inf")}]}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("components[0].unit_factor", response.data)

    def test_changed_plugin_options_need_the_integration_permission(self):
        document = {"plugin_options": {"auto_approve_remote_orders": True}}

        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        response = self.import_document(document)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertTrue(self.offering.plugin_options["auto_approve_remote_orders"])

    def test_the_project_is_kept_with_a_warning(self):
        project = structure_factories.ProjectFactory(customer=self.customer)
        for user in (self.user, self.fixture.staff):
            with self.subTest(staff=user.is_staff):
                response = self.import_document({}, user=user, project=project.uuid.hex)

                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertIn("project was not imported", str(response.data))
                self.offering.refresh_from_db()
                self.assertIsNone(self.offering.project)

        response = self.import_document(
            {"offering": {"name": "New"}}, project=project.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(models.Offering.objects.get(name="New").project, project)

    def test_an_account_scope_left_out_is_kept(self):
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        self.offering.plugin_options = {"account_scope": "offering"}
        self.offering.save()

        response = self.import_document({"plugin_options": {}})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("account_scope", str(response.data["warnings"]))
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.plugin_options["account_scope"], "offering")

    def test_several_plans_of_one_name_are_refused(self):
        factories.PlanFactory(offering=self.offering, name="Default")

        response = self.import_document({"plans": [{"name": "Default"}]})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("plans[0].name", response.data)

    def test_option_forms_of_another_shape_are_refused(self):
        for form in (5, ["a"], "a", {"options": ["a"]}, {"options": {"a": 5}}):
            for document in (
                {"offering": {"options": form}},
                {"resource_options": form},
            ):
                with self.subTest(document=document):
                    response = self.import_document(document, user=self.fixture.staff)

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_new_offering_needs_only_the_permission_to_create_it(self):
        document: dict[str, Any] = {"offering": {"name": "New"}}
        for _permission, part in CHANGED_PARTS.values():
            for key, value in part.items():
                if key == "offering":
                    document["offering"].update(value)
                elif key == "resource_options":
                    document[key] = value
                else:
                    document.setdefault(key, []).extend(
                        item for item in value if item["name"] in ("RAM", "New")
                    )

        response = self.import_document(document)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_files_and_organization_groups_take_an_owner(self):
        structure_factories.OrganizationGroupFactory(name="Partners")
        for document in (
            {"files": [{"name": "Guide"}]},
            {"organization_groups": [{"name": "Partners"}]},
        ):
            with self.subTest(document=document):
                response = self.import_document(
                    document, import_organization_groups=True
                )
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
                response = self.import_document(
                    document,
                    user=self.fixture.staff,
                    import_organization_groups=True,
                )
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )

        # Once set, the same document changes nothing.
        response = self.import_document(
            {
                "files": [{"name": "Guide"}],
                "organization_groups": [{"name": "Partners"}],
            },
            import_organization_groups=True,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_billable_and_shared_are_kept_with_a_warning(self):
        for user in (self.user, self.fixture.staff):
            with self.subTest(staff=user.is_staff):
                response = self.import_document(
                    {"offering": {"billable": False, "shared": False}}, user=user
                )

                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertIn("billable, shared", str(response.data["warnings"]))
                self.offering.refresh_from_db()
                self.assertTrue(self.offering.billable)
                self.assertTrue(self.offering.shared)

    def test_the_same_billable_and_shared_give_no_warning(self):
        response = self.import_document(
            {"offering": {"billable": True, "shared": True}}
        )

        self.assertEqual(response.data["warnings"], [])

    def test_a_new_offering_takes_billable_and_shared(self):
        response = self.import_document(
            {"offering": {"name": "New", "billable": False, "shared": False}}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="New")
        self.assertFalse(offering.billable)
        self.assertFalse(offering.shared)

    @override_config(PAT_ENABLED=True)
    def test_an_access_token_needs_the_permission_of_the_part(self):
        for permission in (
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            PermissionEnum.UPDATE_OFFERING_PLAN,
        ):
            self.role.add_permission(permission)
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        pat = _create_pat(
            self.user,
            scopes=[
                PermissionEnum.CREATE_OFFERING.value,
                PermissionEnum.UPDATE_OFFERING.value,
                PermissionEnum.UPDATE_OFFERING_PLAN.value,
            ],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")

        def post(document):
            return self.client.post(
                reverse("marketplace-provider-offering-import-offering"),
                {
                    "customer": self.customer.uuid.hex,
                    "category": self.category.title,
                    "offering_data": yaml.safe_dump(
                        {"offering": {"name": "Existing"}, **document}
                    ),
                    "overwrite_existing": True,
                },
            )

        response = post(CHANGED_PARTS["a component"][1])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = post(CHANGED_PARTS["a plan"][1])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_blocked_or_archived_organization_is_refused(self):
        for field in ("blocked", "archived"):
            setattr(self.customer, field, True)
            self.customer.save()
            for name in ("Existing", "New"):
                with self.subTest(field=field, name=name):
                    response = self.import_document(
                        {"offering": {"name": name, "description": "Changed"}}
                    )
                    self.assertEqual(
                        response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                    )
            setattr(self.customer, field, False)
            self.customer.save()
        self.assertFalse(models.Offering.objects.filter(name="New").exists())

    def test_html_is_cleaned_as_the_api_cleans_it(self):
        self.role.add_permission(PermissionEnum.UPDATE_OFFERING_PLAN)
        dirty = '<p>Fine</p><script>alert(1)</script><img src="x" onerror="a()">'

        response = self.import_document(
            {
                "offering": {
                    "description": dirty,
                    "full_description": dirty,
                    "vendor_details": dirty,
                },
                "plans": [{"name": "Default", "description": dirty}],
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.description, "<p>Fine</p>")
        self.assertEqual(self.offering.full_description, "<p>Fine</p>")
        self.assertEqual(self.offering.vendor_details, "<p>Fine</p>")
        self.assertEqual(self.offering.plans.get().description, "<p>Fine</p>")
