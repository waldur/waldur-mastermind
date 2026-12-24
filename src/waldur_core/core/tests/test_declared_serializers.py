"""The request serializer named in the API schema is the one that runs (#1910)."""

from unittest import mock
from uuid import uuid4

from django.conf import settings
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories

WRONG_STRINGS = (None, "", [], ["x"], {"a": 1}, True)


class InvitationTokenTest(test.APITestCase):
    def test_declared_serializer_checks_the_token_without_signing_in(self):
        for action in ("approve", "reject"):
            url = f"/api/user-invitations/{action}/"
            for token in WRONG_STRINGS:
                with self.subTest(action=action, token=token):
                    response = self.client.post(url, {"token": token})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("token", response.data)

            with self.subTest(action=action, body="empty"):
                response = self.client.post(url, {})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("token", response.data)

    def test_declared_serializer_leaves_a_number_to_the_signature_check(self):
        # A number is read as text, as in any text field, and used to be a 500.
        for action in ("approve", "reject"):
            with self.subTest(action=action):
                response = self.client.post(
                    f"/api/user-invitations/{action}/", {"token": 5}
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data, ["Invalid signature."])


class ConfirmEmailTest(test.APITestCase):
    url = "/api/users/confirm_email/"

    def test_declared_serializer_checks_the_code(self):
        for body in ({}, *({"code": code} for code in WRONG_STRINGS)):
            with self.subTest(body=body):
                response = self.client.post(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("code", response.data)

    def test_declared_serializer_keeps_the_answers_to_an_unknown_code(self):
        malformed = self.client.post(self.url, {"code": "not-a-uuid"})
        unknown = self.client.post(self.url, {"code": uuid4().hex})

        self.assertEqual(malformed.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(unknown.status_code, status.HTTP_404_NOT_FOUND)


@mock.patch("waldur_core.user_actions.tasks.update_user_actions.delay")
class UpdateUserActionsTest(test.APITestCase):
    url = "/api/user-actions/update_actions/"

    def test_declared_serializer_queues_nothing_for_a_wrong_type(self, delay):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for value in ([], ["x"], {"a": 1}, True):
            with self.subTest(value=value):
                response = self.client.post(self.url, {"provider_action_type": value})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("provider_action_type", response.data)
        delay.assert_not_called()

    def test_declared_serializer_passes_the_type_on(self, delay):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for value in ("pending_order", None):
            with self.subTest(value=value):
                delay.reset_mock()

                response = self.client.post(self.url, {"provider_action_type": value})

                self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
                self.assertEqual(response.data["provider_action_type"], value)
                delay.assert_called_once_with(provider_action_type=value)

    def test_declared_serializer_does_not_come_before_the_permission(self, delay):
        body = {"provider_action_type": ["x"]}

        anonymous = self.client.post(self.url, body)
        self.client.force_authenticate(structure_factories.UserFactory(is_support=True))
        support = self.client.post(self.url, body)

        self.assertEqual(anonymous.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(support.status_code, status.HTTP_403_FORBIDDEN)
        delay.assert_not_called()


class QueryTest(test.APITestCase):
    url = "/api/query/"

    def test_declared_serializer_checks_the_query(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for query in WRONG_STRINGS:
            with self.subTest(query=query):
                response = self.client.post(self.url, {"query": query})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("query", response.data)

    def test_declared_serializer_lets_a_query_through(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        with (
            mock.patch.dict(
                settings.DATABASES, {"readonly": {"ATOMIC_REQUESTS": False}}
            ),
            mock.patch("waldur_core.core.views.connections") as connections,
        ):
            cursor = connections["readonly"].cursor().__enter__()
            cursor.fetchall.return_value = [["a", 1]]
            response = self.client.post(self.url, {"query": "SELECT 1"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, [["a", 1]])
        cursor.execute.assert_called_once_with("SELECT 1")

    def test_declared_serializer_does_not_come_before_the_permission(self):
        body = {"query": ["x"]}

        anonymous = self.client.post(self.url, body)
        self.client.force_authenticate(structure_factories.UserFactory(is_support=True))
        support = self.client.post(self.url, body)

        self.assertEqual(anonymous.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(support.status_code, status.HTTP_403_FORBIDDEN)
