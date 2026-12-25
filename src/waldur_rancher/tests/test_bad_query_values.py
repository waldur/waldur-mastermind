"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory
from waldur_rancher import models
from waldur_rancher.tests import factories


class KeycloakGroupRoleTest(test.APITestCase):
    url = "/api/keycloak-groups/"

    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))

    def test_role_filters_by_its_id(self):
        groups = [
            models.KeycloakGroup.objects.create(
                name="group", scope_uuid=factories.ClusterFactory().uuid, role=role
            )
            for role in (
                factories.RoleTemplateFactory(),
                factories.RoleTemplateFactory(),
            )
        ]

        response = self.client.get(self.url, {"role": groups[0].role_id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item["uuid"] for item in response.data], [groups[0].uuid.hex])

    def test_bad_query_value_is_refused(self):
        for value in ("garbage", "1.5"):
            with self.subTest(value=value):
                response = self.client.get(self.url, {"role": value})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("role", response.data)
