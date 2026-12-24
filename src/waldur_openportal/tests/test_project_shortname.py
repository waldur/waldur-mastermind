"""Setting the shortname of an OpenPortal project validates the request (#1909)."""

from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_openportal import models


class SetProjectShortnameTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.info, _ = models.ProjectInfo.objects.update_or_create(
            project=self.fixture.project,
            defaults={"shortname": "original"},
        )
        self.client.force_authenticate(self.fixture.staff)

    def put(self, body):
        url = reverse(
            "openportal-projectinfo-set-shortname",
            kwargs={"project": self.fixture.project.uuid.hex},
        )
        response = self.client.put(url, body, format="json")
        self.info.refresh_from_db()
        return response

    def test_valid_shortname_is_accepted(self):
        # The current one: the model refuses to replace a shortname.
        response = self.put({"shortname": "original"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.info.shortname, "original")

    def test_wrong_type_or_invalid_shortname_is_refused(self):
        for body in (
            {"shortname": None},
            {"shortname": ""},
            {"shortname": ["myproj1"]},
            {"shortname": {"a": 1}},
            {"shortname": True},
            {"shortname": "ab"},
            {"shortname": "BAD!"},
            {"shortname": "proj-admin"},
            {},
        ):
            with self.subTest(body=body):
                response = self.put(body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("shortname", response.data)
                self.assertEqual(self.info.shortname, "original")

    def test_wrong_type_from_the_owner_is_forbidden(self):
        self.client.force_authenticate(self.fixture.owner)

        for body in ({}, {"shortname": ["a"]}):
            with self.subTest(body=body):
                response = self.put(body)

                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
