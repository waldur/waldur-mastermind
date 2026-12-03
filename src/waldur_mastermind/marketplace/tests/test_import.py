from unittest import mock

from ddt import data, ddt
from rest_framework import exceptions as rf_exceptions
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.exceptions import ServiceBackendError
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models, plugins
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    OPENSTACK_INSTANCE_OFFERING,
)
from waldur_mastermind.marketplace.resources import importers
from waldur_mastermind.marketplace.tests import factories


@ddt
class ImportableOfferingsListTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ServiceFixture()

    def list_offerings(
        self, shared, user, project=None, type=OPENSTACK_INSTANCE_OFFERING
    ):
        factories.OfferingFactory(
            scope=self.fixture.service_settings,
            shared=shared,
            customer=self.fixture.customer,
            project=project,
            type=type,
        )
        list_url = factories.OfferingFactory.get_list_url()
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.get(list_url, {"importable": True}).data

    def test_if_plugin_does_not_support_import_related_offering_is_filtered_out(self):
        offerings = self.list_offerings(shared=True, user="staff", type=BASIC_OFFERING)
        self.assertEqual(0, len(offerings))

    def test_staff_can_list_importable_shared_offerings(self):
        offerings = self.list_offerings(shared=True, user="staff")
        self.assertEqual(1, len(offerings))

    @data("owner", "manager", "admin")
    def test_other_users_can_not_list_importable_shared_offerings(self, user):
        offerings = self.list_offerings(shared=True, user=user)
        self.assertEqual(0, len(offerings))

    @data(
        "staff",
        "owner",
    )
    def test_staff_and_owner_can_list_importable_private_offerings(self, user):
        offerings = self.list_offerings(shared=False, user=user)
        self.assertEqual(1, len(offerings))

    @data("staff", "owner", "manager", "admin")
    def test_project_users_can_list_importable_private_offerings_if_they_have_relation_with_project(
        self, user
    ):
        self.fixture.manager
        self.fixture.service_settings.scope = self.fixture.resource
        self.fixture.service_settings.save()
        offerings = self.list_offerings(
            shared=False, user=user, project=self.fixture.project
        )
        self.assertEqual(1, len(offerings))


class ImportableResourcesListTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ServiceFixture()

        self.mock_method = mock.patch(
            "waldur_mastermind.marketplace.plugins.manager.get_importable_resources_backend_method"
        ).start()
        self.mock_method.return_value = "get_importable_virtual_machines"

        self.mock_backend = mock.patch(
            "waldur_core.structure.models.ServiceSettings.get_backend"
        ).start()
        self.mock_backend().get_importable_virtual_machines.return_value = []
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_IMPORTABLE_RESOURCES)

    def tearDown(self):
        super().tearDown()
        mock.patch.stopall()

    def list_resources(self, shared, user, project=None):
        offering = factories.OfferingFactory(
            scope=self.fixture.service_settings,
            shared=shared,
            customer=self.fixture.customer,
            project=project,
        )
        list_url = factories.OfferingFactory.get_url(offering, "importable_resources")
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.get(list_url)

    def test_staff_can_list_importable_resources_from_shared_offering(self):
        response = self.list_resources(shared=True, user="staff")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_owner_can_not_list_importable_resources_from_shared_offering(self):
        response = self.list_resources(shared=True, user="owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_can_list_importable_resources_from_private_offering(self):
        response = self.list_resources(shared=False, user="owner")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_manager_cannot_list_importable_resources(self):
        response = self.list_resources(
            shared=False, user="manager", project=self.fixture.project
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_owner_can_not_list_importable_resources(self):
        # Arrange
        offering = factories.OfferingFactory(
            scope=self.fixture.service_settings,
            shared=False,
            type="Test.VirtualMachine",
        )

        # Act
        list_url = factories.OfferingFactory.get_url(offering, "importable_resources")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(list_url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_if_plugin_does_not_support_resource_import_validation_error_is_raised(
        self,
    ):
        mock.patch.stopall()
        offering = factories.OfferingFactory(
            scope=self.fixture.service_settings,
            shared=False,
            type="Test.VirtualMachine",
            customer=self.fixture.customer,
        )
        list_url = factories.OfferingFactory.get_url(offering, "importable_resources")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(list_url)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_get_empty_list_if_import_method_throw_exception(self):
        self.mock_backend().get_importable_virtual_machines.side_effect = mock.Mock(
            side_effect=Exception("Test")
        )
        response = self.list_resources(shared=True, user="staff")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])


class ImportResourceTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()

    def test_offering_without_resource_importer_rejects_import(self):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            customer=self.fixture.customer,
            backend_id_rules={"format_regex": "^valid-.*$"},
        )
        url = factories.OfferingFactory.get_url(offering, "import_resource")
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            url, {"backend_id": "invalid_id", "project": self.fixture.project.uuid.hex}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not support resource import", str(response.data))

    def test_plugin_manager_import_resource_rejects_unsupported_offering(self):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, customer=self.fixture.customer
        )

        with self.assertRaises(ValueError):
            plugins.manager.import_resource(
                offering, None, self.fixture.project, "backend_id"
            )

    def test_plugin_manager_import_resource_defaults_additional_details_to_empty_dict(
        self,
    ):
        original_backends = dict(plugins.manager.backends)
        mock_importer = mock.Mock()
        try:
            plugins.manager.register(
                plugins.PluginSpec(
                    offering_type="Test.Importable", resource_importer=mock_importer
                )
            )
            offering = factories.OfferingFactory(
                type="Test.Importable", customer=self.fixture.customer
            )

            plugins.manager.import_resource(
                offering, None, self.fixture.project, "backend_id", None
            )

            mock_importer.assert_called_once_with(
                offering=offering,
                plan=None,
                project=self.fixture.project,
                backend_id="backend_id",
                additional_details={},
            )
        finally:
            plugins.manager.backends = original_backends

    def test_import_backend_resource_translates_service_backend_error(self):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, customer=self.fixture.customer
        )

        def fail():
            raise ServiceBackendError("Backend unavailable")

        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            importers.import_backend_resource(offering, None, fail)

        self.assertIn("Backend unavailable", str(ctx.exception))

    def test_import_backend_resource_does_not_schedule_executor_when_resource_missing(
        self,
    ):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, customer=self.fixture.customer
        )
        executor = mock.Mock()

        with self.assertRaises(models.Resource.DoesNotExist):
            importers.import_backend_resource(
                offering,
                None,
                lambda: self.fixture.project,
                executor=executor,
            )

        executor.execute.assert_not_called()
