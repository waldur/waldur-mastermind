"""Staff manage the personal access tokens of service accounts.

A dedicated agent user's token belongs to that user, so it is not among the
staff member's own tokens; /api/service-account-tokens/ lists, rotates and
revokes it.
"""

from unittest import mock

from django.contrib.contenttypes.models import ContentType
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.models import PersonalAccessToken
from waldur_core.core.tests.helpers import create_pat, reauthenticated
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure.tests import factories as structure_factories

URL = "/api/service-account-tokens/"
ME_URL = "/api/users/me/"


def detail_url(pat, action=""):
    return f"{URL}{pat.uuid.hex}/{action + '/' if action else ''}"


class ServiceAccountTokenTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.agent = structure_factories.UserFactory(
            is_service_account=True, can_use_personal_access_tokens=True
        )
        self.customer = structure_factories.CustomerFactory()
        self.binding = {
            "content_type_id": ContentType.objects.get_for_model(self.customer).id,
            "object_id": self.customer.id,
        }
        self.pat, self.secret = create_pat(
            self.agent,
            name="Site agent: HPC",
            scopes=[PermissionEnum.LIST_ORDERS.value],
            allowed_scopes=[self.binding],
            allowed_networks=["203.0.113.0/24"],
        )
        # A person's own token is never listed here.
        self.person = structure_factories.UserFactory()
        self.own_pat, _ = create_pat(self.person)

    def rotate(self, user, grant=True):
        self.client.force_authenticate(user)
        extra = (
            reauthenticated(user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN)
            if grant
            else {}
        )
        return self.client.post(detail_url(self.pat, "rotate"), **extra)

    def test_staff_list_service_account_tokens_only(self):
        self.client.force_authenticate(self.staff)

        response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["uuid"] for row in response.data], [str(self.pat.uuid)])
        row = response.data[0]
        self.assertEqual(row["username"], self.agent.username)
        self.assertEqual(row["user_uuid"], str(self.agent.uuid))
        self.assertNotIn("token", row)
        self.assertNotIn("token_hash", row)

    def test_filtered_by_the_entity_a_token_is_bound_to(self):
        self.client.force_authenticate(self.staff)
        other = structure_factories.CustomerFactory()

        bound = self.client.get(
            URL, {"scope_type": "customer", "scope_uuid": self.customer.uuid.hex}
        )
        elsewhere = self.client.get(
            URL, {"scope_type": "customer", "scope_uuid": other.uuid.hex}
        )
        half = self.client.get(URL, {"scope_uuid": self.customer.uuid.hex})

        self.assertEqual(len(bound.data), 1)
        self.assertEqual(elsewhere.data, [])
        self.assertEqual(half.data, [])

    def test_others_cannot_list(self):
        for user in (self.person, self.agent):
            self.client.force_authenticate(user)
            self.assertEqual(
                self.client.get(URL).status_code, status.HTTP_403_FORBIDDEN
            )

    @override_config(PAT_ENABLED=True)
    def test_rotation_issues_the_new_token_to_the_service_account(self):
        response = self.rotate(self.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["username"], self.agent.username)
        self.assertEqual(response["Cache-Control"], "no-store")
        new = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new.user, self.agent)
        self.assertEqual(new.scopes, self.pat.scopes)
        self.assertEqual(new.allowed_scopes, [self.binding])
        self.assertEqual(new.allowed_networks, ["203.0.113.0/24"])
        self.assertEqual(new.expires_at, self.pat.expires_at)
        self.pat.refresh_from_db()
        self.assertFalse(self.pat.is_active)
        self.assertFalse(PersonalAccessToken.objects.filter(user=self.staff).exists())
        event = Event.objects.get(event_type="pat_rotated")
        self.assertEqual(event.context["creator_username"], self.staff.username)
        self.assertEqual(event.context["affected_user_username"], self.agent.username)

        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.secret}")
        self.assertEqual(
            self.client.get(ME_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_rotation_needs_re_authentication(self):
        response = self.rotate(self.staff, grant=False)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.pat.refresh_from_db()
        self.assertTrue(self.pat.is_active)
        self.assertEqual(PersonalAccessToken.objects.filter(user=self.agent).count(), 1)

    def test_rotation_of_an_inactive_token_is_refused(self):
        self.pat.is_active = False
        self.pat.save(update_fields=["is_active"])

        response = self.rotate(self.staff)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_config(PAT_ENABLED=True)
    def test_revocation(self):
        self.client.force_authenticate(self.staff)

        response = self.client.delete(detail_url(self.pat))

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.pat.refresh_from_db()
        self.assertFalse(self.pat.is_active)
        event = Event.objects.get(event_type="pat_revoked")
        self.assertEqual(event.context["creator_username"], self.staff.username)
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.secret}")
        self.assertEqual(
            self.client.get(ME_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_a_persons_token_is_not_found_here(self):
        self.client.force_authenticate(self.staff)

        response = self.client.delete(detail_url(self.own_pat))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.own_pat.refresh_from_db()
        self.assertTrue(self.own_pat.is_active)

    def test_an_impersonating_staff_member_cannot_manage_them(self):
        other_staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)
        with mock.patch.object(
            type(self.staff), "impersonator", other_staff, create=True
        ):
            response = self.client.delete(detail_url(self.pat))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.pat.refresh_from_db()
        self.assertTrue(self.pat.is_active)

    @override_config(PAT_ENABLED=True)
    def test_a_staff_personal_access_token_cannot_manage_them(self):
        _pat, token = create_pat(self.staff, scopes=[PermissionEnum.STAFF_ACCESS.value])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        revoked = self.client.delete(detail_url(self.pat))
        rotated = self.client.post(detail_url(self.pat, "rotate"))

        self.assertEqual(revoked.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(rotated.status_code, status.HTTP_403_FORBIDDEN)
        self.pat.refresh_from_db()
        self.assertTrue(self.pat.is_active)
