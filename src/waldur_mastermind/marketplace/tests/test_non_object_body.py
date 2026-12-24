"""A body that is valid JSON but not an object is refused with 400 (#1891)."""

from rest_framework import status, test

from waldur_core.core.tests.helpers import NON_OBJECT_BODIES, NonObjectBodyMixin
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories


class NonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)

    def test_provider_offering_actions(self):
        self.client.force_authenticate(self.fixture.staff)
        for action, method in (
            ("update_attributes", "post"),
            ("update_offering_component", "post"),
            ("remove_offering_component", "post"),
            ("add_partition", "post"),
            ("update_partition", "patch"),
            ("remove_partition", "post"),
            ("add_qos", "post"),
            ("update_qos", "patch"),
            ("remove_qos", "post"),
            ("add_software_catalog", "post"),
            ("update_software_catalog", "patch"),
            ("remove_software_catalog", "post"),
            ("update-user-attribute-config", "post"),
            ("update-user-attribute-config", "put"),
            ("update-user-attribute-config", "patch"),
        ):
            self.assert_non_object_body_refused(
                factories.OfferingFactory.get_url(self.offering, action), method
            )

    def test_a_user_without_permission_is_still_refused_as_before(self):
        self.client.force_authenticate(self.fixture.member)

        response = self.send_json(
            factories.OfferingFactory.get_url(self.offering, "add_partition"), []
        )

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_offering_release(self):
        self.client.force_authenticate(self.fixture.owner)

        self.assert_non_object_body_refused("/api/marketplace-offering-releases/")

    def test_resource_restore(self):
        self.offering.plugin_options["can_restore_resource"] = True
        self.offering.save()
        resource = factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=models.Resource.States.TERMINATED,
        )
        self.client.force_authenticate(self.fixture.staff)

        for url in (
            factories.ResourceFactory.get_url(resource, "restore"),
            factories.ResourceFactory.get_provider_resource_url(resource, "restore"),
        ):
            self.assert_non_object_body_refused(url)
        resource.refresh_from_db()
        self.assertEqual(resource.state, models.Resource.States.TERMINATED)

    def test_organization_auto_approval_rule(self):
        # Staff skip the permission check that reads the body, and the
        # serializer refuses it for them.
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        for user in (self.fixture.owner, structure_factories.UserFactory()):
            self.client.force_authenticate(user)
            self.assert_non_object_body_refused(
                "/api/marketplace-customer-order-auto-approvals/"
            )

    def test_offering_user(self):
        self.client.force_authenticate(self.fixture.staff)
        for body in (*NON_OBJECT_BODIES, ["offering"], ["offering", "user_uuid"]):
            with self.subTest(body=body):
                response = self.send_json(
                    factories.OfferingUserFactory.get_list_url(), body
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.OfferingUser.objects.exists())
