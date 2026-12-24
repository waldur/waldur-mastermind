"""Setting the destinations an OpenPortal project may use (#1909)."""

from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_openportal import models


class SetAllowedDestinationsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.info, _ = models.ProjectInfo.objects.update_or_create(
            project=self.fixture.project,
            defaults={"shortname": "destproj", "allowed_destinations": "brics.*"},
        )
        self.client.force_authenticate(self.fixture.staff)

    def put(self, body):
        url = reverse(
            "openportal-projectinfo-set-allowed-destinations",
            kwargs={"project": self.fixture.project.uuid.hex},
        )
        response = self.client.put(url, body, format="json")
        self.info.refresh_from_db()
        return response

    def test_destinations_are_stored(self):
        response = self.put({"allowed_destinations": "a.b.*,c.d"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.info.allowed_destinations, "a.b.*,c.d")

    def test_null_and_empty_string_lift_the_restriction(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                self.put({"allowed_destinations": "brics.*"})

                response = self.put({"allowed_destinations": value})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertIsNone(self.info.allowed_destinations)

    def test_wrong_type_is_refused(self):
        for body in (
            {"allowed_destinations": ["a.*", "b.*"]},
            {"allowed_destinations": {"a": 1}},
            {},
        ):
            with self.subTest(body=body):
                response = self.put(body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("allowed_destinations", response.data)
                self.assertEqual(self.info.allowed_destinations, "brics.*")

    def test_wrong_type_from_the_owner_is_forbidden(self):
        self.client.force_authenticate(self.fixture.owner)

        response = self.put({"allowed_destinations": ["a.*"]})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
