from uuid import uuid4

from rest_framework import status, test

from waldur_core.core.tests.helpers import (
    NonObjectBodyMixin,
    override_waldur_core_settings,
)


@override_waldur_core_settings(AUTHENTICATION_METHODS=["VALIMO"])
class ValimoResultTest(NonObjectBodyMixin, test.APITestCase):
    url = "/api/auth-valimo/result/"

    def test_non_object_body_is_refused(self):
        self.assert_non_object_body_refused(self.url)

    def test_declared_serializer_checks_the_uuid(self):
        for body in (
            {},
            *({"uuid": uuid} for uuid in (None, "", "not-a-uuid", ["x"], {"a": 1})),
        ):
            with self.subTest(body=body):
                response = self.client.post(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("uuid", response.data)

    def test_declared_serializer_keeps_404_for_an_unknown_login(self):
        response = self.client.post(self.url, {"uuid": uuid4().hex})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
