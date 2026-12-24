"""The consent given with an action on a resource is a boolean (#1909)."""

from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories


@override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class AcceptingTermsOfServiceWrongTypeTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = self.fixture.manager
        for permission in (
            PermissionEnum.CREATE_ORDER,
            PermissionEnum.TERMINATE_RESOURCE,
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            PermissionEnum.UPDATE_RESOURCE_OPTIONS,
        ):
            ProjectRole.MANAGER.add_permission(permission)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            plugin_options={
                "can_restore_resource": True,
                "releases_enabled": True,
                "release_upgrade_policy": "any",
                "release_minimum_stability": "stable",
            },
        )
        for version in ("v1.0.0", "v1.1.0"):
            catalog_models.OfferingRelease.objects.create(
                offering=self.offering, version=version, changelog=f"About {version}"
            )
        factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        factories.OfferingComponentFactory(
            offering=self.offering,
            type="prepaid",
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms of Service",
            version="1.0",
            is_active=True,
        )

    def post(self, action, body, user=None, state=ResourceStates.OK):
        resource = factories.ResourceFactory(
            offering=self.offering,
            project=self.fixture.project,
            plan=self.plan,
            state=state,
            limits={"storage": 1},
            options={"release_version": "v1.0.0"},
        )
        self.client.force_authenticate(user or self.user)
        return self.client.post(
            factories.ResourceFactory.get_url(resource, action), body, format="json"
        )

    def assert_consent(self, action, body, expected):
        for value, recorded in expected:
            with self.subTest(action=action, value=value):
                models.UserOfferingConsent.objects.all().delete()

                response = self.post(
                    action, {**body, "accepting_terms_of_service": value}
                )

                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertEqual(
                    models.UserOfferingConsent.objects.filter(
                        user=self.user, offering=self.offering
                    ).exists(),
                    recorded,
                )

    def test_wrong_type_false_as_text_records_no_consent(self):
        expected = ((False, False), ("false", False), (True, True), ("true", True))

        self.assert_consent("terminate", {}, expected)
        self.assert_consent("update_limits", {"limits": {"storage": 2}}, expected)
        self.assert_consent("switch_release", {"release_version": "v1.1.0"}, expected)

    def test_no_consent_without_the_field(self):
        response = self.post("terminate", {})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(models.UserOfferingConsent.objects.exists())

    def test_wrong_type_is_refused_by_every_action(self):
        for action in (
            "terminate",
            "restore",
            "update_options",
            "switch_plan",
            "switch_release",
            "update_limits",
            "reallocate_limits",
            "renew",
        ):
            for value in ("garbage", ["x"], None):
                with self.subTest(action=action, value=value):
                    response = self.post(
                        action,
                        {"accepting_terms_of_service": value},
                        user=self.fixture.staff,
                        state=ResourceStates.TERMINATED
                        if action == "restore"
                        else ResourceStates.OK,
                    )

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("accepting_terms_of_service", response.data)
        self.assertFalse(models.Order.objects.exists())

    def test_wrong_type_from_a_member_is_forbidden(self):
        response = self.post(
            "terminate",
            {"accepting_terms_of_service": "garbage"},
            user=self.fixture.member,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
