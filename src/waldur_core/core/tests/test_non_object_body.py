"""A body that is valid JSON but not an object is refused with 400 (#1891)."""

from unittest import mock

from django.http import QueryDict
from django.test import SimpleTestCase
from rest_framework import test
from rest_framework.exceptions import ValidationError

from waldur_core.core.tests.helpers import NON_OBJECT_BODIES, NonObjectBodyMixin
from waldur_core.core.utils import request_object
from waldur_core.structure.tests import factories as structure_factories


class RequestObjectTest(SimpleTestCase):
    def test_object_and_form_data_are_returned(self):
        for body in ({}, {"a": 1}, QueryDict("a=1")):
            with self.subTest(body=body):
                self.assertIs(request_object(mock.Mock(data=body)), body)

    def test_anything_else_is_refused(self):
        for body in NON_OBJECT_BODIES:
            with self.subTest(body=body), self.assertRaises(ValidationError):
                request_object(mock.Mock(data=body))


class NonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def test_anonymous_endpoints(self):
        for url in (
            "/api/user-invitations/approve/",
            "/api/user-invitations/reject/",
        ):
            self.assert_non_object_body_refused(url)

    def test_user_endpoints(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        self.assert_non_object_body_refused("/api/users/confirm_email/")

    @mock.patch("waldur_core.user_actions.tasks.update_user_actions.delay")
    def test_staff_endpoints(self, delay):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for url in (
            "/api/override-settings/",
            "/api/query/",
            "/api/stats/query/",
            "/api/rabbitmq-stats/",
            "/api/user-actions/update_actions/",
        ):
            self.assert_non_object_body_refused(url)
        delay.assert_not_called()

    def test_a_user_who_is_not_staff_is_still_forbidden(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.send_json("/api/query/", [])

        self.assertEqual(response.status_code, 403)
