from rest_framework import test

from waldur_core.core.tests.helpers import (
    NonObjectBodyMixin,
    override_waldur_core_settings,
)


@override_waldur_core_settings(AUTHENTICATION_METHODS=["VALIMO"])
class ValimoResultTest(NonObjectBodyMixin, test.APITestCase):
    def test_non_object_body_is_refused(self):
        self.assert_non_object_body_refused("/api/auth-valimo/result/")
