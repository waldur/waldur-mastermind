from unittest import mock

from ddt import data, ddt
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_openportal import models

PORTAL = "portal.example"
URLS = (
    "/api/openportal-project-usage-reports/",
    "/api/openportal-project-storage-reports/",
)


@ddt
class CachedReportVisibilityTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        models.Allocation.objects.create(
            name="allocation",
            project=self.fixture.project,
            service_settings=structure_factories.ServiceSettingsFactory(),
            backend_id=f"alloc.{PORTAL}",
        )
        models.ProjectInfo.objects.create(project=self.fixture.project, shortname="sn")
        for identifier in (f"alloc.{PORTAL}", f"sn.{PORTAL}", f"other.{PORTAL}"):
            for model in (
                models.CachedProjectUsageReport,
                models.CachedProjectStorageReport,
            ):
                model.objects.create(
                    year=2026,
                    month=12,
                    project_identifier=identifier,
                    resource="cluster",
                    report={},
                )
        self.client.force_authenticate(self.fixture.admin)

    def identifiers(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return sorted(row["project_identifier"] for row in response.data)

    @data(*URLS)
    def test_without_the_config_the_allocations_alone_count(self, url):
        with mock.patch(
            "waldur_openportal.config.ensure_config_loaded", return_value=False
        ):
            self.assertEqual(self.identifiers(url), [f"alloc.{PORTAL}"])

    @data(*URLS)
    def test_with_the_config_the_shortnames_count_too(self, url):
        with (
            mock.patch(
                "waldur_openportal.config.ensure_config_loaded", return_value=True
            ),
            mock.patch("openportal.get_portal", return_value=PORTAL),
        ):
            self.assertEqual(self.identifiers(url), [f"alloc.{PORTAL}", f"sn.{PORTAL}"])
