import datetime

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.models import Role, UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures

CIVIL_NUMBER = "EE38001010000"


class UserResourceRolesBase(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.backend_id = "c-m-abc"
        self.resource.save(update_fields=["backend_id"])
        self.offering = self.resource.offering
        self.rp = models.ResourceProject.objects.create(
            resource=self.resource, name="alpha", backend_id="p-1"
        )
        self.member = structure_factories.UserFactory(civil_number=CIVIL_NUMBER)

        self.rp_ct = ContentType.objects.get_for_model(models.ResourceProject)
        self.resource_ct = ContentType.objects.get_for_model(models.Resource)
        self.rp_role = Role.objects.create(
            name="project_member", content_type=self.rp_ct, is_system_role=False
        )
        self.resource_role = Role.objects.create(
            name="cluster_admin", content_type=self.resource_ct, is_system_role=False
        )
        models.OfferingUserAttributeConfig.objects.create(
            offering=self.offering, expose_civil_number=True
        )
        self.client.force_authenticate(self.fixture.offering_owner)

    def _grant(self, role, scope, ct):
        return UserRole.objects.create(
            user=self.member, role=role, content_type=ct, object_id=scope.id
        )

    def _get(self, civil_number=CIVIL_NUMBER):
        return self.client.get(
            marketplace_factories.OfferingFactory.get_url(
                self.offering, action="user_resource_roles"
            ),
            {"civil_number": civil_number},
        )


class OfferingUserResourceRolesTest(UserResourceRolesBase):
    def test_returns_project_and_resource_roles(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self._grant(self.resource_role, self.resource, self.resource_ct)
        response = self._get()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = sorted(response.data, key=lambda r: r["scope_type"])
        self.assertEqual(
            rows,
            [
                {
                    "scope_type": "resource",
                    "role_name": "cluster_admin",
                    "resource_uuid": self.resource.uuid.hex,
                    "resource_backend_id": "c-m-abc",
                    "resource_project_uuid": None,
                    "resource_project_backend_id": None,
                },
                {
                    "scope_type": "resource_project",
                    "role_name": "project_member",
                    "resource_uuid": self.resource.uuid.hex,
                    "resource_backend_id": "c-m-abc",
                    "resource_project_uuid": self.rp.uuid.hex,
                    "resource_project_backend_id": "p-1",
                },
            ],
        )

    def test_revoked_role_is_not_returned(self):
        user_role = self._grant(self.rp_role, self.rp, self.rp_ct)
        user_role.is_active = False
        user_role.save(update_fields=["is_active"])
        self.assertEqual(self._get().data, [])

    def test_unknown_civil_number_returns_empty_list(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        response = self._get("EE00000000000")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_roles_in_other_offerings_are_not_returned(self):
        other_rp = models.ResourceProject.objects.create(
            resource=marketplace_factories.ResourceFactory(), name="other"
        )
        self._grant(self.rp_role, other_rp, self.rp_ct)
        self.assertEqual(self._get().data, [])

    def test_soft_deleted_resource_project_is_not_returned(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self.rp.delete()
        self.assertEqual(self._get().data, [])

    def test_civil_number_is_required(self):
        response = self.client.get(
            marketplace_factories.OfferingFactory.get_url(
                self.offering, action="user_resource_roles"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_denied_when_civil_number_is_not_exposed(self):
        models.OfferingUserAttributeConfig.objects.filter(
            offering=self.offering
        ).update(expose_civil_number=False)
        self.assertEqual(self._get().status_code, status.HTTP_403_FORBIDDEN)

    def test_denied_for_user_who_is_not_the_provider(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self.client.force_authenticate(self.fixture.user)
        self.assertEqual(self._get().status_code, status.HTTP_404_NOT_FOUND)

    def test_offering_manager_may_call_it(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self.client.force_authenticate(self.fixture.offering_manager)
        response = self._get()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_deactivated_user_has_no_roles(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        self.assertEqual(self._get().data, [])

    def test_expired_role_is_not_returned(self):
        # Still marked active: expiry is enforced at read time.
        user_role = self._grant(self.rp_role, self.rp, self.rp_ct)
        user_role.expiration_time = timezone.now() - datetime.timedelta(hours=1)
        user_role.save(update_fields=["expiration_time"])
        self.assertTrue(UserRole.objects.get(pk=user_role.pk).is_active)
        self.assertEqual(self._get().data, [])

    def test_role_expiring_later_is_returned(self):
        user_role = self._grant(self.rp_role, self.rp, self.rp_ct)
        user_role.expiration_time = timezone.now() + datetime.timedelta(days=1)
        user_role.save(update_fields=["expiration_time"])
        self.assertEqual(len(self._get().data), 1)

    def test_switched_off_role_is_not_returned(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self.rp_role.is_active = False
        self.rp_role.save(update_fields=["is_active"])
        self.assertEqual(self._get().data, [])

    def test_roles_on_terminated_resource_are_not_returned(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self._grant(self.resource_role, self.resource, self.resource_ct)
        self.resource.state = models.Resource.States.TERMINATED
        self.resource.save(update_fields=["state"])
        self.assertEqual(self._get().data, [])

    def test_query_count_does_not_grow_with_roles(self):
        self._grant(self.rp_role, self.rp, self.rp_ct)
        self._grant(self.resource_role, self.resource, self.resource_ct)
        self._get()  # fill the content type and permission caches
        with CaptureQueriesContext(connection) as few:
            self.assertEqual(len(self._get().data), 2)

        for i in range(5):
            rp = models.ResourceProject.objects.create(
                resource=self.resource, name=f"rp-{i}", backend_id=f"p-{i + 2}"
            )
            self._grant(self.rp_role, rp, self.rp_ct)
            resource = marketplace_factories.ResourceFactory(
                offering=self.offering, project=self.resource.project
            )
            self._grant(self.resource_role, resource, self.resource_ct)
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(self._get().data), 12)

        # The roles, their resources and their resource projects take one
        # query each, however many there are. The first run may still fill
        # the permission caches, so it can take more, never fewer.
        self.assertLessEqual(len(many), len(few))


@override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class OfferingUserResourceRolesConsentTest(UserResourceRolesBase):
    def setUp(self):
        super().setUp()
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms",
            version="1.0",
            is_active=True,
        )
        self._grant(self.rp_role, self.rp, self.rp_ct)

    def test_provider_does_not_see_roles_without_consent(self):
        self.assertEqual(self._get().data, [])

    def test_provider_sees_roles_with_consent(self):
        models.UserOfferingConsent.objects.create(
            user=self.member, offering=self.offering, version="1.0"
        )
        self.assertEqual(len(self._get().data), 1)

    def test_staff_bypasses_the_consent_filter(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.assertEqual(len(self._get().data), 1)
