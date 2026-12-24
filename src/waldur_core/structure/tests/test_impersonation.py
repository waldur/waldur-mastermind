from typing import Any, cast

from ddt import data, ddt
from django.conf import settings
from rest_framework import status, test
from rest_framework.authtoken.models import Token

from waldur_core.core import models as core_models
from waldur_core.core.authentication import ImpersonationAuthentication
from waldur_core.logging import event_logger
from waldur_core.logging import models as logging_models
from waldur_core.structure.tests import factories, fixtures

IMPERSONATED_USER_HEADER = settings.WALDUR_CORE.get(
    "REQUEST_HEADER_IMPERSONATED_USER_UUID"
)
IMPERSONATOR_HEADER = settings.WALDUR_CORE.get("RESPONSE_HEADER_IMPERSONATOR_UUID")


@ddt
class ImpersonationTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.impersonated_user = factories.UserFactory()

    @data("staff")
    def test_impersonation_is_available_for_user(self, user):
        impersonator = getattr(self.fixture, user)
        token = Token.objects.get(user=impersonator)
        self.client.credentials(
            **{
                "HTTP_AUTHORIZATION": "Token " + token.key,
                IMPERSONATED_USER_HEADER: self.impersonated_user.uuid.hex,
            }
        )
        response = self.client.get("http://testserver/api/users/me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], self.impersonated_user.uuid.hex)
        self.assertEqual(
            response.headers[IMPERSONATOR_HEADER.lower()], impersonator.uuid.hex
        )

    @data("staff")
    def test_impersonating_user_without_active_session_not_available(self, user):
        impersonator = getattr(self.fixture, user)
        impersonator_token = Token.objects.get(user=impersonator)
        token = (
            ImpersonationAuthentication()
            .get_model()
            .objects.get(user=self.impersonated_user)
        )
        token.delete()
        self.client.credentials(
            **{
                "HTTP_AUTHORIZATION": "Token " + impersonator_token.key,
                IMPERSONATED_USER_HEADER: self.impersonated_user.uuid.hex,
            }
        )
        response = self.client.get("http://testserver/api/users/me/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data("user", "global_support")
    def test_impersonation_is_not_available_for_user(self, user):
        impersonator = getattr(self.fixture, user)
        token = Token.objects.get(user=impersonator)
        self.client.credentials(
            **{
                "HTTP_AUTHORIZATION": "Token " + token.key,
                IMPERSONATED_USER_HEADER: self.impersonated_user.uuid.hex,
            }
        )
        response = self.client.get("http://testserver/api/users/me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotEqual(response.data["uuid"], self.impersonated_user.uuid.hex)
        self.assertEqual(response.data["uuid"], impersonator.uuid.hex)

    def test_event_logs(self):
        user = core_models.ImpersonatedUser.objects.get(
            uuid=self.impersonated_user.uuid.hex
        )
        user.impersonator = self.fixture.staff

        event_logger.emit(
            "Test",
            event_type=cast(Any, "test_event"),
            event_context={
                "user": user,
            },
            scopes=[],
        )

        event_log = logging_models.Event.objects.get(event_type="test_event")
        self.assertEqual(
            event_log.context["user_impersonator_uuid"], self.fixture.staff.uuid.hex
        )

    def test_impersonation_if_impersonated_user_is_not_active(self):
        impersonator = self.fixture.staff
        self.impersonated_user.is_active = False
        self.impersonated_user.save()
        token = Token.objects.get(user=impersonator)
        self.client.credentials(
            **{
                "HTTP_AUTHORIZATION": "Token " + token.key,
                IMPERSONATED_USER_HEADER: self.impersonated_user.uuid.hex,
            }
        )
        response = self.client.get("http://testserver/api/users/me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], self.impersonated_user.uuid.hex)
        self.assertEqual(
            response.headers[IMPERSONATOR_HEADER.lower()], impersonator.uuid.hex
        )
