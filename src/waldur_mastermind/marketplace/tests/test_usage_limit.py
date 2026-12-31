from ddt import data, ddt
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories, fixtures


@ddt
class CreateComponentUserUsageLimitTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        CustomerRole.OWNER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )
        ProjectRole.MANAGER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )

    @data("staff", "owner", "manager")
    def test_user_can_create_limit(self, user):
        response = self.create_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.ComponentUserUsageLimit.objects.filter(
                component=self.fixture.offering_component
            ).exists()
        )

    @data("admin", "user")
    def test_user_can_not_create_limit(self, user):
        response = self.create_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_offering_user_validate(self):
        response = self.create_component_user_usage_limit(
            "staff", offering_user_is_admin=False
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_account_of_another_offering_is_refused(self):
        response = self.create_component_user_usage_limit(
            "staff", offering=factories.OfferingFactory(customer=self.customer)
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("user", response.data)
        self.assertFalse(models.ComponentUserUsageLimit.objects.exists())

    def create_component_user_usage_limit(
        self, user, offering_user_is_admin=True, offering=None
    ):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ComponentUserUsageLimitFactory.get_list_url()
        offering_user = factories.OfferingUserFactory(
            offering=offering or self.fixture.resource.offering
        )

        if offering_user_is_admin:
            self.fixture.resource.project.add_user(
                offering_user.user, ProjectRole.ADMIN
            )

        payload = {
            "resource": factories.ResourceFactory.get_url(self.fixture.resource),
            "component": self.fixture.offering_component.uuid.hex,
            "user": factories.OfferingUserFactory.get_url(offering_user),
            "limit": 100,
        }
        return self.client.post(url, payload)


@ddt
class GetComponentUserUsageLimitTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.component_user_usage_limit = factories.ComponentUserUsageLimitFactory(
            resource=self.fixture.resource,
        )
        CustomerRole.OWNER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )
        ProjectRole.MANAGER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )

    @data("staff", "owner", "manager", "admin", "provider_owner", "provider_manager")
    def test_user_can_get_limits(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ComponentUserUsageLimitFactory.get_list_url()
        response = self.client.get(url)
        self.assertEqual(len(response.data), 1)

    @data("user")
    def test_user_can_not_get_limits(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ComponentUserUsageLimitFactory.get_list_url()
        response = self.client.get(url)
        self.assertEqual(len(response.data), 0)


@ddt
class UpdateComponentUserUsageLimitTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.component_user_usage_limit = factories.ComponentUserUsageLimitFactory(
            resource=self.fixture.resource,
        )
        CustomerRole.OWNER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )
        ProjectRole.MANAGER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )

    @data("staff", "owner", "manager")
    def test_user_can_update_limit(self, user):
        response = self.update_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("admin")
    def test_user_can_not_update_limit(self, user):
        response = self.update_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def update_component_user_usage_limit(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ComponentUserUsageLimitFactory.get_url(
            self.component_user_usage_limit
        )
        payload = {
            "limit": 50,
        }
        return self.client.patch(url, payload)

    def _change_account(self, method, offering):
        limit = self.component_user_usage_limit
        account = factories.OfferingUserFactory(offering=offering)
        limit.resource.project.add_user(account.user, ProjectRole.ADMIN)
        self.client.force_authenticate(self.fixture.staff)
        response = getattr(self.client, method)(
            factories.ComponentUserUsageLimitFactory.get_url(limit),
            {
                "component": limit.component.uuid.hex,
                "user": factories.OfferingUserFactory.get_url(account),
                "limit": 50,
            },
        )
        limit.refresh_from_db()
        return response, limit.user == account

    @data("patch", "put")
    def test_account_of_another_offering_is_refused(self, method):
        response, changed = self._change_account(method, factories.OfferingFactory())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("user", response.data)
        self.assertFalse(changed)

    @data("patch", "put")
    def test_stored_limit_of_such_an_account_is_editable(self, method):
        limit = self.component_user_usage_limit
        limit.user = factories.OfferingUserFactory()
        limit.save()
        limit.resource.project.add_user(limit.user.user, ProjectRole.ADMIN)
        self.client.force_authenticate(self.fixture.staff)
        response = getattr(self.client, method)(
            factories.ComponentUserUsageLimitFactory.get_url(limit),
            {
                "component": limit.component.uuid.hex,
                "user": factories.OfferingUserFactory.get_url(limit.user),
                "limit": 50,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        limit.refresh_from_db()
        self.assertEqual(limit.limit, 50)

    @data("patch", "put")
    def test_account_of_the_offering_is_accepted(self, method):
        response, changed = self._change_account(method, self.fixture.resource.offering)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(changed)

    def test_update_does_not_move_limit_to_another_resource(self):
        other = factories.ResourceFactory(
            offering=self.fixture.resource.offering, project=self.fixture.project
        )
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ComponentUserUsageLimitFactory.get_url(
            self.component_user_usage_limit
        )
        self.client.patch(url, {"resource": factories.ResourceFactory.get_url(other)})
        self.component_user_usage_limit.refresh_from_db()
        self.assertEqual(
            self.component_user_usage_limit.resource, self.fixture.resource
        )


@ddt
class DeleteComponentUserUsageLimitTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.component_user_usage_limit = factories.ComponentUserUsageLimitFactory(
            resource=self.fixture.resource,
        )
        CustomerRole.OWNER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )
        ProjectRole.MANAGER.add_permission(
            PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION
        )

    @data("staff", "owner", "manager")
    def test_user_can_delete_limit(self, user):
        response = self.delete_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data("admin")
    def test_user_can_not_delete_limit(self, user):
        response = self.delete_component_user_usage_limit(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def delete_component_user_usage_limit(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ComponentUserUsageLimitFactory.get_url(
            self.component_user_usage_limit
        )
        return self.client.delete(url)
