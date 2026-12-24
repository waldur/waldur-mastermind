from unittest import mock

from ddt import data, ddt, unpack
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.logging.enums import ObservableObjectType
from waldur_core.logging.tests import factories as logging_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories, fixtures


@ddt
class BackendResourcePermissionsTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MarketplaceFixture()
        self.url = factories.BackendResourceFactory.get_list_url()
        CustomerRole.OWNER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )
        OfferingRole.MANAGER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )
        ServiceProviderRole.MANAGER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_create_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        test_backend_id = "test-backend-id-00"
        payload = {
            "name": "test-resource",
            "project": self.fixture.project.uuid.hex,
            "offering": self.fixture.offering.uuid.hex,
            "backend_id": test_backend_id,
            "backend_metadata": {"test-attr": "test-val"},
        }
        response = self.client.post(self.url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(models.BackendResource.objects.count(), 1)
        backend_resource = models.BackendResource.objects.first()
        assert backend_resource is not None
        self.assertEqual(backend_resource.backend_id, test_backend_id)

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_create_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        payload = {
            "name": "test-resource",
            "project": self.fixture.project.uuid.hex,
            "offering": self.fixture.offering.uuid.hex,
            "backend_id": "test-backend-id-00",
            "backend_metadata": {"test-attr": "test-val"},
        }
        response = self.client.post(self.url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_see_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        backend_resource = factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        url = factories.BackendResourceFactory.get_url(backend_resource)

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["backend_id"], backend_resource.backend_id)

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_see_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        backend_resource = factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        url = factories.BackendResourceFactory.get_url(backend_resource)

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_list_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)
        backend_resource = factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["uuid"] for item in response.data], [backend_resource.uuid.hex]
        )

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_list_backend_resources(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)
        factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_roles_on_other_offering_do_not_list_backend_resources(self):
        other_offering = factories.OfferingFactory()
        offering_manager = structure_factories.UserFactory()
        other_offering.add_user(offering_manager, OfferingRole.MANAGER)
        customer_owner = structure_factories.UserFactory()
        present(other_offering.customer).add_user(customer_owner, CustomerRole.OWNER)
        factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )
        own = factories.BackendResourceFactory(
            project=self.fixture.project, offering=other_offering
        )

        for user in (offering_manager, customer_owner):
            self.client.force_login(user)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual([item["uuid"] for item in response.data], [own.uuid.hex])

    def test_site_agent_lookup_by_backend_id(self):
        # The query the site agent sends before submitting a backend resource.
        self.client.force_login(self.fixture.offering_manager)
        backend_resource = factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        response = self.client.get(
            self.url,
            {
                "backend_id": backend_resource.backend_id,
                "project_uuid": self.fixture.project.uuid.hex,
                "offering_uuid": self.fixture.offering.uuid.hex,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["uuid"] for item in response.data], [backend_resource.uuid.hex]
        )

    def test_global_support_lists_backend_resources_it_cannot_open(self):
        # GenericRoleFilter returns every row to support, while the detail
        # check lets only staff through.
        self.client.force_login(self.fixture.global_support)
        backend_resource = factories.BackendResourceFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["uuid"] for item in response.data], [backend_resource.uuid.hex]
        )

        response = self.client.get(
            factories.BackendResourceFactory.get_url(backend_resource)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class BackendResourceImportTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.project = self.fixture.project
        self.backend_resource = factories.BackendResourceFactory(
            offering=self.offering, project=self.project
        )

    def test_backend_resources_import(self):
        self.client.force_login(self.fixture.staff)
        url = factories.BackendResourceFactory.get_url(
            self.backend_resource, "import_resource"
        )
        payload = {"plan": self.fixture.plan.uuid.hex}
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.Resource.objects.filter(
                backend_id=self.backend_resource.backend_id
            ).exists()
        )
        resource = models.Resource.objects.get(
            backend_id=self.backend_resource.backend_id
        )
        self.assertEqual(resource.offering, self.offering)
        self.assertEqual(resource.project, self.project)
        self.assertEqual(resource.backend_id, self.backend_resource.backend_id)
        self.assertEqual(resource.name, self.backend_resource.name)
        self.assertEqual(resource.plan, self.fixture.plan)
        self.assertFalse(
            models.BackendResource.objects.filter(
                backend_id=self.backend_resource.backend_id
            ).exists()
        )
        self.assertTrue(
            models.Order.objects.filter(
                resource=resource,
                created_by=self.fixture.staff,
            ).exists()
        )

    def test_backend_resource_import_without_plan_fails(self):
        """Test that importing a resource without a plan fails for shared offerings."""
        self.client.force_login(self.fixture.staff)
        url = factories.BackendResourceFactory.get_url(
            self.backend_resource, "import_resource"
        )
        payload = {}
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("plan", response.data)
        self.assertIn(
            "Plan is required when importing resources", str(response.data["plan"])
        )

        self.assertFalse(
            models.Resource.objects.filter(
                backend_id=self.backend_resource.backend_id
            ).exists()
        )

    def test_backend_resource_import_private_offering_without_plan_succeeds(self):
        """Test that importing a resource without a plan succeeds for private offerings."""
        private_offering = factories.OfferingFactory(
            customer=self.fixture.customer,
            project=self.project,
            shared=False,
        )
        private_backend_resource = factories.BackendResourceFactory(
            offering=private_offering,
            project=self.project,
        )

        self.client.force_login(self.fixture.staff)
        url = factories.BackendResourceFactory.get_url(
            private_backend_resource, "import_resource"
        )
        payload = {}
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.Resource.objects.filter(
                backend_id=private_backend_resource.backend_id
            ).exists()
        )
        resource = models.Resource.objects.get(
            backend_id=private_backend_resource.backend_id
        )
        self.assertEqual(resource.offering, private_offering)
        self.assertIsNone(resource.plan)
        self.assertTrue(
            models.Order.objects.filter(
                resource=resource,
                created_by=self.fixture.staff,
            ).exists()
        )
        self.assertIsNone(models.Order.objects.get(resource=resource).plan)


@ddt
class BackendResourceRequestTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering

        self.resource_request = factories.BackendResourceRequestFactory(
            offering=self.offering
        )
        CustomerRole.OWNER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )
        OfferingRole.MANAGER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )
        ServiceProviderRole.MANAGER.add_permission(
            PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
        )

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_process_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "start_processing"
        )

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource_request.refresh_from_db()
        self.assertEqual(
            self.resource_request.state, models.BackendResourceRequest.States.PROCESSING
        )

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_process_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "start_processing"
        )

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_set_done_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        self.resource_request.start_processing()
        self.resource_request.save()

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "set_done"
        )

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource_request.refresh_from_db()
        self.assertEqual(
            self.resource_request.state, models.BackendResourceRequest.States.DONE
        )

    def test_a_request_not_being_processed_cannot_be_set_done(self):
        self.resource_request.state = models.BackendResourceRequest.States.SENT
        self.resource_request.save()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            factories.BackendResourceRequestFactory.get_url(
                self.resource_request, "set_done"
            )
        )

        self.assertEqual(status.HTTP_409_CONFLICT, response.status_code)
        self.assertIn("Processing", str(response.data))

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_set_done_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "set_done"
        )

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_set_erred_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "set_erred"
        )

        payload = {"error_message": "test error", "error_traceback": "test traceback"}
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource_request.refresh_from_db()
        self.assertEqual(
            self.resource_request.state, models.BackendResourceRequest.States.ERRED
        )
        self.assertEqual(self.resource_request.error_message, payload["error_message"])
        self.assertEqual(
            self.resource_request.error_traceback, payload["error_traceback"]
        )

    @data(
        ({"error_message": "test error"}, "test error", ""),
        ({"error_traceback": "test traceback"}, "", "test traceback"),
        ({}, "", ""),
    )
    @unpack
    def test_omitted_error_field_is_stored_empty(
        self, payload, error_message, error_traceback
    ):
        # Both fields are optional in the API schema; leaving one out used to
        # raise KeyError in the view and answer 500.
        self.client.force_login(self.fixture.staff)
        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "set_erred"
        )

        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource_request.refresh_from_db()
        self.assertEqual(
            self.resource_request.state, models.BackendResourceRequest.States.ERRED
        )
        self.assertEqual(self.resource_request.error_message, error_message)
        self.assertEqual(self.resource_request.error_traceback, error_traceback)

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_set_erred_backend_resource_request(self, role):
        user = getattr(self.fixture, role)
        self.client.force_login(user)

        url = factories.BackendResourceRequestFactory.get_url(
            self.resource_request, "set_erred"
        )

        payload = {"error_message": "test error", "error_traceback": "test traceback"}
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @mock.patch("waldur_core.logging.tasks.publish_messages")
    def test_create_backend_resource_request(self, mock_publish_messages):
        event_subscription = logging_factories.EventSubscriptionFactory(
            user=self.fixture.offering_owner,
            observable_objects=[
                {"object_type": ObservableObjectType.IMPORTABLE_RESOURCES.value}
            ],
        )

        # Create subscription queue (required for messages to be sent)
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=event_subscription,
            offering_uuid=self.offering.uuid,
            object_type=ObservableObjectType.IMPORTABLE_RESOURCES.value,
        )

        self.client.force_login(self.fixture.staff)
        url = factories.BackendResourceRequestFactory.get_list_url()
        payload = {
            "offering": self.offering.uuid.hex,
        }
        response = self.client.post(url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.data["state"], models.BackendResourceRequest.States.SENT
        )
        mock_publish_messages.delay.assert_called_once()

    @data("staff", "offering_owner", "offering_manager", "service_manager")
    def test_user_can_list_backend_resource_requests(self, role):
        self.client.force_login(getattr(self.fixture, role))

        response = self.client.get(
            factories.BackendResourceRequestFactory.get_list_url()
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["uuid"] for item in response.data],
            [self.resource_request.uuid.hex],
        )

    @data("owner", "customer_support", "admin", "manager")
    def test_user_cannot_list_backend_resource_requests(self, role):
        # Requests carry the agent's error_traceback; apart from staff and
        # global support, only the offering's backend-resource managers see them.
        self.client.force_login(getattr(self.fixture, role))

        response = self.client.get(
            factories.BackendResourceRequestFactory.get_list_url()
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_global_support_can_read_backend_resource_requests(self):
        # The request viewset has no retrieve check, so support reads the
        # detail too, error_traceback included.
        self.client.force_login(self.fixture.global_support)

        response = self.client.get(
            factories.BackendResourceRequestFactory.get_list_url()
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["uuid"] for item in response.data],
            [self.resource_request.uuid.hex],
        )

        response = self.client.get(
            factories.BackendResourceRequestFactory.get_url(self.resource_request)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("error_traceback", response.data)
