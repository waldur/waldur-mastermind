from datetime import timedelta

from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import fixtures
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import enums, models
from waldur_mastermind.marketplace.enums import OrderTypes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.tests import factories


class ResourceRestoreTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ServiceFixture()
        self.project = self.fixture.project
        self.plan = factories.PlanFactory()
        self.offering = self.plan.offering
        self.resource = models.Resource.objects.create(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=models.Resource.States.TERMINATED,
        )

        # Allow restore by default
        self.offering.plugin_options["can_restore_resource"] = True
        self.offering.save()

    def test_restore_terminated_resource(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, models.Resource.States.CREATING)

        order = models.Order.objects.get(
            resource=self.resource, type=enums.OrderTypes.RESTORE
        )
        self.assertIn(
            order.state,
            [
                enums.OrderStates.PENDING_CONSUMER,
                enums.OrderStates.PENDING_PROVIDER,
                enums.OrderStates.EXECUTING,
            ],
        )

    def test_restore_active_resource_fails(self):
        self.resource.state = models.Resource.States.OK
        self.resource.save()

        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_restore_not_allowed_for_regular_user(self):
        self.client.force_authenticate(self.fixture.user)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        response = self.client.post(url)
        self.assertIn(
            response.status_code,
            [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND],
        )

    def test_restore_allowed_for_service_provider_owner(self):
        sp_owner = UserFactory()
        present(self.offering.customer).add_user(sp_owner, CustomerRole.OWNER)
        CustomerRole.OWNER.add_permission(PermissionEnum.SET_RESOURCE_STATE)

        self.client.force_authenticate(sp_owner)
        url = factories.ResourceFactory.get_provider_resource_url(
            self.resource, "restore"
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_restore_not_allowed_for_consumer_organization_owner(self):
        # Owner of the consuming organization should NOT be able to restore
        self.client.force_authenticate(self.fixture.owner)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_restore_disabled_by_plugin(self):
        self.offering.plugin_options["can_restore_resource"] = False
        self.offering.save()

        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "Restoring resource is not supported for this offering type.",
            str(response.data),
        )

    def test_rejected_restore_can_be_requested_again(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")

        self.assertEqual(self.client.post(url).status_code, status.HTTP_200_OK)
        order = models.Order.objects.get(
            resource=self.resource, type=enums.OrderTypes.RESTORE
        )

        order.state = enums.OrderStates.REJECTED
        order.save()

        # A rejected restore leaves the resource terminated, which is what
        # restore_validators require — so the user can ask again.
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, models.Resource.States.TERMINATED)
        self.assertEqual(self.client.post(url).status_code, status.HTTP_200_OK)

    def refuse_restore(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        self.assertEqual(self.client.post(url).status_code, status.HTTP_200_OK)
        order = models.Order.objects.get(
            resource=self.resource, type=enums.OrderTypes.RESTORE
        )
        order.state = enums.OrderStates.REJECTED
        order.save()
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, models.Resource.States.TERMINATED)

    def test_refused_restore_invents_no_termination_date(self):
        self.refuse_restore()

        self.assertIsNone(self.resource.terminated_at)

    def test_refused_restore_keeps_the_termination_date(self):
        terminated_at = timezone.now() - timedelta(days=30)
        models.Resource.objects.filter(pk=self.resource.pk).update(
            terminated_at=terminated_at
        )

        self.refuse_restore()

        self.assertEqual(self.resource.terminated_at, terminated_at)

    def test_failed_restore_keeps_the_termination_date(self):
        terminated_at = timezone.now() - timedelta(days=30)
        models.Resource.objects.filter(pk=self.resource.pk).update(
            terminated_at=terminated_at
        )
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        self.assertEqual(self.client.post(url).status_code, status.HTTP_200_OK)
        self.resource.refresh_from_db()

        orders_services.fail_order(
            order_or_resource=self.resource, order_type=OrderTypes.RESTORE
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, models.Resource.States.ERRED)
        self.assertEqual(self.resource.terminated_at, terminated_at)

    def test_successful_restore_clears_the_termination_date(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            terminated_at=timezone.now() - timedelta(days=30)
        )
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ResourceFactory.get_url(self.resource, "restore")
        self.assertEqual(self.client.post(url).status_code, status.HTTP_200_OK)
        self.resource.refresh_from_db()

        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.RESTORE
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, models.Resource.States.OK)
        self.assertIsNone(self.resource.terminated_at)
