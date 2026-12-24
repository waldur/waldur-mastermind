import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.db import connection
from django.db.utils import IntegrityError
from django.test import RequestFactory
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.configuration.testing import (
    override_config as override_constance_config,
)
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    present,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    GlobalRole,
    ProjectRole,
    ServiceProviderRole,
)
from waldur_core.permissions.utils import grant_global_role
from waldur_core.structure.tests.factories import (
    CustomerFactory,
    ProjectFactory,
    UserFactory,
)
from waldur_mastermind.analytics import models as analytics_models
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.catalog import tasks as catalog_tasks
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.tasks import (
    revoke_outdated_consents,
    update_daily_consent_history,
)
from waldur_mastermind.marketplace.enums import (
    REMOTE_OFFERING,
    BillingTypes,
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.posix import glauth as posix_glauth
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.tests.factories import (
    CategoryFactory,
    OfferingComponentFactory,
    OfferingFactory,
    OrderFactory,
    PlanFactory,
    ResourceFactory,
    ServiceProviderFactory,
)
from waldur_mastermind.marketplace.user_actions import DashboardTOSAcceptanceProvider


def add_user_to_project(user, project, role=None):
    """Helper to add user to project and trigger offering user creation task."""
    if role is None:
        role = ProjectRole.MANAGER
    project.add_user(user, role)
    accounts_tasks.create_or_restore_offering_users_for_user(
        user.uuid.hex, project.uuid.hex
    )


def deactivate_tos_config(tos_config):
    tos_config.is_active = False
    tos_config.save()


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class TermsOfServiceConsentTest(APITestCase):
    def setUp(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_RESOURCES)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.ADMIN.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.MEMBER.add_permission(PermissionEnum.CREATE_ORDER)

        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        self.category = CategoryFactory()
        self.offering = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="1.0",
            is_active=True,
        )

        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        # Set resource to OK state to enable offering user creation
        self.resource.state = ResourceStates.OK
        self.resource.save()

        # Add user to project
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        self.consent_list_url = reverse("marketplace-user-offering-consent-list")
        self.consent_data = {
            "offering": self.offering.uuid,
        }

    def test_grant_consent(self):
        """Test granting consent to Terms of Service."""
        self.client.force_authenticate(user=self.user)

        response = self.client.post(self.consent_list_url, self.consent_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        consent = models.UserOfferingConsent.objects.get(
            user=self.user, offering=self.offering
        )
        self.assertIsNone(consent.revocation_date)
        self.assertEqual(consent.version, "1.0")

    def test_revoke_consent(self):
        """Test revoking consent to Terms of Service."""
        self.client.force_authenticate(user=self.user)

        # First grant consent
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        url = reverse(
            "marketplace-user-offering-consent-revoke",
            kwargs={"uuid": consent.uuid},
        )

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        consent.refresh_from_db()
        self.assertIsNotNone(consent.revocation_date)

    def test_support_and_other_users_cannot_revoke_consent(self):
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        url = reverse(
            "marketplace-user-offering-consent-revoke",
            kwargs={"uuid": consent.uuid},
        )
        self.client.force_authenticate(user=UserFactory(is_support=True))
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=UserFactory())
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        consent.refresh_from_db()
        self.assertIsNone(consent.revocation_date)

    def test_consents_cannot_be_edited_or_deleted_through_the_api(self):
        # Consents are given with create and withdrawn with revoke; no one,
        # support and the consenting user included, rewrites or deletes one.
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        url = reverse(
            "marketplace-user-offering-consent-detail",
            kwargs={"uuid": consent.uuid},
        )
        for user in (
            self.user,
            UserFactory(is_support=True),
            UserFactory(is_staff=True),
        ):
            self.client.force_authenticate(user=user)
            for method in (self.client.patch, self.client.put):
                with self.subTest(user=user, method=method.__name__):
                    response = method(url, {"version": "9.9"})
                    self.assertEqual(
                        response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
                    )
            with self.subTest(user=user, method="delete"):
                response = self.client.delete(url)
                self.assertEqual(
                    response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
                )

        consent.refresh_from_db()
        self.assertEqual(consent.version, "1.0")

    def test_only_one_active_tos_config_is_allowed(self):
        """Test that only one active ToS config is allowed."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="1.0",
        )
        with self.assertRaises(IntegrityError):
            models.OfferingTermsOfService.objects.create(
                offering=self.offering,
                terms_of_service="Test Terms of Service",
                version="1.0",
                is_active=True,
            )

    def test_consent_status_fields_in_serializer(self):
        """Test that consent status fields are included in serializer response."""
        self.client.force_authenticate(user=self.user)

        # Create consent
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Get consent via list endpoint with filtering
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        consent_data = response.data[0]
        self.assertTrue(consent_data["has_consent"])
        self.assertEqual(consent_data["version"], "1.0")
        self.assertFalse(consent_data["requires_reconsent"])

    def test_consent_status_without_consent(self):
        """Test consent status when user has not consented."""
        self.client.force_authenticate(user=self.user)

        # Get consent via list endpoint with filtering
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)  # No consents found

    def test_consent_status_requires_reconsent(self):
        """Test consent status when reconsent is required."""
        self.client.force_authenticate(user=self.user)

        # Deactivate the existing ToS config
        self.tos_config.is_active = False
        self.tos_config.save()

        # Create new ToS config that requires reconsent
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        # Create old consent
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Get consent via list endpoint with filtering
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        consent_data = response.data[0]
        self.assertTrue(consent_data["has_consent"])
        self.assertEqual(consent_data["version"], "1.0")
        self.assertTrue(consent_data["requires_reconsent"])

    def test_list_consents(self):
        """Test listing user consents."""
        self.client.force_authenticate(user=self.user)

        # Create consent
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        url = reverse("marketplace-user-offering-consent-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(consent.uuid))

    def test_list_consents_filtered_by_user(self):
        """Test listing consents filtered by user."""
        self.client.force_authenticate(user=self.user)

        # Create another user and consent
        other_user = UserFactory()
        other_consent = models.UserOfferingConsent.objects.create(
            user=other_user,
            offering=self.offering,
            version="1.0",
        )

        # Create consent for current user
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        response = self.client.get(self.consent_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should only see current user's consents
        consent_uuids = [c["uuid"] for c in response.data]
        self.assertIn(str(consent.uuid), consent_uuids)
        self.assertNotIn(str(other_consent.uuid), consent_uuids)

    def test_consent_permissions(self):
        """Test that users can only access their own consents."""
        other_user = UserFactory()
        self.client.force_authenticate(user=other_user)

        # Create consent for original user
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Try to access consent of another user
        url = reverse(
            "marketplace-user-offering-consent-detail",
            kwargs={"uuid": consent.uuid},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_offering_consent_methods(self):
        """Test Offering model consent-related methods."""
        self.assertTrue(self.offering.has_terms_of_service())

        self.assertIsNone(self.offering.check_user_consent(self.user))

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        retrieved_consent = self.offering.check_user_consent(self.user)
        self.assertEqual(retrieved_consent, consent)

        # Test get_active_consents
        active_consents = self.offering.get_active_consents()
        self.assertEqual(len(active_consents), 1)
        self.assertEqual(active_consents[0], consent)

    def test_user_offering_consent_model_methods(self):
        """Test UserOfferingConsent model methods."""
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Test is_revoked property
        self.assertFalse(consent.is_revoked)

        # Test revoke method
        consent.revoke()
        self.assertIsNotNone(consent.revocation_date)
        self.assertTrue(consent.is_revoked)

    def test_consent_with_anonymous_user(self):
        """Test consent functionality with anonymous user."""
        response = self.client.post(self.consent_list_url, self.consent_data)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_consent_with_invalid_data(self):
        """Test consent creation with invalid data."""
        self.client.force_authenticate(user=self.user)

        # Test with missing required fields
        response = self.client.post(self.consent_list_url, {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Test with non-existent offering
        data = {
            "offering": uuid.uuid4(),
        }
        response = self.client.post(self.consent_list_url, data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_consent_with_revoked_consent(self):
        """Test that revoked consent is not considered active."""
        self.client.force_authenticate(user=self.user)

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        # Check consent status via filtering - only active consents
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
                "has_consent": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_consent_across_different_projects(self):
        """Test that consent is user-offering level, not project-specific."""
        self.client.force_authenticate(user=self.user)

        other_project = ProjectFactory(customer=self.customer)
        add_user_to_project(self.user, other_project, role=ProjectRole.MANAGER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Check consent status - should be the same for both projects since consent is user-offering level
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(response.data[0]["has_consent"])

        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(response.data[0]["has_consent"])

    def test_consent_version_tracking(self):
        """Test that consent version is properly tracked."""
        self.client.force_authenticate(user=self.user)

        # Create consent with specific version
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        # Check that version is tracked
        response = self.client.get(
            self.consent_list_url,
            {
                "offering_uuid": str(self.offering.uuid),
                "user_uuid": str(self.user.uuid),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["version"], "2.0")

    def test_has_consent_filter_true(self):
        """Test has_consent filter when value is True."""
        self.client.force_authenticate(user=self.user)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        response = self.client.get(self.consent_list_url, {"has_consent": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(response.data[0]["has_consent"])

    def test_has_consent_filter_false(self):
        """Test has_consent filter when value is False."""
        self.client.force_authenticate(user=self.user)

        # Create revoked consent
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        # Test filter for inactive consents
        response = self.client.get(self.consent_list_url, {"has_consent": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertFalse(response.data[0]["has_consent"])

    def test_requires_reconsent_filter_true(self):
        """Test requires_reconsent filter when value is True."""
        self.client.force_authenticate(user=self.user)

        # Deactivate the existing ToS config
        deactivate_tos_config(self.tos_config)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        response = self.client.get(
            self.consent_list_url, {"requires_reconsent": "true"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(response.data[0]["requires_reconsent"])

    def test_requires_reconsent_filter_false(self):
        """Test requires_reconsent filter when value is False."""
        self.client.force_authenticate(user=self.user)

        # Deactivate the existing ToS config
        deactivate_tos_config(self.tos_config)

        # Create ToS that doesn't require reconsent
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=False,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        response = self.client.get(
            self.consent_list_url, {"requires_reconsent": "false"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertFalse(response.data[0]["requires_reconsent"])

    def test_requires_reconsent_filter_true_excludes_matching_version(self):
        """Test requires_reconsent=true excludes consents already on active ToS version."""
        self.client.force_authenticate(user=self.user)

        deactivate_tos_config(self.tos_config)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        response = self.client.get(
            self.consent_list_url, {"requires_reconsent": "true"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_requires_reconsent_filter_false_includes_matching_version(self):
        """Test requires_reconsent=false includes consents on active ToS version."""
        self.client.force_authenticate(user=self.user)

        deactivate_tos_config(self.tos_config)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        response = self.client.get(
            self.consent_list_url, {"requires_reconsent": "false"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertFalse(response.data[0]["requires_reconsent"])

    def test_offering_user_creation_with_consent(self):
        """Test that OfferingUser is created when user has consented to ToS."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Trigger offering user creation by adding user to project
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        # Check that OfferingUser was created
        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()
        assert offering_user is not None
        self.assertEqual(offering_user.username, self.user.username)

    def test_offering_user_creation_without_consent(self):
        """Test that OfferingUser is created when user has not consented to ToS."""
        # Don't create consent - user has not agreed to ToS

        # Trigger offering user creation by adding user to project
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()

        self.assertIsNotNone(offering_user)

    def test_offering_user_creation_for_new_resource_with_consent(self):
        """Test that OfferingUser is created for new resource when user has consented."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        new_resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        new_resource.state = ResourceStates.OK
        new_resource.save()

        orders_services.complete_order(
            order_or_resource=new_resource, order_type=OrderTypes.CREATE
        )

        # Check that OfferingUser was created
        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).exists()

        self.assertTrue(offering_user)

    def test_offering_user_creation_for_new_resource_without_consent(self):
        """Test that OfferingUser is created for new resource when user has not consented."""
        # Don't create consent - user has not agreed to ToS

        # Create a new resource to trigger offering user creation
        new_resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        new_resource.state = ResourceStates.OK
        new_resource.save()

        # Trigger the resource creation succeeded callback
        orders_services.complete_order(
            order_or_resource=new_resource, order_type=OrderTypes.CREATE
        )

        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()

        self.assertIsNotNone(offering_user)

    def test_offering_user_creation_with_revoked_consent(self):
        """Test that OfferingUser is created when consent has been revoked."""
        # Create and then revoke consent
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        # Trigger offering user creation by adding user to project
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()

        self.assertIsNotNone(offering_user)

    def test_offering_user_creation_multiple_users_with_mixed_consent(self):
        """Test offering user creation with multiple users, some with consent, some without."""
        # Create another user
        other_user = UserFactory()
        add_user_to_project(other_user, self.project, role=ProjectRole.MEMBER)

        # Create consent only for the first user
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Create a new resource to trigger offering user creation
        new_resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        new_resource.state = ResourceStates.OK
        new_resource.save()

        # Trigger the resource creation succeeded callback
        orders_services.complete_order(
            order_or_resource=new_resource, order_type=OrderTypes.CREATE
        )

        offering_user_1 = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()
        offering_user_2 = models.OfferingUser.objects.filter(
            user=other_user,
            offering=self.offering,
        ).first()

        self.assertIsNotNone(offering_user_1)
        self.assertIsNotNone(offering_user_2)

    def test_offering_user_creation_project_specific_consent(self):
        """Test that consent is user-offering level for offering user creation."""
        other_project = ProjectFactory(customer=self.customer)
        add_user_to_project(self.user, other_project, role=ProjectRole.MANAGER)

        # Create consent for the offering (not project-specific)
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Create resources in both projects
        resource_1 = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        resource_1.state = ResourceStates.OK
        resource_1.save()
        orders_services.complete_order(
            order_or_resource=resource_1, order_type=OrderTypes.CREATE
        )

        resource_2 = ResourceFactory(
            project=other_project,
            offering=self.offering,
            plan=self.plan,
        )
        resource_2.state = ResourceStates.OK
        resource_2.save()
        orders_services.complete_order(
            order_or_resource=resource_2, order_type=OrderTypes.CREATE
        )

        # Check that OfferingUser was created for the user in both projects (same user-offering)
        offering_user = models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).first()

        self.assertIsNotNone(offering_user)

    def test_user_without_consent_hidden_from_service_provider(self):
        """Test that users without consent are hidden from service provider views."""
        # Don't create consent - user has not agreed to ToS

        # Service provider should NOT see the user (no consent)
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertNotIn(str(self.user.uuid), user_uuids)

    def test_granting_consent_makes_user_visible_to_service_provider(self):
        """Test that granting consent makes user visible to service provider views."""
        # Start without consent
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        # User should not be visible initially
        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertNotIn(str(self.user.uuid), user_uuids)

        # Grant consent
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # User should now be visible
        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)

    def test_consent_revocation_hides_user_from_service_provider(self):
        """Test that revoking consent hides user from service provider views."""
        # Create consent first
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Service provider should see the user (with consent)
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)

        consent.revoke()

        # Service provider should no longer see the user (without consent)
        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertNotIn(str(self.user.uuid), user_uuids)

    def test_staff_and_support_can_see_all_users_regardless_of_consent(self):
        """Test that staff and support users can see all offering users regardless of consent."""
        # Don't create consent - user has not agreed to ToS

        # Staff user should see the user (despite no consent)
        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(user=staff_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)

        # Support user should also see the user (despite no consent)
        support_user = UserFactory(is_support=True)
        self.client.force_authenticate(user=support_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)

    def test_user_can_see_own_offering_user_record_without_consent(self):
        """Test that users can see their own OfferingUser record even without consent."""

        # User should be able to see their own OfferingUser record
        self.client.force_authenticate(user=self.user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)

    def test_mixed_consent_visibility(self):
        """Test that SP sees only consented users when multiple users have mixed consent status."""
        # Create another user without consent
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        # Create third user with consent
        user_with_consent = UserFactory()
        add_user_to_project(user_with_consent, self.project, role=ProjectRole.MEMBER)
        models.UserOfferingConsent.objects.create(
            user=user_with_consent,
            offering=self.offering,
            version="1.0",
        )

        # Grant consent to main test user too
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Service provider should only see users with consent
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]

        # Should see users with consent
        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertIn(str(user_with_consent.uuid), user_uuids)

        # Should NOT see user without consent
        self.assertNotIn(str(user_without_consent.uuid), user_uuids)

    def test_inactive_consent_hides_user(self):
        """Test that users with revoked consent are hidden from service providers."""
        # Create and revoke consent
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()  # Revoked consent

        # Service provider should NOT see the user (revoked consent)
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertNotIn(str(self.user.uuid), user_uuids)

    def test_consent_revocation_no_offering_user(self):
        """Test that revoking consent handles case where no OfferingUser exists."""
        new_user = UserFactory()
        # Add user to project and delete offering user
        add_user_to_project(new_user, self.project, role=ProjectRole.MEMBER)
        models.OfferingUser.objects.filter(
            user=new_user,
            offering=self.offering,
        ).delete()

        # Create consent but no offering user
        consent = models.UserOfferingConsent.objects.create(
            user=new_user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        offering_user = models.OfferingUser.objects.filter(
            user=new_user,
            offering=self.offering,
        ).exists()
        self.assertFalse(offering_user)

    def test_order_creation_requires_consent(self):
        """Test that order creation requires at least one user to consent to ToS."""
        self.client.force_authenticate(user=self.user)

        # Try to create an order with consent
        order_data = {
            "offering": OfferingFactory.get_public_url(self.offering),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "Test Resource"},
            "accepting_terms_of_service": True,
        }
        url = OrderFactory.get_list_url()
        response = self.client.post(url, order_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the order was created
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(order.offering, self.offering)
        self.assertEqual(order.project, self.project)
        self.assertEqual(order_data["attributes"]["name"], order.attributes["name"])

    def test_order_creation_without_tos_does_not_require_consent(self):
        """Test that order creation for offerings without ToS does not require consent."""
        # Create an offering without ToS
        offering_without_tos = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
        )
        plan_without_tos = PlanFactory(offering=offering_without_tos)

        self.client.force_authenticate(user=self.user)

        # should work since no ToS
        order_data = {
            "offering": OfferingFactory.get_public_url(offering_without_tos),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(plan_without_tos),
            "attributes": {"name": "Test Resource"},
            "accepting_terms_of_service": True,
        }

        response = self.client.post(OrderFactory.get_list_url(), order_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(order.offering, offering_without_tos)
        self.assertEqual(order.project, self.project)

    def test_order_creation_with_multiple_users_consent(self):
        """Test that order creation works when multiple users have consented."""
        # Create another user and add to project
        other_user = UserFactory()
        add_user_to_project(other_user, self.project, role=ProjectRole.MEMBER)

        # Grant consent to the other user (not the current user)
        models.UserOfferingConsent.objects.create(
            user=other_user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        # Create order should work since at least one user has agreed to ToS
        order_data = {
            "offering": OfferingFactory.get_public_url(self.offering),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "Test Resource"},
            "accepting_terms_of_service": True,
        }

        response = self.client.post(OrderFactory.get_list_url(), order_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(order.offering, self.offering)
        self.assertEqual(order.project, self.project)

    def test_order_creation_with_revoked_consent_succeeds_when_reconsenting(self):
        """Test that order creation succeeds when reconsenting to the ToS."""
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Revoke consent
        consent.revoke()

        self.client.force_authenticate(user=self.user)

        # Try to create an order - should fail since consent was revoked
        order_data = {
            "offering": OfferingFactory.get_public_url(self.offering),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "Test Resource"},
            "accepting_terms_of_service": True,  # This reconsents to the ToS for the user
        }

        response = self.client.post(OrderFactory.get_list_url(), order_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        consent.refresh_from_db()
        self.assertIsNone(consent.revocation_date)
        self.assertEqual(consent.version, self.tos_config.version)

    def test_order_with_accepted_terms_records_consent_without_offering_users(self):
        # Consent is recorded whether or not the provider creates offering
        # users: a remote offering, for one, pushes only consenting users.
        self.offering.plugin_options = {}
        self.offering.save()
        self.client.force_authenticate(user=self.user)
        order_data = {
            "offering": OfferingFactory.get_public_url(self.offering),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "Test Resource"},
            "accepting_terms_of_service": True,
        }

        response = self.client.post(OrderFactory.get_list_url(), order_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        consent = models.UserOfferingConsent.objects.get(
            user=self.user, offering=self.offering
        )
        self.assertIsNone(consent.revocation_date)
        self.assertEqual(consent.version, self.tos_config.version)

    def test_order_without_accepted_terms_is_placed(self):
        # Ordering is not use of the resource: the terms are asked of the
        # project team before they get access, not of the orderer.
        for plugin_options in (
            {},
            {"service_provider_can_create_offering_user": True},
        ):
            with self.subTest(plugin_options=plugin_options):
                self.offering.plugin_options = plugin_options
                self.offering.save()
                self.client.force_authenticate(user=self.user)
                order_data = {
                    "offering": OfferingFactory.get_public_url(self.offering),
                    "project": ProjectFactory.get_url(self.project),
                    "plan": PlanFactory.get_public_url(self.plan),
                    "attributes": {"name": "Test Resource"},
                }

                response = self.client.post(OrderFactory.get_list_url(), order_data)

                self.assertEqual(
                    response.status_code, status.HTTP_201_CREATED, response.data
                )
        self.assertFalse(
            models.UserOfferingConsent.objects.filter(
                user=self.user, offering=self.offering
            ).exists()
        )

    def test_order_creation_succeeds_when_admin_user(self):
        """Test that order creation succeeds when admin user."""
        self.client.force_authenticate(user=UserFactory(is_staff=True))
        order_data = {
            "offering": OfferingFactory.get_public_url(self.offering),
            "project": ProjectFactory.get_url(self.project),
            "plan": PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "Test Resource"},
        }
        response = self.client.post(OrderFactory.get_list_url(), order_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_conditional_consent_filtering_when_enabled(self):
        """Test that consent filtering is applied when ENFORCE_USER_CONSENT_FOR_OFFERINGS is True."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]

        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertNotIn(str(user_without_consent.uuid), user_uuids)

    def test_conditional_consent_filtering_when_disabled(self):
        """Test that consent filtering is NOT applied when ENFORCE_USER_CONSENT_FOR_OFFERINGS is False."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Service provider should see all users when enforcement is disabled
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get("/api/marketplace-offering-users/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            user_uuids = [ou["user_uuid"] for ou in response.data]

            self.assertIn(str(self.user.uuid), user_uuids)
            self.assertIn(str(user_without_consent.uuid), user_uuids)

    def test_conditional_consent_filtering_single_offering_with_tos(self):
        """Test consent filtering for a single offering that has ToS requirements."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]

        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertNotIn(str(user_without_consent.uuid), user_uuids)

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get("/api/marketplace-offering-users/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            user_uuids = [ou["user_uuid"] for ou in response.data]

            self.assertIn(str(self.user.uuid), user_uuids)
            self.assertIn(str(user_without_consent.uuid), user_uuids)

    def test_conditional_consent_filtering_offering_users_endpoint(self):
        """Test that the OfferingUsers endpoint respects the conditional consent filtering."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]

        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertNotIn(str(user_without_consent.uuid), user_uuids)

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get("/api/marketplace-offering-users/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            user_uuids = [ou["user_uuid"] for ou in response.data]

            self.assertIn(str(self.user.uuid), user_uuids)
            self.assertIn(str(user_without_consent.uuid), user_uuids)

    def test_conditional_consent_filtering_customer_users_endpoint(self):
        """Test that the customer users endpoint respects the conditional consent filtering."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)
        self.customer.add_user(self.user, CustomerRole.OWNER)

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-provider-offerings/{self.offering.uuid}/list_customer_users/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [user["uuid"] for user in response.data]

        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertNotIn(str(user_without_consent.uuid), user_uuids)

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get(
                f"/api/marketplace-provider-offerings/{self.offering.uuid}/list_customer_users/"
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            user_uuids = [user["uuid"] for user in response.data]

            # Should see both users when enforcement is disabled
            self.assertIn(str(self.user.uuid), user_uuids)
            self.assertIn(str(user_without_consent.uuid), user_uuids)

    def test_user_visibility_only_for_non_tos_offering_when_no_consent(self):
        """Test that users without consent only appear for non-ToS offerings."""
        offering_no_tos = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            category=self.category,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        plan_no_tos = PlanFactory(offering=offering_no_tos)

        user_no_consent = UserFactory()

        project2 = ProjectFactory(customer=self.customer)

        resource_tos = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        resource_tos.state = ResourceStates.OK
        resource_tos.save()

        resource_no_tos = ResourceFactory(
            project=project2,
            offering=offering_no_tos,
            plan=plan_no_tos,
        )
        resource_no_tos.state = ResourceStates.OK
        resource_no_tos.save()

        add_user_to_project(user_no_consent, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(user_no_consent, project2, role=ProjectRole.MANAGER)

        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)

        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user_uuids = [ou["user_uuid"] for ou in response.data]

        self.assertIn(str(user_no_consent.uuid), user_uuids)

        # Verify user only appears for the non-ToS offering
        user_records = [
            ou for ou in response.data if ou["user_uuid"] == str(user_no_consent.uuid)
        ]
        self.assertEqual(len(user_records), 1)

        offering_uuids_for_user = [ou["offering_uuid"] for ou in user_records]
        self.assertIn(str(offering_no_tos.uuid), offering_uuids_for_user)
        self.assertNotIn(str(self.offering.uuid), offering_uuids_for_user)

        response = self.client.get(
            f"/api/marketplace-provider-offerings/{self.offering.uuid}/list_customer_users/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        customer_user_uuids = [user["uuid"] for user in response.data]

        self.assertNotIn(str(user_no_consent.uuid), customer_user_uuids)

        response = self.client.get(
            f"/api/marketplace-provider-offerings/{offering_no_tos.uuid}/list_customer_users/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        no_tos_customer_user_uuids = [user["uuid"] for user in response.data]

        # Should see user for non-ToS offering
        self.assertIn(str(user_no_consent.uuid), no_tos_customer_user_uuids)

    def test_conditional_consent_filtering_mixed_offerings(self):
        """Test consent filtering with mixed offerings (some with ToS, some without)."""
        offering_without_tos = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        plan_without_tos = PlanFactory(offering=offering_without_tos)
        resource_without_tos = ResourceFactory(
            project=self.project,
            offering=offering_without_tos,
            plan=plan_without_tos,
        )
        resource_without_tos.state = ResourceStates.OK
        resource_without_tos.save()

        # Create another user without consent for the main offering
        user_without_consent = UserFactory()

        # Create a THIRD user who also has no consent for main offering
        user_no_consent_main = UserFactory()

        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)
        add_user_to_project(user_no_consent_main, self.project, role=ProjectRole.MEMBER)

        # Create consent only for the main user for the main offering
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Service provider should see all users for offerings without ToS
        service_provider_user = UserFactory()
        present(self.offering.customer).add_user(
            service_provider_user, CustomerRole.OWNER
        )
        self.client.force_authenticate(user=service_provider_user)
        response = self.client.get("/api/marketplace-offering-users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]

        # Should see user with consent for main offering and user without consent for non-ToS offering
        # 5 offering users, but only 3 users should be visible
        self.assertEqual(len(user_uuids), 3)
        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertIn(str(user_without_consent.uuid), user_uuids)

        self.assertIn(str(user_no_consent_main.uuid), user_uuids)

        user_no_consent_main_records = [
            ou
            for ou in response.data
            if ou["user_uuid"] == str(user_no_consent_main.uuid)
        ]

        self.assertEqual(len(user_no_consent_main_records), 1)
        self.assertEqual(
            user_no_consent_main_records[0]["offering_uuid"],
            str(offering_without_tos.uuid),
        )

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get("/api/marketplace-offering-users/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            user_uuids = [ou["user_uuid"] for ou in response.data]

            # Should see ALL users when enforcement is disabled
            self.assertIn(str(self.user.uuid), user_uuids)
            self.assertIn(str(user_without_consent.uuid), user_uuids)
            self.assertIn(str(user_no_consent_main.uuid), user_uuids)
            self.assertEqual(len(user_uuids), 5)

    def test_glauth_excludes_users_without_consent(self):
        """glauth must not emit OfferingUsers lacking active ToS consent."""
        user_with_consent = self.user
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        models.UserOfferingConsent.objects.create(
            user=user_with_consent,
            offering=self.offering,
            version="1.0",
        )

        # Ensure both have OfferingUser rows with usernames (revoke/bypass path).
        for user in (user_with_consent, user_without_consent):
            ou, _ = models.OfferingUser.objects.get_or_create(
                user=user,
                offering=self.offering,
                defaults={"username": user.username},
            )
            if not ou.username:
                ou.username = user.username
                ou.save(update_fields=["username"])

        tree = posix_glauth.build_glauth_tree(self.offering)
        tree_usernames = {ou.username for ou in tree["_offering_users"]}

        self.assertIn(user_with_consent.username, tree_usernames)
        self.assertNotIn(user_without_consent.username, tree_usernames)

    def test_glauth_excludes_users_after_consent_revoked(self):
        """Revoking consent removes the user from glauth export."""
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        ou, _ = models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
            defaults={"username": self.user.username},
        )
        if not ou.username:
            ou.username = self.user.username
            ou.save(update_fields=["username"])

        tree = posix_glauth.build_glauth_tree(self.offering)
        self.assertIn(self.user.username, {o.username for o in tree["_offering_users"]})

        consent.revoke()

        tree = posix_glauth.build_glauth_tree(self.offering)
        self.assertNotIn(
            self.user.username, {o.username for o in tree["_offering_users"]}
        )

    def test_glauth_includes_all_users_when_consent_enforcement_disabled(self):
        """Without ENFORCE_USER_CONSENT_FOR_OFFERINGS, glauth keeps all users."""
        user_without_consent = UserFactory()
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.MEMBER)

        for user in (self.user, user_without_consent):
            ou, _ = models.OfferingUser.objects.get_or_create(
                user=user,
                offering=self.offering,
                defaults={"username": user.username},
            )
            if not ou.username:
                ou.username = user.username
                ou.save(update_fields=["username"])

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            tree = posix_glauth.build_glauth_tree(self.offering)
            tree_usernames = {ou.username for ou in tree["_offering_users"]}
            self.assertIn(self.user.username, tree_usernames)
            self.assertIn(user_without_consent.username, tree_usernames)

    def test_glauth_includes_users_for_offering_without_tos(self):
        """Offerings without active ToS are unaffected by consent filtering."""
        offering_no_tos = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            category=self.category,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        user_no_consent = UserFactory()
        models.OfferingUser.objects.create(
            user=user_no_consent,
            offering=offering_no_tos,
            username=user_no_consent.username,
        )

        tree = posix_glauth.build_glauth_tree(offering_no_tos)
        tree_usernames = {ou.username for ou in tree["_offering_users"]}
        self.assertIn(user_no_consent.username, tree_usernames)

    def test_offering_user_serializer_consent_fields_with_consent(self):
        """Test that OfferingUserSerializer includes consent fields when user has consent."""
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        offering_user, created = models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-offering-users/{offering_user.uuid}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("has_consent", response.data)
        self.assertIn("requires_reconsent", response.data)
        self.assertTrue(response.data["has_consent"])
        self.assertFalse(response.data["requires_reconsent"])

        # Check consent_data field
        self.assertIn("consent_data", response.data)
        self.assertIsNotNone(response.data["consent_data"])
        self.assertEqual(response.data["consent_data"]["uuid"], str(consent.uuid))
        self.assertEqual(response.data["consent_data"]["version"], "1.0")
        self.assertIn("agreement_date", response.data["consent_data"])

    def test_offering_user_serializer_consent_fields_without_consent(self):
        """Test that OfferingUserSerializer includes consent fields when user has no consent."""
        offering_user, created = models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-offering-users/{offering_user.uuid}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("has_consent", response.data)
        self.assertIn("requires_reconsent", response.data)
        self.assertFalse(response.data["has_consent"])
        self.assertFalse(response.data["requires_reconsent"])
        self.assertIn("offering_has_active_tos", response.data)
        self.assertTrue(response.data["offering_has_active_tos"])

        # Check consent_data field is None when no consent
        self.assertIn("consent_data", response.data)
        self.assertIsNone(response.data["consent_data"])

    def test_offering_user_serializer_consent_data_none_when_feature_disabled(self):
        """Test that consent_data is None when ENFORCE_USER_CONSENT_FOR_OFFERINGS is disabled."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        offering_user, created = models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        self.client.force_authenticate(user=self.user)

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get(
                f"/api/marketplace-offering-users/{offering_user.uuid}/"
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

            # consent_data should be None when feature is disabled
            self.assertIn("consent_data", response.data)
            self.assertIsNone(response.data["consent_data"])

    def test_offering_user_serializer_consent_data_with_revoked_consent(self):
        """Test that consent_data returns data even when consent is revoked.

        The consent_data field returns any consent for the user (not just active ones)
        to show consent history. The has_consent field indicates if consent is active.
        """
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        offering_user, created = models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-offering-users/{offering_user.uuid}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertFalse(response.data["has_consent"])

        self.assertIn("consent_data", response.data)
        self.assertIsNotNone(response.data["consent_data"])
        self.assertEqual(response.data["consent_data"]["uuid"], str(consent.uuid))
        self.assertEqual(response.data["consent_data"]["version"], "1.0")
        self.assertIn("agreement_date", response.data["consent_data"])

    def test_offering_user_filter_has_consent_true(self):
        """Test filtering offering users by has_consent=true with specific user_uuid."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # This user should not be visible because they don't have consent and the view filters them out
        other_user = UserFactory()
        add_user_to_project(other_user, self.project, role=ProjectRole.MEMBER)
        other_offering_user, created = models.OfferingUser.objects.get_or_create(
            user=other_user,
            offering=self.offering,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"user_uuid": str(self.user.uuid), "has_consent": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertEqual(len(user_uuids), 1)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"user_uuid": str(other_user.uuid), "has_consent": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertEqual(len(user_uuids), 0)

    def test_offering_user_filter_has_consent_false(self):
        """Test filtering offering users by has_consent=false with specific user_uuid."""
        other_user = UserFactory()
        add_user_to_project(other_user, self.project, role=ProjectRole.MEMBER)

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"user_uuid": str(self.user.uuid), "has_consent": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(self.user.uuid), user_uuids)
        self.assertEqual(len(user_uuids), 1)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"user_uuid": str(other_user.uuid), "has_consent": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertEqual(len(user_uuids), 0)

        # Add consent for other user
        models.UserOfferingConsent.objects.create(
            user=other_user,
            offering=self.offering,
            version="1.0",
        )
        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"user_uuid": str(other_user.uuid), "has_consent": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user_uuids = [ou["user_uuid"] for ou in response.data]
        self.assertIn(str(other_user.uuid), user_uuids)

    def test_offering_user_response_includes_offering_has_active_tos(self):
        """OfferingUser response should include offering_has_active_tos flag."""
        offering_without_tos = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        plan_without_tos = PlanFactory(offering=offering_without_tos)
        resource_without_tos = ResourceFactory(
            project=self.project,
            offering=offering_without_tos,
            plan=plan_without_tos,
        )
        resource_without_tos.state = ResourceStates.OK
        resource_without_tos.save()
        orders_services.complete_order(
            order_or_resource=resource_without_tos, order_type=OrderTypes.CREATE
        )
        accounts_tasks.create_or_restore_offering_users_for_user(
            self.user.uuid.hex, self.project.uuid.hex
        )

        offering_user_with_tos = models.OfferingUser.objects.get(
            user=self.user, offering=self.offering
        )
        offering_user_without_tos = models.OfferingUser.objects.get(
            user=self.user, offering=offering_without_tos
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-offering-users/{offering_user_with_tos.uuid}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["offering_has_active_tos"])

        response = self.client.get(
            f"/api/marketplace-offering-users/{offering_user_without_tos.uuid}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["offering_has_active_tos"])

    def test_offering_user_filter_offering_has_active_tos(self):
        """Test filtering offering users by offering_has_active_tos."""
        offering_without_tos = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        plan_without_tos = PlanFactory(offering=offering_without_tos)
        resource_without_tos = ResourceFactory(
            project=self.project,
            offering=offering_without_tos,
            plan=plan_without_tos,
        )
        resource_without_tos.state = ResourceStates.OK
        resource_without_tos.save()
        orders_services.complete_order(
            order_or_resource=resource_without_tos, order_type=OrderTypes.CREATE
        )
        accounts_tasks.create_or_restore_offering_users_for_user(
            self.user.uuid.hex, self.project.uuid.hex
        )

        offering_user_with_tos = models.OfferingUser.objects.get(
            user=self.user, offering=self.offering
        )
        offering_user_without_tos = models.OfferingUser.objects.get(
            user=self.user, offering=offering_without_tos
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"offering_has_active_tos": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        offering_user_uuids = {ou["uuid"] for ou in response.data}
        self.assertIn(str(offering_user_with_tos.uuid), offering_user_uuids)
        self.assertNotIn(str(offering_user_without_tos.uuid), offering_user_uuids)

        response = self.client.get(
            "/api/marketplace-offering-users/",
            {"offering_has_active_tos": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        offering_user_uuids = {ou["uuid"] for ou in response.data}
        self.assertIn(str(offering_user_without_tos.uuid), offering_user_uuids)
        self.assertNotIn(str(offering_user_with_tos.uuid), offering_user_uuids)


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ProviderOfferingToSManagementViewsetTest(APITestCase):
    """Test cases for ProviderOfferingToSManagementViewset."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        self.service_provider = ServiceProviderFactory(customer=self.customer)

        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
            },
        )
        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Initial terms of service",
            terms_of_service_link="https://example.com/tos",
            version="1.0",
            is_active=True,
        )
        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()

        self.customer.add_user(self.user, CustomerRole.OWNER)

        self.list_url = "/api/marketplace-offering-terms-of-service/"
        self.detail_url = (
            f"/api/marketplace-offering-terms-of-service/{self.tos_config.uuid}/"
        )

    def test_list_terms_of_service_configs(self):
        """Test listing ToS configurations."""
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(self.tos_config.uuid))
        self.assertEqual(
            response.data[0]["terms_of_service"], "Initial terms of service"
        )
        self.assertEqual(response.data[0]["version"], "1.0")

    def test_create_terms_of_service_config(self):
        """Test creating a new ToS configuration."""
        self.client.force_authenticate(user=self.user)

        # Deactivate the existing ToS config
        deactivate_tos_config(self.tos_config)

        offering_url = OfferingFactory.get_url(self.offering)
        data = {
            "offering": offering_url,
            "terms_of_service": "New terms of service",
            "terms_of_service_link": "https://example.com/new-tos",
            "version": "2.0",
            "requires_reconsent": True,
        }

        response = self.client.post(self.list_url, data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the ToS config was created
        tos_config = models.OfferingTermsOfService.objects.get(version="2.0")
        self.assertEqual(tos_config.terms_of_service, "New terms of service")
        self.assertTrue(tos_config.requires_reconsent)

    def test_creating_active_tos_deactivates_existing_active_tos(self):
        self.client.force_authenticate(user=self.user)
        data = {
            "offering": OfferingFactory.get_url(self.offering),
            "terms_of_service": "New terms of service",
            "version": "2.0",
            "requires_reconsent": True,
            "is_active": True,
        }

        response = self.client.post(self.list_url, data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.tos_config.refresh_from_db()
        self.assertFalse(self.tos_config.is_active)
        new_tos = models.OfferingTermsOfService.objects.get(version="2.0")
        self.assertTrue(new_tos.is_active)
        self.assertEqual(
            list(self.offering.terms_of_service_configs.filter(is_active=True)),
            [new_tos],
        )

    def test_creating_active_tos_logs_replacement_event(self):
        self.client.force_authenticate(user=self.user)
        data = {
            "offering": OfferingFactory.get_url(self.offering),
            "terms_of_service": "New terms of service",
            "version": "2.0",
            "is_active": True,
        }

        response = self.client.post(self.list_url, data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        event = Event.objects.get(event_type="terms_of_service_replaced")
        self.assertIn("version 1.0", event.message)
        self.assertIn("version 2.0", event.message)
        self.assertTrue(Feed.objects.filter(scope=self.offering, event=event).exists())

    def test_creating_active_tos_without_existing_active_tos_deactivates_nothing(
        self,
    ):
        self.client.force_authenticate(user=self.user)
        deactivate_tos_config(self.tos_config)
        data = {
            "offering": OfferingFactory.get_url(self.offering),
            "terms_of_service": "New terms of service",
            "version": "2.0",
            "is_active": True,
        }

        response = self.client.post(self.list_url, data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(
            Event.objects.filter(event_type="terms_of_service_replaced").exists()
        )

    def test_creating_active_tos_does_not_touch_other_offerings(self):
        self.client.force_authenticate(user=self.user)
        other_offering = OfferingFactory(customer=self.customer)
        other_tos = models.OfferingTermsOfService.objects.create(
            offering=other_offering, version="1.0", is_active=True
        )
        data = {
            "offering": OfferingFactory.get_url(self.offering),
            "terms_of_service": "New terms of service",
            "version": "2.0",
            "is_active": True,
        }

        response = self.client.post(self.list_url, data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        other_tos.refresh_from_db()
        self.assertTrue(other_tos.is_active)

    def test_create_inactive_terms_of_service_config_with_existing_active_tos(self):
        """Test creating an inactive ToS configuration when an active one exists."""
        self.client.force_authenticate(user=self.user)
        data = {
            "offering": OfferingFactory.get_url(self.offering),
            "terms_of_service": "Inactive terms of service",
            "version": "2.0",
            "requires_reconsent": True,
            "is_active": False,  # Inactive
        }

        response = self.client.post(self.list_url, data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the ToS config was created
        tos_config = models.OfferingTermsOfService.objects.get(version="2.0")
        self.assertEqual(tos_config.terms_of_service, "Inactive terms of service")
        self.assertFalse(tos_config.is_active)
        self.assertTrue(tos_config.requires_reconsent)

    def test_service_provider_users_endpoint_filter(self):
        """Test that ServiceProviderUsersViewSet works after fixing the resource relationship."""
        service_provider_user = UserFactory()
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)
        self.customer.add_user(service_provider_user, CustomerRole.OWNER)
        self.client.force_authenticate(user=service_provider_user)

        user1 = UserFactory()
        user2 = UserFactory()
        user3 = UserFactory()

        add_user_to_project(user1, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(user2, self.project, role=ProjectRole.ADMIN)
        add_user_to_project(user3, self.project, role=ProjectRole.MEMBER)

        # Create user consents for ToS-required offerings
        models.UserOfferingConsent.objects.create(
            user=user1,
            offering=self.offering,
            version="1.0",
        )
        models.UserOfferingConsent.objects.create(
            user=user2,
            offering=self.offering,
            version="1.0",
        )

        url = f"/api/marketplace-service-providers/{self.service_provider.uuid}/users/"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data

        # Should only return users who have ToS consent
        returned_user_ids = [user["uuid"] for user in data]
        self.assertIn(str(user1.uuid), returned_user_ids)
        self.assertIn(str(user2.uuid), returned_user_ids)

    def test_service_provider_users_endpoint_without_tos_offering(self):
        """Test that users are visible when using offerings without ToS requirements."""
        service_provider_user = UserFactory()
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)
        self.customer.add_user(service_provider_user, CustomerRole.OWNER)
        self.client.force_authenticate(user=service_provider_user)

        # Create an offering WITHOUT terms of service
        offering_without_tos = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
            },
        )

        user_without_tos = UserFactory()
        user_without_tos2 = UserFactory()

        add_user_to_project(user_without_tos, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(user_without_tos2, self.project, role=ProjectRole.ADMIN)

        models.OfferingUser.objects.create(
            user=user_without_tos,
            offering=offering_without_tos,
        )
        models.OfferingUser.objects.create(
            user=user_without_tos2,
            offering=offering_without_tos,
        )

        user_no_resource = UserFactory()
        add_user_to_project(user_no_resource, self.project, role=ProjectRole.MEMBER)

        url = f"/api/marketplace-service-providers/{self.service_provider.uuid}/users/"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data
        returned_user_ids = [user["uuid"] for user in data]
        self.assertIn(str(user_without_tos.uuid), returned_user_ids)
        self.assertIn(str(user_without_tos2.uuid), returned_user_ids)

        self.assertNotIn(str(user_no_resource.uuid), returned_user_ids)

    def test_service_provider_users_endpoint_works_when_consent_disabled(self):
        """Test that the endpoint works when ENFORCE_USER_CONSENT_FOR_OFFERINGS is False."""
        service_provider_user = UserFactory()
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)
        self.customer.add_user(service_provider_user, CustomerRole.OWNER)
        self.client.force_authenticate(user=service_provider_user)

        url = f"/api/marketplace-service-providers/{self.service_provider.uuid}/users/"

        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(len(response.data), 1)

    def test_marketplace_provider_customer_serializer_with_tos_consent(self):
        """Test that MarketplaceProviderCustomerSerializer.get_users_qs works with ToS consent."""
        service_provider_user = UserFactory()
        CustomerRole.OWNER.add_permission(
            PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS
        )
        self.customer.add_user(service_provider_user, CustomerRole.OWNER)
        self.client.force_authenticate(user=service_provider_user)

        # Create users with ToS consent
        user_with_consent = UserFactory()
        user_without_consent = UserFactory()

        # Add users to project
        add_user_to_project(user_with_consent, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(user_without_consent, self.project, role=ProjectRole.ADMIN)

        # Create consent for one user
        models.UserOfferingConsent.objects.create(
            user=user_with_consent,
            offering=self.offering,
            version="1.0",
        )

        url = f"/api/marketplace-service-providers/{self.service_provider.uuid}/customers/"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return the customer
        self.assertEqual(len(response.data), 1)
        customer_data = response.data[0]

        # Check that users_count reflects only users with consent
        self.assertEqual(customer_data["users_count"], 1)

        # Check that users field contains only the user with consent
        users_data = customer_data["users"]
        self.assertEqual(len(users_data), 1)
        self.assertEqual(users_data[0]["uuid"], str(user_with_consent.uuid))

    def test_update_terms_of_service_config(self):
        """Test updating an existing ToS configuration."""
        self.client.force_authenticate(user=self.user)

        data = {
            "terms_of_service": "Updated terms of service",
            "requires_reconsent": True,  # Cannot be changed protected field
        }

        response = self.client.patch(self.detail_url, data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify the ToS config was updated
        self.tos_config.refresh_from_db()
        self.assertEqual(self.tos_config.terms_of_service, "Updated terms of service")
        self.assertEqual(self.tos_config.version, "1.0")
        self.assertFalse(self.tos_config.requires_reconsent)

    def test_update_terms_of_service_version_cannot_be_changed(self):
        """Test that the version cannot be changed."""
        self.client.force_authenticate(user=self.user)

        data = {"version": "1.1"}
        response = self.client.patch(self.detail_url, data)
        self.tos_config.refresh_from_db()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.tos_config.version, "1.0")

    def test_activating_tos_deactivates_existing_active_tos(self):
        self.client.force_authenticate(user=self.user)

        other_tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Other terms of service",
            terms_of_service_link="https://example.com/other-tos",
            version="2.0",
            is_active=False,
        )

        data = {"is_active": True}
        other_detail_url = (
            f"/api/marketplace-offering-terms-of-service/{other_tos_config.uuid}/"
        )

        response = self.client.patch(other_detail_url, data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.tos_config.refresh_from_db()
        other_tos_config.refresh_from_db()
        self.assertFalse(self.tos_config.is_active)
        self.assertTrue(other_tos_config.is_active)
        self.assertTrue(
            Event.objects.filter(event_type="terms_of_service_replaced").exists()
        )

    def test_resubmitting_active_flag_on_active_tos_deactivates_nothing(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.patch(self.detail_url, {"is_active": True})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.tos_config.refresh_from_db()
        self.assertTrue(self.tos_config.is_active)
        self.assertFalse(
            Event.objects.filter(event_type="terms_of_service_replaced").exists()
        )

    def test_delete_terms_of_service_config(self):
        """Test deleting a ToS configuration."""
        self.client.force_authenticate(user=self.user)

        response = self.client.delete(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # Verify the ToS config was deleted
        self.assertFalse(
            models.OfferingTermsOfService.objects.filter(
                uuid=self.tos_config.uuid
            ).exists()
        )

    def test_create_terms_of_service_config_requires_permission(self):
        """Test that creating ToS config requires proper permissions."""
        user_without_permission = UserFactory()
        add_user_to_project(
            user_without_permission, self.project, role=ProjectRole.MEMBER
        )
        self.client.force_authenticate(user=user_without_permission)
        offering_url = OfferingFactory.get_url(self.offering)
        data = {
            "offering": offering_url,
            "terms_of_service": "New terms",
            "version": "2.0",
        }

        response = self.client.post(self.list_url, data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_filter_terms_of_service_by_offering(self):
        """Test filtering ToS configurations by offering."""
        self.client.force_authenticate(user=self.user)

        other_offering = OfferingFactory(customer=self.customer)
        models.OfferingTermsOfService.objects.create(
            offering=other_offering,
            terms_of_service="Other terms",
            version="1.0",
        )

        response = self.client.get(
            f"{self.list_url}?offering_uuid={self.offering.uuid}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(self.tos_config.uuid))

    def test_filter_terms_of_service_by_active_status(self):
        """Test filtering ToS configurations by active status."""
        self.client.force_authenticate(user=self.user)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Inactive terms",
            version="2.0",
            is_active=False,
        )

        response = self.client.get(self.list_url, {"is_active": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(self.tos_config.uuid))

    def test_terms_of_service_version_tracking(self):
        """Test that ToS version tracking works correctly."""
        self.client.force_authenticate(user=self.user)

        # Deactivate the existing ToS config
        deactivate_tos_config(self.tos_config)

        # Create multiple versions
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Version 2 terms",
            version="2.0",
        )

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Version 3 terms",
            version="3.0",
        )

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)

        # Check that versions are ordered by creation date (newest first)
        versions = [item["version"] for item in response.data]
        self.assertEqual(versions, ["3.0", "2.0", "1.0"])

    def test_terms_of_service_serializer_user_consent_fields_with_consent(self):
        """Test that user_consent and has_user_consent fields work when user has consented."""
        self.client.force_authenticate(user=self.user)

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNotNone(response.data["user_consent"])
        self.assertEqual(str(response.data["user_consent"]["uuid"]), str(consent.uuid))
        self.assertEqual(response.data["user_consent"]["version"], "1.0")
        self.assertIsNotNone(response.data["user_consent"]["agreement_date"])
        self.assertFalse(response.data["user_consent"]["is_revoked"])

        self.assertTrue(response.data["has_user_consent"])

    def test_terms_of_service_serializer_user_consent_fields_without_consent(self):
        """Test that user_consent and has_user_consent fields work when user has not consented."""
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNone(response.data["user_consent"])

        self.assertFalse(response.data["has_user_consent"])

    def test_terms_of_service_serializer_user_consent_fields_with_revoked_consent(self):
        """Test that user_consent and has_user_consent fields work when consent is revoked."""
        self.client.force_authenticate(user=self.user)

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNone(response.data["user_consent"])

        self.assertFalse(response.data["has_user_consent"])

    def test_terms_of_service_serializer_user_consent_fields_anonymous_user(self):
        """Test that anonymous users cannot access the endpoint (requires authentication)."""
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_terms_of_service_serializer_user_consent_fields_different_user(self):
        """Test that user_consent fields show correct data for different users."""
        other_user = UserFactory()
        other_consent = models.UserOfferingConsent.objects.create(
            user=other_user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNone(response.data["user_consent"])
        self.assertFalse(response.data["has_user_consent"])

        self.client.force_authenticate(user=other_user)

        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNotNone(response.data["user_consent"])
        self.assertEqual(
            str(response.data["user_consent"]["uuid"]), str(other_consent.uuid)
        )
        self.assertTrue(response.data["has_user_consent"])

    def test_create_consent_after_revocation(self):
        """Test that creating consent after revocation works correctly."""
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        # Now try to create consent again
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            "/api/marketplace-user-offering-consents/",
            {"offering": str(self.offering.uuid)},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        updated_consent = models.UserOfferingConsent.objects.get(
            user=self.user, offering=self.offering
        )
        self.assertEqual(updated_consent.uuid, consent.uuid)
        self.assertIsNone(updated_consent.revocation_date)
        self.assertEqual(updated_consent.version, "1.0")


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ResourceToSConsentPermissionTest(APITestCase):
    """Test cases for resource access control based on ToS consent."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_RESOURCES)

        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)

        self.service_provider = ServiceProviderFactory(customer=self.customer)

        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Initial terms of service",
            terms_of_service_link="https://example.com/tos",
            version="1.0",
            is_active=True,
        )
        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        self.resource_url = ResourceFactory.get_url(self.resource)

    def test_resource_access_with_consent_allowed(self):
        """Test that resource access is allowed when user has consented to ToS."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_resource_access_staff_bypass(self):
        """Test that staff users can access resources without ToS consent."""
        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(user=staff_user)

        response = self.client.get(self.resource_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_resource_access_support_bypass(self):
        """Test that support users can access resources without ToS consent."""
        support_user = UserFactory(is_support=True)
        self.client.force_authenticate(user=support_user)

        response = self.client.get(self.resource_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_resource_access_no_tos_requirements(self):
        """Test that resource access is allowed when offering has no ToS requirements."""
        self.tos_config.delete()

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ResourceConsentUIFieldsTest(APITestCase):
    """Test cases for user_requires_reconsent field in ResourceSerializer."""

    def setUp(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_RESOURCES)

        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)

        self.service_provider = ServiceProviderFactory(customer=self.customer)

        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        # Create a component that supports limits
        self.offering_component = OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)
        self.resource_list_url = ResourceFactory.get_list_url()

    def test_requires_reconsent_false_when_no_tos(self):
        """Test that user_requires_reconsent is False when offering has no ToS."""
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_false_for_staff_users(self):
        """Test that staff users never require reconsent."""
        staff_user = UserFactory(is_staff=True)
        add_user_to_project(staff_user, self.project, role=ProjectRole.MANAGER)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            requires_reconsent=True,
        )

        self.client.force_authenticate(user=staff_user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_false_for_support_users(self):
        """Test that support users never require reconsent."""
        support_user = UserFactory(is_support=True)
        add_user_to_project(support_user, self.project, role=ProjectRole.MANAGER)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            requires_reconsent=True,
        )

        self.client.force_authenticate(user=support_user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_true_when_no_consent_exists(self):
        """Test that user_requires_reconsent is True when user has no consent."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            requires_reconsent=True,
            is_active=True,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertTrue(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_false_when_tos_not_requires_reconsent(self):
        """Test that user_requires_reconsent is False when ToS doesn't require reconsent."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            requires_reconsent=False,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_false_when_consent_version_matches(self):
        """Test that user_requires_reconsent is False when consent version matches ToS version."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="2.0",
            requires_reconsent=True,
        )

        # Create user consent with matching version
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",  # Same version as ToS
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_true_when_consent_version_outdated(self):
        """Test that user_requires_reconsent is True when consent version is outdated."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        # Create user consent with old version
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",  # Old version
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertTrue(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_false_when_no_active_tos(self):
        """Test that user_requires_reconsent is False when there's no active ToS."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            is_active=False,
            requires_reconsent=True,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_requires_reconsent_workflow_after_updating_consent(self):
        """Test the complete workflow: outdated consent -> re-consent -> no longer requires reconsent."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Updated Terms of Service",
            version="2.0",
            requires_reconsent=True,
            is_active=True,
        )

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertTrue(resource_data["user_requires_reconsent"])

        consent.version = "2.0"
        consent.save()

        response = self.client.get(self.resource_list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        resource_data = next(
            (item for item in response.data if item["uuid"] == str(self.resource.uuid)),
            None,
        )
        assert resource_data is not None
        self.assertFalse(resource_data["user_requires_reconsent"])

    def test_update_limits_does_not_require_tos_consent(self):
        """Changing a resource is not use of it: no consent is asked."""
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_ORDER)
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            is_active=True,
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            f"/api/marketplace-resources/{self.resource.uuid}/update_limits/",
            {"limits": {"storage": 124}},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(
            models.UserOfferingConsent.objects.filter(
                user=self.user, offering=self.offering
            ).exists()
        )

    def test_update_limits_allowed_with_tos_consent(self):
        """Test that updating resource limits is allowed with ToS consent."""
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_ORDER)

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.client.force_authenticate(user=self.user)

        # Use the same limits that were set on the resource initially
        update_limits_data = {"limits": {"storage": 124}}
        update_limits_url = (
            f"/api/marketplace-resources/{self.resource.uuid}/update_limits/"
        )

        response = self.client.post(update_limits_url, update_limits_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class OfferingUsersViewSetPerformanceTest(APITestCase):
    """Test performance of OfferingUsersViewSet.get_queryset method."""

    def setUp(self):
        """Set up test data for performance testing."""
        # Create users
        self.user = UserFactory()
        self.service_provider_user = UserFactory()
        self.other_user = UserFactory()

        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)

        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(self.other_user, self.project, role=ProjectRole.MEMBER)

        self.service_provider = ServiceProviderFactory(customer=self.customer)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)
        self.customer.add_user(self.service_provider_user, CustomerRole.OWNER)

        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            is_active=True,
        )

        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()

        self.offering_user_1 = models.OfferingUser.objects.create(
            user=self.user,
            offering=self.offering,
        )
        self.offering_user_2 = models.OfferingUser.objects.create(
            user=self.other_user,
            offering=self.offering,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        self.list_url = "/api/marketplace-offering-users/"

        from waldur_mastermind.marketplace.accounts.views import OfferingUsersViewSet

        self.viewset = OfferingUsersViewSet()
        self.viewset.queryset = models.OfferingUser.objects.all()

        # Warm up ContentType cache and constance config so that
        # one-time lookups don't inflate query counts in tests.
        from django.contrib.contenttypes.models import ContentType

        from waldur_core.configuration import config as constance_config
        from waldur_core.structure.models import Customer, Project
        from waldur_mastermind.proposal.models import Call, CallManagingOrganisation

        ContentType.objects.get_for_model(Customer)
        ContentType.objects.get_for_model(Project)
        ContentType.objects.get_for_model(CallManagingOrganisation)
        ContentType.objects.get_for_model(Call)
        # Access constance keys to populate their defaults in the DB
        _ = constance_config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
        _ = constance_config.ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS

    def test_offering_users_queryset_query_optimization(self):
        """Test that OfferingUsersViewSet.get_queryset uses optimized queries."""

        factory = RequestFactory()
        request: Any = factory.get("/api/marketplace-offering-users/")
        request.user = self.service_provider_user

        self.viewset.request = request
        self.viewset.action = "list"

        with override_settings(DEBUG=True):
            connection.queries.clear()

            queryset = self.viewset.get_queryset()

            query_count = len(connection.queries)

            self.assertLessEqual(query_count, 3)

            offering_users = list(queryset)
            self.assertEqual(len(offering_users), 1)
            self.assertEqual(offering_users[0].user, self.user)

    @override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False)
    def test_offering_users_queryset_query_optimization_without_tos(self):
        """Test query optimization when ToS enforcement is disabled."""

        factory = RequestFactory()
        request: Any = factory.get("/api/marketplace-offering-users/")
        request.user = self.service_provider_user

        self.viewset.request = request
        self.viewset.action = "list"

        with override_settings(DEBUG=True):
            connection.queries.clear()

            queryset = self.viewset.get_queryset()

            query_count = len(connection.queries)
            self.assertLessEqual(query_count, 3)

            offering_users = list(queryset)
            self.assertEqual(len(offering_users), 2)

    def test_offering_users_queryset_query_optimization_staff_user(self):
        """Test query optimization for staff users (bypasses complex filtering)."""

        staff_user = UserFactory(is_staff=True)

        factory = RequestFactory()
        request: Any = factory.get("/api/marketplace-offering-users/")
        request.user = staff_user

        self.viewset.request = request
        self.viewset.action = "list"

        with override_settings(DEBUG=True):
            connection.queries.clear()

            queryset = self.viewset.get_queryset()

            query_count = len(connection.queries)

            self.assertLessEqual(query_count, 2)

            offering_users = list(queryset)
            self.assertEqual(len(offering_users), 2)

    def test_offering_users_queryset_query_optimization_regular_user(self):
        """Test query optimization for regular users (sees only own records)."""

        factory = RequestFactory()
        request: Any = factory.get("/api/marketplace-offering-users/")
        request.user = self.user

        self.viewset.request = request
        self.viewset.action = "list"

        with override_settings(DEBUG=True):
            connection.queries.clear()

            queryset = self.viewset.get_queryset()

            query_count = len(connection.queries)
            self.assertLessEqual(query_count, 3)

            offering_users = list(queryset)
            self.assertEqual(len(offering_users), 1)
            self.assertEqual(offering_users[0].user, self.user)

    def test_offering_users_serialization_no_n_plus_one_queries(self):
        """Test that serializing offering users does not cause N+1 queries.

        This test verifies that the serializer methods (get_has_consent,
        get_requires_reconsent, get_consent_data) use prefetched data
        and don't cause additional queries per item.

        Fixes: PUHURI-PORTALS-DX2
        """
        # Create additional offering users to test N+1 pattern
        additional_users = [UserFactory() for _ in range(5)]
        for user in additional_users:
            add_user_to_project(user, self.project, role=ProjectRole.MEMBER)
            models.UserOfferingConsent.objects.create(
                user=user,
                offering=self.offering,
                version="1.0",
            )

        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(staff_user)

        with override_settings(DEBUG=True):
            connection.queries.clear()

            response = self.client.get(self.list_url)

            query_count = len(connection.queries)

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Should have at least 7 offering users (2 from setUp + 5 additional)
            self.assertGreaterEqual(len(response.data), 7)

            # Query count should be constant regardless of number of items
            # Allow for: 1 session, 1 user auth, 1 main query, 2 prefetches, 1 count
            # The key is that query count should NOT scale with number of items
            self.assertLessEqual(
                query_count,
                15,
                f"Too many queries ({query_count}). N+1 query issue detected. "
                f"Queries: {[q['sql'][:100] for q in connection.queries]}",
            )

    def test_offering_users_serialization_uses_prefetched_tos_configs(self):
        """Test that has_terms_of_service check uses prefetched data."""
        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(staff_user)

        with override_settings(DEBUG=True):
            connection.queries.clear()

            response = self.client.get(self.list_url)

            # Check that no query contains the N+1 pattern for terms_of_service
            tos_queries = [
                q["sql"]
                for q in connection.queries
                if "offeringtermsofservice" in q["sql"].lower()
                and "EXISTS" in q["sql"].upper()
            ]

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Should have 0 EXISTS queries for offeringtermsofservice (prefetched instead)
            self.assertEqual(
                len(tos_queries),
                0,
                f"Found N+1 ToS EXISTS queries: {tos_queries}",
            )

    def test_offering_users_serialization_caches_constance_config(self):
        """Test that constance configs are cached per request and don't scale with items.

        The serializer accesses constance configs:
        - ENFORCE_USER_CONSENT_FOR_OFFERINGS (for consent display)
        - DEFAULT_OFFERING_USER_ATTRIBUTES (for attribute filtering fallback)

        The key requirement is that query count doesn't scale with the number of items.
        A small bounded number of settings queries is acceptable.
        """
        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(staff_user)

        # Create additional offering users
        for _ in range(3):
            user = UserFactory()
            add_user_to_project(user, self.project, role=ProjectRole.MEMBER)

        with override_settings(DEBUG=True):
            connection.queries.clear()

            response = self.client.get(self.list_url)

            # Count SELECT queries to the settings table (ignore INSERT/UPDATE)
            settings_select_queries = [
                q["sql"]
                for q in connection.queries
                if "configuration_setting" in q["sql"].lower()
                and q["sql"].strip().upper().startswith("SELECT")
            ]

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Should have a bounded number of settings queries that doesn't scale with items.
            # We access 2 different configs, each may have some overhead from the settings store.
            # The key is this is O(1), not O(N) where N is number of offering users.
            self.assertLessEqual(
                len(settings_select_queries),
                4,
                f"Too many settings SELECT queries ({len(settings_select_queries)}). "
                f"Configs should be cached per request. Queries: {settings_select_queries}",
            )


class OfferingTermsOfServiceFilterTest(APITestCase):
    """Test the has_active_terms_of_service filter for offerings."""

    def setUp(self):
        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.category = CategoryFactory()

        self.offering_with_active_tos = OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Offering with active ToS",
            shared=True,
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        self.offering_with_inactive_tos = OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Offering with inactive ToS",
            shared=True,
            state=OfferingStates.ACTIVE,
        )

        self.offering_with_no_tos = OfferingFactory(
            customer=self.customer,
            category=self.category,
            name="Offering with no ToS",
            shared=True,
            state=OfferingStates.ACTIVE,
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering_with_active_tos,
            terms_of_service="Active Terms of Service",
            version="1.0",
            is_active=True,
        )

        models.OfferingTermsOfService.objects.create(
            offering=self.offering_with_inactive_tos,
            terms_of_service="Inactive Terms of Service",
            version="1.0",
            is_active=False,
        )

        self.url = reverse("marketplace-public-offering-list")
        self.client.force_authenticate(user=self.user)

    def test_filter_offerings_with_active_terms_of_service_true(self):
        """Test filtering offerings that have active Terms of Service."""
        response = self.client.get(self.url, {"has_active_terms_of_service": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )
        self.assertEqual(response.data[0]["name"], "Offering with active ToS")

    def test_filter_offerings_with_active_terms_of_service_false(self):
        """Test filtering offerings that do not have active Terms of Service."""
        response = self.client.get(self.url, {"has_active_terms_of_service": "false"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        offering_uuids = [offering["uuid"] for offering in response.data]
        self.assertIn(self.offering_with_inactive_tos.uuid.hex, offering_uuids)
        self.assertIn(self.offering_with_no_tos.uuid.hex, offering_uuids)

    def test_filter_offerings_with_terms_of_service_without_filter(self):
        """Test that all offerings are returned when no filter is applied."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)

        offering_uuids = [offering["uuid"] for offering in response.data]
        self.assertIn(self.offering_with_active_tos.uuid.hex, offering_uuids)
        self.assertIn(self.offering_with_inactive_tos.uuid.hex, offering_uuids)
        self.assertIn(self.offering_with_no_tos.uuid.hex, offering_uuids)

    def test_filter_offerings_with_terms_of_service_inactive_config(self):
        """Test that offerings with only inactive ToS configs are not included."""
        response = self.client.get(self.url, {"has_active_terms_of_service": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_filter_offerings_with_terms_of_service_multiple_configs(self):
        """Test that offerings with multiple ToS configs (only one active) work correctly."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering_with_active_tos,
            terms_of_service="Another Terms of Service",
            version="2.0",
            is_active=False,
        )

        response = self.client.get(self.url, {"has_active_terms_of_service": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_filter_offerings_with_terms_of_service_true(self):
        """Test filtering offerings that have any Terms of Service using has_terms_of_service filter."""
        response = self.client.get(self.url, {"has_terms_of_service": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        offering_uuids = [offering["uuid"] for offering in response.data]
        self.assertIn(self.offering_with_active_tos.uuid.hex, offering_uuids)
        self.assertIn(self.offering_with_inactive_tos.uuid.hex, offering_uuids)

    def test_filter_offerings_with_terms_of_service_false(self):
        """Test filtering offerings that do not have any Terms of Service using has_terms_of_service filter."""
        response = self.client.get(self.url, {"has_terms_of_service": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        self.assertEqual(response.data[0]["uuid"], self.offering_with_no_tos.uuid.hex)
        self.assertEqual(response.data[0]["name"], "Offering with no ToS")

    def test_combined_filters_active_tos_and_any_tos(self):
        """Test combined filters: has_active_terms_of_service=true AND has_terms_of_service=true."""
        response = self.client.get(
            self.url,
            {"has_active_terms_of_service": "true", "has_terms_of_service": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_combined_filters_no_active_tos_but_has_any_tos(self):
        """Test combined filters: has_active_terms_of_service=false AND has_terms_of_service=true."""
        response = self.client.get(
            self.url,
            {"has_active_terms_of_service": "false", "has_terms_of_service": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_inactive_tos.uuid.hex
        )

    def test_combined_filters_no_active_tos_and_no_any_tos(self):
        """Test combined filters: has_active_terms_of_service=false AND has_terms_of_service=false."""
        response = self.client.get(
            self.url,
            {"has_active_terms_of_service": "false", "has_terms_of_service": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.offering_with_no_tos.uuid.hex)

    def test_combined_filters_active_tos_but_no_any_tos_impossible(self):
        """Test combined filters: has_active_terms_of_service=true AND has_terms_of_service=false (should return empty)."""
        response = self.client.get(
            self.url,
            {"has_active_terms_of_service": "true", "has_terms_of_service": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_with_category_and_terms_of_service(self):
        """Test combining ToS filters with other filters like category."""
        response = self.client.get(
            self.url,
            {
                "category_uuid": str(self.category.uuid),
                "has_active_terms_of_service": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_filter_with_name_and_terms_of_service(self):
        """Test combining ToS filters with name filtering."""
        response = self.client.get(
            self.url,
            {"name": "Offering with active ToS", "has_terms_of_service": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_filter_offerings_user_has_consent_true(self):
        """Test filtering offerings where user has consent."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering_with_active_tos,
            version="1.0",
        )

        response = self.client.get(self.url, {"user_has_consent": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )
        self.assertTrue(response.data[0]["user_has_consent"])

    def test_filter_offerings_user_has_consent_false(self):
        """Test filtering offerings where user does not have consent."""

        response = self.client.get(self.url, {"user_has_consent": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)
        for offering in response.data:
            self.assertFalse(offering["user_has_consent"])

    def test_filter_user_has_consent_false_no_consent_records(self):
        """Regression: offering with NO consent records must be returned by user_has_consent=false.

        The old exclude()-based implementation incorrectly excluded such offerings because
        the LEFT JOIN produced NULL rows and NOT (NULL AND TRUE) evaluates to NULL in SQL,
        which WHERE treats as FALSE.
        """
        # No UserOfferingConsent records exist at all for this offering
        response = self.client.get(
            self.url,
            {
                "user_has_consent": "false",
                "has_active_terms_of_service": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )
        self.assertFalse(response.data[0]["user_has_consent"])

    def test_filter_user_has_consent_false_with_revoked_consent(self):
        """Offering with a revoked consent must be returned by user_has_consent=false."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering_with_active_tos,
            version="1.0",
            revocation_date=timezone.now(),
        )

        response = self.client.get(
            self.url,
            {
                "user_has_consent": "false",
                "has_active_terms_of_service": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )
        self.assertFalse(response.data[0]["user_has_consent"])

    def test_filter_user_has_consent_false_excludes_active_consent(self):
        """Offering with an active consent must NOT be returned by user_has_consent=false."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering_with_active_tos,
            version="1.0",
        )

        response = self.client.get(
            self.url,
            {
                "user_has_consent": "false",
                "has_active_terms_of_service": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_offerings_user_has_offering_user_true(self):
        """Test filtering offerings where user has OfferingUser record."""
        models.OfferingUser.objects.create(
            offering=self.offering_with_active_tos,
            user=self.user,
            username="testuser",
        )

        response = self.client.get(self.url, {"user_has_offering_user": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )

    def test_filter_offerings_user_has_offering_user_false(self):
        """Test filtering offerings where user does NOT have OfferingUser record."""
        models.OfferingUser.objects.create(
            offering=self.offering_with_active_tos,
            user=self.user,
            username="testuser",
        )

        response = self.client.get(self.url, {"user_has_offering_user": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        offering_uuids = [offering["uuid"] for offering in response.data]
        self.assertIn(self.offering_with_inactive_tos.uuid.hex, offering_uuids)
        self.assertIn(self.offering_with_no_tos.uuid.hex, offering_uuids)

    def test_combined_filters_offering_user_and_tos(self):
        """Test combining user_has_offering_user with has_active_terms_of_service."""
        models.OfferingUser.objects.create(
            offering=self.offering_with_active_tos,
            user=self.user,
            username="testuser1",
        )
        models.OfferingUser.objects.create(
            offering=self.offering_with_no_tos,
            user=self.user,
            username="testuser2",
        )

        response = self.client.get(
            self.url,
            {
                "user_has_offering_user": "true",
                "has_active_terms_of_service": "true",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["uuid"], self.offering_with_active_tos.uuid.hex
        )


class PublicOfferingDetailsUserHasOfferingUserTest(APITestCase):
    """Test user_has_offering_user field on PublicOfferingDetailsSerializer."""

    def setUp(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_RESOURCES)

        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            shared=True,
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )
        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.OK,
        )
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)
        self.public_offering_url = reverse(
            "marketplace-public-offering-detail",
            kwargs={"uuid": self.offering.uuid.hex},
        )
        self.resource_offering_url = ResourceFactory.get_url(self.resource, "offering")

    def test_user_has_offering_user_true_on_public_offering_detail(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.public_offering_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["user_has_offering_user"])

    def test_user_has_offering_user_false_when_no_offering_user(self):
        models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).delete()
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.public_offering_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["user_has_offering_user"])

    def test_user_has_offering_user_on_resource_offering_action(self):
        models.OfferingUser.objects.filter(
            user=self.user,
            offering=self.offering,
        ).delete()
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.resource_offering_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("user_has_offering_user", response.data)
        self.assertFalse(response.data["user_has_offering_user"])


class OfferingUserUsesOfferingTest(APITestCase):
    """The user_uses_offering filter and field: the offerings whose Terms of
    Service concern the user, also before the user has an account of them."""

    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        self.offering = OfferingFactory(shared=True, state=OfferingStates.ACTIVE)
        self.other_offering = OfferingFactory(shared=True, state=OfferingStates.ACTIVE)
        self.resource = ResourceFactory(
            project=self.project, offering=self.offering, state=ResourceStates.OK
        )
        self.list_url = reverse("marketplace-public-offering-list")
        self.detail_url = reverse(
            "marketplace-public-offering-detail",
            kwargs={"uuid": self.offering.uuid.hex},
        )
        self.client.force_authenticate(user=self.user)

    def add_owner(self, customer=None):
        # A role that may change the limits of the organization's resources.
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        (customer or self.project.customer).add_user(self.user, CustomerRole.OWNER)

    def list_uuids(self, value):
        response = self.client.get(self.list_url, {"user_uses_offering": value})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {offering["uuid"] for offering in response.data}

    def test_project_member_without_account_uses_offering(self):
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self.assertFalse(
            models.OfferingUser.objects.filter(
                user=self.user, offering=self.offering
            ).exists()
        )

        self.assertEqual(self.list_uuids("true"), {self.offering.uuid.hex})
        self.assertNotIn(self.offering.uuid.hex, self.list_uuids("false"))

        response = self.client.get(self.detail_url)
        self.assertTrue(response.data["user_uses_offering"])
        self.assertFalse(response.data["user_has_offering_user"])

    def test_account_holder_uses_offering(self):
        models.OfferingUser.objects.create(
            offering=self.other_offering, user=self.user, username="holder"
        )

        self.assertEqual(self.list_uuids("true"), {self.other_offering.uuid.hex})

    def test_user_without_role_does_not_use_offering(self):
        self.assertEqual(self.list_uuids("true"), set())
        self.assertIn(self.offering.uuid.hex, self.list_uuids("false"))

        response = self.client.get(self.detail_url)
        self.assertFalse(response.data["user_uses_offering"])

    def test_terminated_resource_does_not_count(self):
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save()

        self.assertEqual(self.list_uuids("true"), set())

    def test_creating_resource_counts(self):
        # Right after the order: the remote sync already asks for consent.
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self.resource.state = ResourceStates.CREATING
        self.resource.save()

        self.assertEqual(self.list_uuids("true"), {self.offering.uuid.hex})

    def test_removed_role_does_not_count(self):
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self.project.remove_user(self.user)

        self.assertEqual(self.list_uuids("true"), set())

    def test_every_project_role_uses_offering(self):
        for role in (ProjectRole.MEMBER, ProjectRole.ADMIN, ProjectRole.MANAGER):
            with self.subTest(role=role.name):
                self.project.add_user(self.user, role)
                self.assertEqual(self.list_uuids("true"), {self.offering.uuid.hex})
                self.project.remove_user(self.user)

    def test_organization_owner_without_project_role_does_not_use_offering(self):
        # An owner manages the projects without using their resources, even
        # one allowed to change them.
        self.add_owner()

        self.assertEqual(self.list_uuids("true"), set())
        response = self.client.get(self.detail_url)
        self.assertFalse(response.data["user_uses_offering"])

    def test_organization_owner_on_the_project_team_uses_offering(self):
        self.add_owner()
        self.project.add_user(self.user, ProjectRole.MEMBER)

        self.assertEqual(self.list_uuids("true"), {self.offering.uuid.hex})

    def test_site_wide_permission_does_not_use_offering(self):
        role = GlobalRole.get("GLOBAL.RESOURCE_OPS")
        role.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        grant_global_role(self.user, role)

        self.assertEqual(self.list_uuids("true"), set())


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ConsentBindsProjectTeamTest(APITestCase):
    """Terms of Service are terms of use: they bind the resource's project
    team, every project role, before they get access. Nobody is refused an
    order or a change of the resource for want of consent; organization roles,
    the provider and site-wide grants are not asked for it at all."""

    def setUp(self):
        for permission in (
            PermissionEnum.LIST_RESOURCES,
            PermissionEnum.CREATE_ORDER,
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
        ):
            ProjectRole.MANAGER.add_permission(permission)
            CustomerRole.OWNER.add_permission(permission)
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.LIST_RESOURCES)

        self.provider = CustomerFactory()
        self.consumer = CustomerFactory()
        self.project = ProjectFactory(customer=self.consumer)
        self.offering = OfferingFactory(
            customer=self.provider,
            shared=True,
            state=OfferingStates.ACTIVE,
            plugin_options={"service_provider_can_create_offering_user": True},
        )
        OfferingComponentFactory(
            offering=self.offering, type="cpu", billing_type=BillingTypes.LIMIT
        )
        self.plan = PlanFactory(offering=self.offering)
        models.OfferingTermsOfService.objects.create(
            offering=self.offering, terms_of_service="Terms", is_active=True
        )
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            limits={"cpu": 5},
            state=ResourceStates.OK,
        )

    def team_member(self, role=None):
        user = UserFactory()
        self.project.add_user(user, role or ProjectRole.MEMBER)
        return user

    def owner(self):
        user = UserFactory()
        self.consumer.add_user(user, CustomerRole.OWNER)
        return user

    def site_wide(self):
        user = UserFactory()
        role = GlobalRole.get("GLOBAL.RESOURCE_OPS")
        for permission in (
            PermissionEnum.LIST_RESOURCES,
            PermissionEnum.CREATE_ORDER,
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
        ):
            role.add_permission(permission)
        grant_global_role(user, role)
        return user

    def assertChangesLimitsWithoutConsent(self, user):
        # Through the placement of the update order, where the order checks
        # run, not only past the permission checks.
        self.client.force_authenticate(user)
        response = self.client.post(
            reverse(
                "marketplace-resource-update-limits",
                kwargs={"uuid": self.resource.uuid.hex},
            ),
            {"limits": {"cpu": 10}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            models.Order.objects.filter(
                resource=self.resource, type=OrderTypes.UPDATE, created_by=user
            ).exists()
        )
        self.assertFalse(
            models.UserOfferingConsent.objects.filter(
                user=user, offering=self.offering
            ).exists()
        )

    def requires_reconsent(self, user):
        request = RequestFactory().get("/")
        request.user = user
        serializer = resources_serializers.ResourceSerializer(
            context={"request": request}
        )
        single = serializer.get_user_requires_reconsent(self.resource)
        batched = serializer._load_requires_reconsent(user, [self.resource])
        self.assertEqual(single, batched.get(self.resource.id, False))
        return single

    def test_organization_owner_changes_limits_without_consent(self):
        # The ticket: an owner on no project team changing an allocation.
        self.assertChangesLimitsWithoutConsent(self.owner())

    def test_project_manager_changes_limits_without_consent(self):
        self.assertChangesLimitsWithoutConsent(self.team_member(ProjectRole.MANAGER))

    def test_site_wide_grant_changes_limits_without_consent(self):
        self.assertChangesLimitsWithoutConsent(self.site_wide())

    def test_organization_owner_orders_without_consent(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_PROJECTS)
        user = self.owner()
        self.client.force_authenticate(user)
        response = self.client.post(
            OrderFactory.get_list_url(),
            {
                "offering": OfferingFactory.get_public_url(self.offering),
                "project": ProjectFactory.get_url(self.project),
                "plan": PlanFactory.get_public_url(self.plan),
                "attributes": {"name": "Allocation"},
                "limits": {"cpu": 10},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(
            models.UserOfferingConsent.objects.filter(
                user=user, offering=self.offering
            ).exists()
        )

    def test_banner_is_shown_to_every_project_role(self):
        for role in (ProjectRole.MEMBER, ProjectRole.ADMIN, ProjectRole.MANAGER):
            with self.subTest(role=role.name):
                self.assertTrue(self.requires_reconsent(self.team_member(role)))

    def test_banner_is_not_shown_outside_the_project_team(self):
        provider = UserFactory()
        self.provider.add_user(provider, ServiceProviderRole.MANAGER)

        self.assertFalse(self.requires_reconsent(self.owner()))
        self.assertFalse(self.requires_reconsent(provider))
        self.assertFalse(self.requires_reconsent(self.site_wide()))

    def test_banner_is_shown_to_an_owner_on_the_project_team(self):
        user = self.owner()
        self.project.add_user(user, ProjectRole.MEMBER)

        self.assertTrue(self.requires_reconsent(user))

    def test_banner_is_not_shown_after_consent(self):
        user = self.team_member()
        models.UserOfferingConsent.objects.create(
            user=user, offering=self.offering, version=""
        )

        self.assertFalse(self.requires_reconsent(user))

    def test_banner_and_dashboard_ask_on_remote_offering_without_plugin_option(
        self,
    ):
        # The remote sync pushes a project member only once they consented,
        # whatever the plugin option: the resource asks as the dashboard does.
        self.offering.type = REMOTE_OFFERING
        self.offering.plugin_options = {}
        self.offering.save()
        member = self.team_member()

        self.assertTrue(self.requires_reconsent(member))
        self.assertEqual(
            len(DashboardTOSAcceptanceProvider().get_dashboard_pending_actions(member)),
            1,
        )
        self.assertFalse(self.requires_reconsent(self.owner()))

    def test_neither_asks_where_access_does_not_wait_on_consent(self):
        self.offering.plugin_options = {}
        self.offering.save()
        member = self.team_member()

        self.assertFalse(self.requires_reconsent(member))
        self.assertEqual(
            DashboardTOSAcceptanceProvider().get_dashboard_pending_actions(member), []
        )

    def test_dashboard_prompts_the_project_team_only(self):
        provider = DashboardTOSAcceptanceProvider()

        self.assertEqual(
            len(provider.get_dashboard_pending_actions(self.team_member())), 1
        )
        self.assertEqual(provider.get_dashboard_pending_actions(self.owner()), [])
        self.assertEqual(provider.get_dashboard_pending_actions(self.site_wide()), [])


class TermsOfServiceConsentEventLoggingTest(APITestCase):
    """Test event logging for Terms of Service consent operations."""

    def setUp(self):
        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        self.category = CategoryFactory()
        self.offering = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="1.0",
            is_active=True,
        )

        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)
        self.customer.add_user(self.user, CustomerRole.OWNER)

        self.consent_list_url = reverse("marketplace-user-offering-consent-list")
        self.consent_data = {
            "offering": self.offering.uuid,
        }
        Event.objects.all().delete()

    def _create_consent(self, user=None, offering=None, version="1.0"):
        """Helper method to create consent."""
        return models.UserOfferingConsent.objects.create(
            user=user or self.user,
            offering=offering or self.offering,
            version=version,
        )

    def _assert_event_created(self, event_type, count=1):
        """Helper method to assert event was created."""
        events = Event.objects.filter(event_type=event_type)
        self.assertEqual(events.count(), count)
        return events.first()

    def _assert_event_context(
        self, event, user_name=None, offering_name=None, version="1.0"
    ):
        """Helper method to assert event context."""
        if user_name is not None:
            self.assertEqual(event.context["user_name"], user_name)
        if offering_name is not None:
            self.assertEqual(event.context["offering_name"], offering_name)
        self.assertEqual(event.context["version"], version)

    def test_consent_granted_event_logging_via_api(self):
        """Test that consent granted event is logged when creating consent via API."""
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.consent_list_url, self.consent_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        event = self._assert_event_created("terms_of_service_consent_granted")
        self._assert_event_context(event, self.user.full_name, self.offering.name)

    def test_consent_granted_event_logging_direct_creation(self):
        """Test that consent granted event is logged when creating consent directly."""
        self._create_consent()
        event = self._assert_event_created("terms_of_service_consent_granted")
        self._assert_event_context(event, self.user.full_name, self.offering.name)

    def test_consent_revoked_event_logging_via_api(self):
        """Test that consent revoked event is logged when revoking consent via API."""
        self.client.force_authenticate(user=self.user)
        consent = self._create_consent()

        url = reverse(
            "marketplace-user-offering-consent-revoke",
            kwargs={"uuid": consent.uuid},
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        event = self._assert_event_created("terms_of_service_consent_revoked")
        self._assert_event_context(event, self.user.full_name, self.offering.name)

    def test_consent_revoked_event_logging_direct_revoke(self):
        """Test that consent revoked event is logged when revoking consent directly."""
        consent = self._create_consent()
        consent.revoke()

        event = self._assert_event_created("terms_of_service_consent_revoked")
        self._assert_event_context(event, self.user.full_name, self.offering.name)

    def test_no_duplicate_events_on_multiple_saves(self):
        """Test that no duplicate events are created on multiple saves."""
        self.client.force_authenticate(user=self.user)
        consent = self._create_consent()
        consent.save()
        self._assert_event_created("terms_of_service_consent_granted")

    def test_consent_revoked_event_context_includes_revocation_date(self):
        """Test that consent revoked event context includes revocation date."""
        consent = self._create_consent()
        consent.revoke()

        event = Event.objects.filter(
            event_type="terms_of_service_consent_revoked"
        ).first()
        assert event is not None
        self.assertIsNotNone(event.context["revocation_date"])
        self.assertIsNotNone(consent.revocation_date)

    def test_consent_granted_event_logging_with_username_fallback(self):
        """Test that consent granted event uses username when full_name is not available."""
        user_no_full_name = UserFactory(full_name="")
        add_user_to_project(user_no_full_name, self.project, role=ProjectRole.MANAGER)

        self._create_consent(user=user_no_full_name)
        event = self._assert_event_created("terms_of_service_consent_granted")
        self._assert_event_context(
            event, user_no_full_name.username, self.offering.name
        )

    def test_consent_granted_event_logging_multiple_consents(self):
        """Test that multiple consent granted events are logged for different users."""
        other_user = UserFactory()
        add_user_to_project(other_user, self.project, role=ProjectRole.MEMBER)

        self._create_consent()
        self._create_consent(user=other_user)

        events = Event.objects.filter(event_type="terms_of_service_consent_granted")
        self.assertEqual(events.count(), 2)

        user_names = [event.context["user_name"] for event in events]
        self.assertIn(self.user.full_name, user_names)
        self.assertIn(other_user.full_name, user_names)

    def test_consent_granted_event_logging_context_completeness(self):
        """Test that consent granted event context includes all required fields."""
        consent = self._create_consent()
        event = self._assert_event_created("terms_of_service_consent_granted")
        context = event.context

        self.assertIn("user_uuid", context)
        self.assertIn("user_name", context)
        self.assertIn("offering_uuid", context)
        self.assertIn("offering_name", context)
        self.assertIn("consent_uuid", context)
        self.assertIn("consent_version", context)
        self.assertIn("consent_agreement_date", context)
        self.assertIn("consent_revocation_date", context)
        self.assertIn("version", context)

        self.assertEqual(context["user_uuid"], self.user.uuid.hex)
        self.assertEqual(context["user_name"], self.user.full_name)
        self.assertEqual(context["offering_uuid"], self.offering.uuid.hex)
        self.assertEqual(context["offering_name"], self.offering.name)
        self.assertEqual(context["consent_uuid"], consent.uuid.hex)
        self.assertEqual(context["consent_version"], "1.0")
        self.assertEqual(context["version"], "1.0")

    def test_consent_granted_event_logging_message_template(self):
        """Test that consent granted event has correct message template."""
        self._create_consent()
        event = self._assert_event_created("terms_of_service_consent_granted")

        expected_message = f"User {self.user.full_name} has accepted Terms of Service for offering {self.offering.name}, ToS version 1.0."
        self.assertEqual(event.message, expected_message)

    def test_consent_granted_event_logging_event_type(self):
        """Test that consent granted event has correct event type."""
        self._create_consent()
        event = self._assert_event_created("terms_of_service_consent_granted")
        self.assertEqual(event.event_type, "terms_of_service_consent_granted")

    def test_consent_granted_event_logging_via_events_api(self):
        """Test that consent granted event is accessible via events API endpoint."""
        self.client.force_authenticate(UserFactory(is_staff=True))
        self._create_consent()

        response = self.client.get(
            "/api/events/", {"event_type": "terms_of_service_consent_granted"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        event_data = response.data[0]
        self.assertEqual(event_data["event_type"], "terms_of_service_consent_granted")
        self.assertEqual(event_data["context"]["user_name"], self.user.full_name)
        self.assertEqual(event_data["context"]["offering_name"], self.offering.name)
        self.assertEqual(event_data["context"]["version"], "1.0")

    def test_consent_granted_event_logging_via_events_api_with_scope(self):
        """Test that consent granted event is accessible via events API endpoint with scope filter."""
        self.client.force_authenticate(UserFactory(is_staff=True))
        self._create_consent()

        offering_url = f"http://testserver/api/marketplace-provider-offerings/{self.offering.uuid.hex}/"
        response = self.client.get(
            "/api/events/",
            {"scope": offering_url, "event_type": "terms_of_service_consent_granted"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        event_data = response.data[0]
        self.assertEqual(event_data["event_type"], "terms_of_service_consent_granted")
        self.assertEqual(event_data["context"]["user_name"], self.user.full_name)
        self.assertEqual(event_data["context"]["offering_name"], self.offering.name)
        self.assertEqual(event_data["context"]["version"], "1.0")


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ToSConsentStatsTest(APITestCase):
    """Test cases for ToS consent statistics using quota system."""

    def setUp(self):
        self.user = UserFactory(is_staff=True)
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

        self.offering = OfferingFactory(
            customer=self.customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="1.0",
            is_active=True,
        )

        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()

        self.stats_url = (
            f"/api/marketplace-provider-offerings/{self.offering.uuid}/tos_stats/"
        )

    def test_quota_usage_setting(self):
        """Test quota usage setting and retrieval."""
        # Set quota values
        self.offering.set_quota_usage("active_users_count", 10)
        self.offering.set_quota_usage("total_users_count", 20)
        self.offering.set_quota_usage("accepted_consents_count", 15)
        self.offering.set_quota_usage("revoked_consents_count", 5)
        self.offering.set_quota_usage("total_consents_count", 20)
        self.offering.set_quota_usage("revoked_consents_today", 2)

        # Test quota retrieval
        self.assertEqual(self.offering.get_quota_usage("active_users_count"), 10)
        self.assertEqual(self.offering.get_quota_usage("total_users_count"), 20)
        self.assertEqual(self.offering.get_quota_usage("accepted_consents_count"), 15)
        self.assertEqual(self.offering.get_quota_usage("revoked_consents_count"), 5)
        self.assertEqual(self.offering.get_quota_usage("total_consents_count"), 20)
        self.assertEqual(self.offering.get_quota_usage("revoked_consents_today"), 2)

    def test_quota_usage_update(self):
        """Test quota usage update functionality."""
        # Set initial values
        self.offering.set_quota_usage("active_users_count", 5)
        self.offering.set_quota_usage("total_users_count", 10)

        self.assertEqual(self.offering.get_quota_usage("active_users_count"), 5)
        self.assertEqual(self.offering.get_quota_usage("total_users_count"), 10)

        # Update values
        self.offering.set_quota_usage("active_users_count", 8)
        self.offering.set_quota_usage("total_users_count", 12)

        self.assertEqual(self.offering.get_quota_usage("active_users_count"), 8)
        self.assertEqual(self.offering.get_quota_usage("total_users_count"), 12)

    def test_stats_api_success(self):
        """Test successful stats API response."""
        models.OfferingUser.objects.create(
            user=self.user,
            offering=self.offering,
            state=models.OfferingUserStates.OK,
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        # Set quota values
        self.offering.set_quota_usage("active_users_count", 1)
        self.offering.set_quota_usage("total_users_count", 1)
        self.offering.set_quota_usage("accepted_consents_count", 1)
        self.offering.set_quota_usage("revoked_consents_count", 0)
        self.offering.set_quota_usage("total_consents_count", 1)
        self.offering.set_quota_usage("revoked_consents_today", 0)

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.stats_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data

        self.assertEqual(data["active_users_count"], 1)
        self.assertEqual(data["total_users_count"], 1)
        self.assertEqual(data["active_users_percentage"], 100.0)
        self.assertEqual(data["accepted_consents_count"], 1)
        self.assertEqual(data["revoked_consents_count"], 0)
        self.assertEqual(data["total_consents_count"], 1)

        # if "revoked_consents_over_time" in data:
        #     self.assertIsInstance(data["revoked_consents_over_time"], list)
        if "tos_version_adoption" in data:
            self.assertIsInstance(data["tos_version_adoption"], list)

    def test_stats_api_offering_not_found(self):
        """Test error when offering is not found."""

        self.client.force_authenticate(user=self.user)

        response = self.client.get(
            f"/api/marketplace-provider-offerings/{uuid4()}/tos_stats/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_stats_api_no_quota_data(self):
        """Test stats API when no quota data is available."""
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return zeros when no quota data
        data = response.data
        self.assertEqual(data["active_users_count"], 0)
        self.assertEqual(data["total_users_count"], 0)
        self.assertEqual(data["active_users_percentage"], 0.0)
        self.assertEqual(data["accepted_consents_count"], 0)
        self.assertEqual(data["revoked_consents_count"], 0)
        self.assertEqual(data["total_consents_count"], 0)

    def test_daily_quota_history_creation(self):
        """Test DailyQuotaHistory creation for historical tracking."""
        from waldur_mastermind.analytics import models as analytics_models

        # Set quota values
        self.offering.set_quota_usage("active_users_count", 5)
        self.offering.set_quota_usage("total_users_count", 10)
        self.offering.set_quota_usage("accepted_consents_count", 8)
        self.offering.set_quota_usage("revoked_consents_count", 2)
        self.offering.set_quota_usage("total_consents_count", 10)
        self.offering.set_quota_usage("revoked_consents_today", 1)

        # Create DailyQuotaHistory records
        today = timezone.now().date()
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="active_users_count", usage=5, date=today
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="total_users_count", usage=10, date=today
        )

        # Verify records were created
        quota_records = analytics_models.DailyQuotaHistory.objects.filter(
            scope=self.offering
        )
        self.assertEqual(quota_records.count(), 2)

        active_users_record = quota_records.get(name="active_users_count")
        self.assertEqual(active_users_record.usage, 5)

        total_users_record = quota_records.get(name="total_users_count")
        self.assertEqual(total_users_record.usage, 10)

    def test_update_daily_consent_history_task(self):
        """Test the update_daily_consent_history task with quota system."""
        from waldur_mastermind.analytics import models as analytics_models

        user1 = UserFactory()
        user2 = UserFactory()
        user3 = UserFactory()

        add_user_to_project(user1, self.project, role=ProjectRole.MEMBER)
        add_user_to_project(user2, self.project, role=ProjectRole.MEMBER)
        add_user_to_project(user3, self.project, role=ProjectRole.MEMBER)

        models.OfferingUser.objects.create(
            user=user1,
            offering=self.offering,
            state=models.OfferingUserStates.OK,
        )
        models.OfferingUser.objects.create(
            user=user2,
            offering=self.offering,
            state=models.OfferingUserStates.OK,
        )
        models.OfferingUser.objects.create(
            user=user3,
            offering=self.offering,
            state=models.OfferingUserStates.OK,
        )

        models.UserOfferingConsent.objects.create(
            user=user1,
            offering=self.offering,
            version="1.0",
        )
        models.UserOfferingConsent.objects.create(
            user=user2,
            offering=self.offering,
            version="1.0",
        )
        revoked_consent = models.UserOfferingConsent.objects.create(
            user=user3,
            offering=self.offering,
            version="1.0",
        )
        revoked_consent.revoke()

        update_daily_consent_history()

        # Check quota values were set
        self.assertEqual(self.offering.get_quota_usage("active_users_count"), 3)
        self.assertEqual(self.offering.get_quota_usage("total_users_count"), 3)
        self.assertEqual(self.offering.get_quota_usage("accepted_consents_count"), 2)
        self.assertEqual(self.offering.get_quota_usage("revoked_consents_count"), 1)
        self.assertEqual(self.offering.get_quota_usage("total_consents_count"), 3)
        self.assertEqual(self.offering.get_quota_usage("revoked_consents_today"), 0)

        quota_records = analytics_models.DailyQuotaHistory.objects.filter(
            scope=self.offering
        )
        self.assertEqual(quota_records.count(), 6)

        active_users_record = quota_records.get(name="active_users_count")
        self.assertEqual(active_users_record.usage, 3)

        total_users_record = quota_records.get(name="total_users_count")
        self.assertEqual(total_users_record.usage, 3)

    def test_update_daily_consent_history_task_with_revoked_consents_today(self):
        """Test the task with consents revoked today."""
        user = UserFactory()
        add_user_to_project(user, self.project, role=ProjectRole.MEMBER)
        models.OfferingUser.objects.create(
            user=user,
            offering=self.offering,
            state=models.OfferingUserStates.OK,
        )

        consent = models.UserOfferingConsent.objects.create(
            user=user,
            offering=self.offering,
            version="1.0",
        )
        yesterday = timezone.now().date() - timedelta(days=1)
        consent.revocation_date = timezone.make_aware(
            datetime.combine(yesterday, datetime.min.time())
        )
        consent.save()

        update_daily_consent_history()

        self.assertEqual(self.offering.get_quota_usage("revoked_consents_today"), 1)

    def test_update_daily_consent_history_task_no_offerings_with_tos(self):
        """Test the task when no offerings have ToS."""

        self.tos_config.is_active = False
        self.tos_config.save()

        update_daily_consent_history()

        quota_records = analytics_models.DailyQuotaHistory.objects.filter(
            scope=self.offering
        )
        self.assertEqual(quota_records.count(), 0)

    def test_stats_api_with_time_series_data(self):
        """Test stats API with time series data from DailyQuotaHistory."""

        today = timezone.now().date()
        yesterday = today - timedelta(days=1)
        two_days_ago = today - timedelta(days=2)

        # Set current quota values
        self.offering.set_quota_usage("active_users_count", 4)
        self.offering.set_quota_usage("total_users_count", 5)

        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering,
            name="revoked_consents_count",
            usage=0,
            date=two_days_ago,
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="revoked_consents_count", usage=1, date=yesterday
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="active_users_count", usage=4, date=today
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="active_users_count", usage=2, date=yesterday
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="active_users_count", usage=3, date=two_days_ago
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="revoked_consents_count", usage=2, date=today
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering,
            name="accepted_consents_count",
            usage=5,
            date=two_days_ago,
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="accepted_consents_count", usage=7, date=yesterday
        )
        analytics_models.DailyQuotaHistory.objects.create(
            scope=self.offering, name="accepted_consents_count", usage=10, date=today
        )

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.data["active_users_count"], 4)
        self.assertEqual(response.data["total_users_count"], 5)

        revoked_over_time = response.data["revoked_consents_over_time"]
        self.assertEqual(len(revoked_over_time), 3)
        self.assertEqual(revoked_over_time[0]["count"], 0)
        self.assertEqual(revoked_over_time[1]["count"], 1)
        self.assertEqual(revoked_over_time[2]["count"], 2)

        active_users_over_time = response.data["active_users_over_time"]
        self.assertEqual(len(active_users_over_time), 3)
        self.assertEqual(active_users_over_time[0]["count"], 3)
        self.assertEqual(active_users_over_time[1]["count"], 2)
        self.assertEqual(active_users_over_time[2]["count"], 4)

        accepted_consents_over_time = response.data["accepted_consents_over_time"]
        self.assertEqual(len(accepted_consents_over_time), 3)
        self.assertEqual(accepted_consents_over_time[0]["count"], 5)
        self.assertEqual(accepted_consents_over_time[1]["count"], 7)
        self.assertEqual(accepted_consents_over_time[2]["count"], 10)

    def test_tos_version_adoption_excludes_revoked_consents(self):
        """Test that version adoption only counts active consents, not revoked ones."""
        user1 = UserFactory()
        user2 = UserFactory()
        user3 = UserFactory()

        # User 1: Active consent for v1.0
        models.UserOfferingConsent.objects.create(
            user=user1, offering=self.offering, version="1.0"
        )

        # User 2: Active consent for v1.0
        models.UserOfferingConsent.objects.create(
            user=user2, offering=self.offering, version="1.0"
        )

        # User 3: Revoked consent for v2.0 (should not be counted)
        consent_v2 = models.UserOfferingConsent.objects.create(
            user=user3, offering=self.offering, version="2.0"
        )
        consent_v2.revoke()

        self.client.force_authenticate(user=self.user)
        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should only show v1.0 with 2 users, v2.0 should not appear
        version_adoption = response.data["tos_version_adoption"]
        self.assertEqual(len(version_adoption), 1)
        self.assertEqual(version_adoption[0]["version"], "1.0")
        self.assertEqual(version_adoption[0]["users_count"], 2)

    def test_stats_api_permissions(self):
        """Test that stats API respects permissions."""

        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)

        permission_user = UserFactory()
        self.customer.add_user(permission_user, CustomerRole.OWNER)

        other_customer = CustomerFactory()
        other_offering = OfferingFactory(
            customer=other_customer,
            type="Marketplace.Basic",
            state=OfferingStates.ACTIVE,
        )

        models.OfferingTermsOfService.objects.create(
            offering=other_offering,
            terms_of_service="Other Terms",
            version="1.0",
            is_active=True,
        )

        self.offering.set_quota_usage("active_users_count", 5)
        self.offering.set_quota_usage("total_users_count", 10)
        other_offering.set_quota_usage("active_users_count", 3)
        other_offering.set_quota_usage("total_users_count", 8)

        self.client.force_authenticate(user=permission_user)

        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        regular_user = UserFactory()
        self.client.force_authenticate(user=regular_user)

        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        other_stats_url = (
            f"/api/marketplace-provider-offerings/{other_offering.uuid}/tos_stats/"
        )
        response = self.client.get(other_stats_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        staff_user = UserFactory(is_staff=True)
        self.client.force_authenticate(user=staff_user)

        response = self.client.get(self.stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(other_stats_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class ToSConsentNotificationTest(APITestCase):
    """Test cases for ToS consent notification tasks and handlers."""

    def setUp(self):
        self.user = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        self.category = CategoryFactory()

        self.offering = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        self.tos_config = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            terms_of_service_link="https://example.com/tos",
            version="1.0",
            is_active=True,
        )

        self.plan = PlanFactory(offering=self.offering)
        self.resource = ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
        )
        self.resource.state = ResourceStates.OK
        self.resource.save()

        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_consent_notification_task(self, mock_broadcast_mail):
        """Test that send_tos_consent_notification task sends email with correct context."""

        catalog_tasks.send_tos_consent_notification(self.offering.uuid, self.user.uuid)

        mock_broadcast_mail.assert_called_once()

        self.assertEqual(
            mock_broadcast_mail.call_args[0][0],
            "marketplace",
        )
        self.assertEqual(
            mock_broadcast_mail.call_args[0][1],
            "tos_consent_required",
        )

        # The account, so that the mail is recorded for it.
        self.assertEqual(mock_broadcast_mail.call_args[0][3], [self.user])

        context = mock_broadcast_mail.call_args[0][2]
        self.assertIn("user", context)
        self.assertEqual(context["user"], self.user)
        self.assertIn("offering", context)
        self.assertEqual(context["offering"], self.offering)
        self.assertIn("terms_of_service_link", context)
        self.assertIn("tos_management_url", context)
        self.assertIn("version", context)
        self.assertEqual(context["version"], "1.0")
        self.assertIn("site_name", context)

    def test_the_consent_mails_are_recorded_for_the_user_with_the_offering(self):
        # waldur/waldur-mastermind#1654
        enable_notifications(
            "marketplace.tos_consent_required", "marketplace.tos_reconsent_required"
        )
        catalog_tasks.send_tos_consent_notification(self.offering.uuid, self.user.uuid)
        self.tos_config.requires_reconsent = True
        self.tos_config.save()
        models.OfferingUser.objects.get_or_create(
            user=self.user, offering=self.offering
        )
        catalog_tasks.send_tos_reconsent_notification(self.offering.uuid, "1.0", "2.0")

        self.assertEqual(
            mailed_addresses(mail.outbox), [self.user.email, self.user.email]
        )
        for key in (
            "marketplace.tos_consent_required",
            "marketplace.tos_reconsent_required",
        ):
            self.assertEqual(recorded_recipients(key), {(self.user, self.user.email)})
            self.assertEqual(recorded_scopes(key), {self.offering})

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_consent_notification_not_sent_when_user_has_consent(
        self, mock_broadcast_mail
    ):
        """Test that notification is not sent when user already has consent."""

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        catalog_tasks.send_tos_consent_notification(self.offering.uuid, self.user.uuid)

        mock_broadcast_mail.assert_not_called()

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_consent_notification_not_sent_when_no_active_tos(
        self, mock_broadcast_mail
    ):
        """Test that notification is not sent when offering has no active ToS."""

        # Deactivate ToS
        self.tos_config.is_active = False
        self.tos_config.save()

        catalog_tasks.send_tos_consent_notification(self.offering.uuid, self.user.uuid)

        mock_broadcast_mail.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_consent_notification.delay"
    )
    def test_offering_user_creation_triggers_notification(self, mock_task):
        """Test that creating OfferingUser triggers ToS consent notification."""
        # Ensure OfferingUser doesn't exist so we can test the creation signal
        models.OfferingUser.objects.filter(
            user=self.user, offering=self.offering
        ).delete()

        # Create OfferingUser - this should trigger the signal handler
        models.OfferingUser.objects.create(
            user=self.user,
            offering=self.offering,
        )

        mock_task.assert_called_once()
        self.assertEqual(mock_task.call_args[0][0], self.offering.uuid)
        self.assertEqual(mock_task.call_args[0][1], self.user.uuid)

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_consent_notification.delay"
    )
    def test_offering_user_creation_not_triggering_when_consent_disabled(
        self, mock_task
    ):
        """Test that notification is not triggered when ENFORCE_USER_CONSENT_FOR_OFFERINGS is disabled."""
        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            models.OfferingUser.objects.get_or_create(
                user=self.user,
                offering=self.offering,
            )

            mock_task.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_consent_notification.delay"
    )
    def test_offering_user_creation_not_triggering_for_staff_user(self, mock_task):
        """Test that notification is not sent to staff users."""
        staff_user = UserFactory(is_staff=True)

        models.OfferingUser.objects.get_or_create(
            user=staff_user,
            offering=self.offering,
        )

        mock_task.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_consent_notification.delay"
    )
    def test_offering_user_creation_not_triggering_when_user_has_consent(
        self, mock_task
    ):
        """Test that notification is not sent when user already has consent."""
        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        mock_task.assert_not_called()

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_reconsent_notification_task(self, mock_broadcast_mail):
        """Test that send_tos_reconsent_notification task sends email to all offering users."""

        # Set requires_reconsent to True
        self.tos_config.requires_reconsent = True
        self.tos_config.save()

        # Ensure OfferingUser exists (may already exist from setUp)
        models.OfferingUser.objects.get_or_create(
            user=self.user,
            offering=self.offering,
        )

        catalog_tasks.send_tos_reconsent_notification(self.offering.uuid, "1.0", "2.0")

        mock_broadcast_mail.assert_called_once()

        self.assertEqual(mock_broadcast_mail.call_args[0][0], "marketplace")
        self.assertEqual(mock_broadcast_mail.call_args[0][1], "tos_reconsent_required")

        # The account, so that the mail is recorded for it.
        self.assertEqual(mock_broadcast_mail.call_args[0][3], [self.user])

        context = mock_broadcast_mail.call_args[0][2]
        self.assertIn("user", context)
        self.assertEqual(context["user"], self.user)
        self.assertIn("offering", context)
        self.assertEqual(context["offering"], self.offering)
        self.assertIn("old_version", context)
        self.assertEqual(context["old_version"], "1.0")
        self.assertIn("new_version", context)
        self.assertEqual(context["new_version"], "2.0")
        self.assertIn("terms_of_service_link", context)
        self.assertIn("tos_management_url", context)

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_reconsent_notification_to_multiple_users(
        self, mock_broadcast_mail
    ):
        """Test that re-consent notification is sent to all users with access."""

        self.tos_config.requires_reconsent = True
        self.tos_config.save()

        # Create multiple users
        user2 = UserFactory()
        user3 = UserFactory()

        # Ensure OfferingUsers exist
        models.OfferingUser.objects.get_or_create(
            user=self.user, offering=self.offering
        )
        models.OfferingUser.objects.get_or_create(user=user2, offering=self.offering)
        models.OfferingUser.objects.get_or_create(user=user3, offering=self.offering)

        catalog_tasks.send_tos_reconsent_notification(self.offering.uuid, "1.0", "2.0")

        self.assertEqual(mock_broadcast_mail.call_count, 3)

        recipients = [call[0][3] for call in mock_broadcast_mail.call_args_list]
        self.assertCountEqual(recipients, [[self.user], [user2], [user3]])

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_reconsent_notification_not_sent_to_users_with_current_version(
        self, mock_broadcast_mail
    ):
        """Test that re-consent notification is not sent to users who already have current version."""

        # Update ToS to version 2.0
        self.tos_config.version = "2.0"
        self.tos_config.requires_reconsent = True
        self.tos_config.save()

        # Ensure OfferingUser exists
        models.OfferingUser.objects.get_or_create(
            user=self.user, offering=self.offering
        )

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        catalog_tasks.send_tos_reconsent_notification(self.offering.uuid, "1.0", "2.0")

        mock_broadcast_mail.assert_not_called()

    @mock.patch("waldur_mastermind.marketplace.catalog.tasks.core_utils.broadcast_mail")
    def test_send_tos_reconsent_notification_not_sent_to_staff_users(
        self, mock_broadcast_mail
    ):
        """Test that re-consent notification is not sent to staff users."""

        self.tos_config.requires_reconsent = True
        self.tos_config.save()

        staff_user = UserFactory(is_staff=True)

        models.OfferingUser.objects.get_or_create(
            user=self.user, offering=self.offering
        )
        models.OfferingUser.objects.get_or_create(
            user=staff_user, offering=self.offering
        )

        catalog_tasks.send_tos_reconsent_notification(self.offering.uuid, "1.0", "2.0")

        mock_broadcast_mail.assert_called_once()
        self.assertEqual(mock_broadcast_mail.call_args[0][3], [self.user])

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_update_triggers_reconsent_notification(self, mock_task):
        """Test that updating ToS version triggers re-consent notification."""
        # Update ToS version with requires_reconsent=True
        self.tos_config.version = "2.0"
        self.tos_config.requires_reconsent = True
        self.tos_config.save()

        mock_task.assert_called_once()
        self.assertEqual(mock_task.call_args[0][0], self.offering.uuid)
        self.assertEqual(mock_task.call_args[0][1], "1.0")  # old version
        self.assertEqual(mock_task.call_args[0][2], "2.0")  # new version

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_update_not_triggering_when_reconsent_not_required(self, mock_task):
        """Test that updating ToS without requires_reconsent doesn't trigger notification."""
        # Update ToS version without requires_reconsent
        self.tos_config.version = "2.0"
        self.tos_config.requires_reconsent = False
        self.tos_config.save()

        mock_task.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_update_not_triggering_when_consent_disabled(self, mock_task):
        """Test that ToS update doesn't trigger notification when consent enforcement is disabled."""
        with override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False):
            # Update ToS version with requires_reconsent=True
            self.tos_config.version = "2.0"
            self.tos_config.requires_reconsent = True
            self.tos_config.save()

            mock_task.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_creation_triggers_reconsent_notification(self, mock_task):
        """Test that creating a new ToS with requires_reconsent=True triggers notification."""
        self.tos_config.is_active = False
        self.tos_config.save()

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="New Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=33,
        )

        mock_task.assert_called_once()
        self.assertEqual(mock_task.call_args[0][0], self.offering.uuid)
        self.assertEqual(mock_task.call_args[0][1], "1.0")
        self.assertEqual(mock_task.call_args[0][2], "2.0")

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_creation_without_previous_tos_triggers_notification(self, mock_task):
        """Test that creating a new ToS triggers notification even when no previous ToS exists."""
        self.tos_config.delete()

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="First Terms of Service",
            version="1.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=66,
        )

        mock_task.assert_called_once()
        self.assertEqual(mock_task.call_args[0][0], self.offering.uuid)
        self.assertEqual(mock_task.call_args[0][1], "")
        self.assertEqual(mock_task.call_args[0][2], "1.0")

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_creation_not_triggering_when_reconsent_not_required(self, mock_task):
        """Test that creating a new ToS without requires_reconsent doesn't trigger notification."""
        self.tos_config.is_active = False
        self.tos_config.save()

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="New Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=False,
        )

        mock_task.assert_not_called()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_tos_creation_not_triggering_when_inactive(self, mock_task):
        """Test that creating an inactive ToS doesn't trigger notification."""
        self.tos_config.is_active = False
        self.tos_config.save()

        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="New Terms of Service",
            version="2.0",
            is_active=False,
            requires_reconsent=True,
        )

        mock_task.assert_not_called()

    def _activate_new_tos(self, requires_reconsent):
        new_tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            version="2.0",
            is_active=False,
            requires_reconsent=requires_reconsent,
        )
        catalog_utils.deactivate_active_terms_of_service(self.offering, exclude=new_tos)
        new_tos.is_active = True
        new_tos.save()

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_activating_existing_tos_triggers_reconsent_notification(self, mock_task):
        self._activate_new_tos(requires_reconsent=True)

        mock_task.assert_called_once_with(self.offering.uuid, "1.0", "2.0")

    @mock.patch(
        "waldur_mastermind.marketplace.catalog.tasks.send_tos_reconsent_notification.delay"
    )
    def test_activating_existing_tos_without_reconsent_does_not_notify(self, mock_task):
        self._activate_new_tos(requires_reconsent=False)

        mock_task.assert_not_called()


@override_constance_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class GracePeriodRevokeConsentsTest(APITestCase):
    """Test cases for grace period and automatic consent revocation."""

    def setUp(self):
        self.user = UserFactory()
        self.user2 = UserFactory()
        self.customer = CustomerFactory()
        self.project = ProjectFactory(customer=self.customer)
        self.category = CategoryFactory()

        self.offering = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "username_generation_policy": "waldur_username",
            },
        )

        add_user_to_project(self.user, self.project, role=ProjectRole.MANAGER)
        add_user_to_project(self.user2, self.project, role=ProjectRole.MEMBER)

    def test_grace_period_not_expired_consents_not_revoked(self):
        """Test that consents are not revoked when grace period is still active."""
        # Create ToS with grace period (14 days default)
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        # Create consent with old version
        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNone(consent.revocation_date)

    def test_grace_period_expired_consents_revoked(self):
        """Test that consents are revoked after grace period expires."""
        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        # Manually set created date to simulate expired grace period
        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNotNone(consent.revocation_date)

    def test_consents_with_current_version_not_revoked(self):
        """Test that consents with current version are not revoked even after grace period."""

        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        # Manually set created date to simulate expired grace period
        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        consent_current = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="2.0",
        )

        consent_old = models.UserOfferingConsent.objects.create(
            user=self.user2,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent_current.refresh_from_db()
        self.assertIsNone(consent_current.revocation_date)

        consent_old.refresh_from_db()
        self.assertIsNotNone(consent_old.revocation_date)

    def test_grace_period_only_applies_to_requires_reconsent(self):
        """Test that grace period only applies when requires_reconsent=True."""
        # Create ToS without requires_reconsent
        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=False,
            grace_period_days=14,
        )

        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        # Verify consent was not revoked (requires_reconsent=False)
        consent.refresh_from_db()
        self.assertIsNone(consent.revocation_date)

    def test_only_active_tos_checked_for_grace_period(self):
        """Test that only active ToS are checked for grace period expiration."""
        tos_inactive = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=False,
            requires_reconsent=True,
            grace_period_days=14,
        )

        tos_inactive.created = timezone.now() - timedelta(days=15)
        tos_inactive.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNone(consent.revocation_date)

    def test_multiple_offerings_grace_period(self):
        """Test grace period revocation with multiple offerings."""
        # Create second offering
        offering2 = OfferingFactory(
            category=self.category,
            customer=self.customer,
            type="Marketplace.Basic",
        )

        # Create ToS for both offerings with expired grace period
        tos1 = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms 1",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )
        tos1.created = timezone.now() - timedelta(days=15)
        tos1.save()

        tos2 = models.OfferingTermsOfService.objects.create(
            offering=offering2,
            terms_of_service="Test Terms 2",
            version="3.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )
        tos2.created = timezone.now() - timedelta(days=15)
        tos2.save()

        consent1 = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        consent2 = models.UserOfferingConsent.objects.create(
            user=self.user2,
            offering=offering2,
            version="2.0",
        )

        revoke_outdated_consents()

        consent1.refresh_from_db()
        consent2.refresh_from_db()
        self.assertIsNotNone(consent1.revocation_date)
        self.assertIsNotNone(consent2.revocation_date)

    def test_revoke_outdated_consents_events_logged(self):
        """Test that events are logged when consents are revoked."""

        Event.objects.all().delete()

        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        events = Event.objects.filter(event_type="terms_of_service_consent_revoked")
        self.assertEqual(events.count(), 1)

        event = events.first()
        assert event is not None
        self.assertIn("user_name", event.context)
        self.assertIn("offering_name", event.context)
        self.assertIn("old_version", event.context)
        self.assertIn("new_version", event.context)
        self.assertIn("grace_period_end", event.context)
        self.assertEqual(event.context["old_version"], "1.0")
        self.assertEqual(event.context["new_version"], "2.0")

    def test_revoke_outdated_consents_no_expired_tos(self):
        """Test that task returns early when no expired ToS are found."""
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        revoke_outdated_consents()

        self.assertFalse(
            models.UserOfferingConsent.objects.filter(
                offering=self.offering, revocation_date__isnull=True
            ).exists()
        )

    def test_revoke_outdated_consents_no_outdated_consents(self):
        """Test that task returns early when no outdated consents are found."""

        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        revoke_outdated_consents()

        self.assertFalse(
            models.UserOfferingConsent.objects.filter(offering=self.offering).exists()
        )

    def test_revoke_outdated_consents_already_revoked_ignored(self):
        """Test that already revoked consents are ignored."""

        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        tos.created = timezone.now() - timedelta(days=15)
        tos.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )
        consent.revoke()

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNotNone(consent.revocation_date)

    def test_grace_period_custom_days(self):
        """Test that custom grace period days are respected."""
        # Create ToS with custom grace period (7 days)
        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=7,
        )

        tos.created = timezone.now() - timedelta(days=8)
        tos.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNotNone(consent.revocation_date)

    def test_grace_period_exactly_at_expiration(self):
        """Test behavior exactly at grace period expiration time."""
        tos = models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Test Terms of Service",
            version="2.0",
            is_active=True,
            requires_reconsent=True,
            grace_period_days=14,
        )

        # Set created to exactly 14 days ago (at expiration)
        tos.created = timezone.now() - timedelta(days=14)
        tos.save()

        consent = models.UserOfferingConsent.objects.create(
            user=self.user,
            offering=self.offering,
            version="1.0",
        )

        revoke_outdated_consents()

        consent.refresh_from_db()
        self.assertIsNotNone(consent.revocation_date)
