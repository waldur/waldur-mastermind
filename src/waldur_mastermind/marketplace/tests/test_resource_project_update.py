from ddt import data, ddt
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories


@ddt
class ResourceProjectStaysOnResourceTest(test.APITestCase):
    """An update cannot move a resource project to another resource, whoever
    asks: only rights on the current resource are checked."""

    def setUp(self):
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        own = structure_fixtures.ProjectFixture()
        foreign = structure_fixtures.ProjectFixture()
        offering = self._offering()
        self.resource = factories.ResourceFactory(
            project=own.project, offering=offering
        )
        self.foreign_resource = factories.ResourceFactory(
            project=foreign.project, offering=self._offering()
        )
        self.resource_project = models.ResourceProject.objects.create(
            resource=self.resource, name="Old name"
        )
        provider = structure_factories.UserFactory()
        offering.customer.add_user(provider, CustomerRole.OWNER)
        self.callers = {
            "marketplace-resource-project": own.admin,
            "marketplace-provider-resource-project": provider,
        }

    def _offering(self):
        return factories.OfferingFactory(
            plugin_options={"enable_resource_projects": True}
        )

    def _update(self, basename, method, resource):
        self.client.force_authenticate(self.callers[basename])
        url = reverse(
            f"{basename}-detail", kwargs={"uuid": self.resource_project.uuid.hex}
        )
        return getattr(self.client, method)(
            url, {"resource": resource.uuid.hex, "name": "New name"}, format="json"
        )

    @data(
        ("marketplace-resource-project", "patch"),
        ("marketplace-resource-project", "put"),
        ("marketplace-provider-resource-project", "patch"),
        ("marketplace-provider-resource-project", "put"),
    )
    def test_another_resource_is_refused(self, case):
        response = self._update(*case, self.foreign_resource)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("resource", response.data)
        self.resource_project.refresh_from_db()
        self.assertEqual(self.resource_project.resource, self.resource)
        self.assertEqual(self.resource_project.name, "Old name")

    @data("marketplace-resource-project", "marketplace-provider-resource-project")
    def test_update_naming_current_resource_succeeds(self, basename):
        response = self._update(basename, "put", self.resource)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_create_requires_resource(self):
        self.client.force_authenticate(self.callers["marketplace-resource-project"])
        response = self.client.post(
            reverse("marketplace-resource-project-list"), {"name": "Another"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("resource", response.data)
