import uuid as uuid_lib

from ddt import data, ddt
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.core.enums import CoreStates
from waldur_core.core.tests.concurrency import inject_before_lock
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.tests import factories


class ResourceProjectUpdateBase(test.APITestCase):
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


@ddt
class ResourceProjectStaysOnResourceTest(ResourceProjectUpdateBase):
    """An update cannot move a resource project to another resource, whoever
    asks: only rights on the current resource are checked."""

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
        # Whether the other resource exists is not told.
        self.assertEqual(response.data["resource"][0].code, "does_not_exist")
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


class ResourceProjectCreateAccessTest(test.APITestCase):
    """A caller without rights on a resource learns nothing about it."""

    def setUp(self):
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE)
        self.fixture = structure_fixtures.ProjectFixture()
        self.resource = factories.ResourceFactory(
            project=self.fixture.project,
            offering=factories.OfferingFactory(
                plugin_options={
                    "enable_resource_projects": True,
                    "resource_projects_limit_policy": "per_project",
                }
            ),
            limits={"cpu": 37},
        )
        factories.OfferingComponentFactory(
            offering=self.resource.offering, type="cpu", billing_type=BillingTypes.LIMIT
        )
        models.ResourceProject.objects.create(resource=self.resource, name="taken")

    def _create(self, user=None, uuid=None, **payload):
        if user:
            self.client.force_authenticate(user)
        uuid = uuid or self.resource.uuid.hex
        response = self.client.post(
            reverse("marketplace-resource-project-list"),
            {"resource": uuid, "name": "new", **payload},
            format="json",
        )
        return response.status_code, str(response.data).replace(uuid, "<uuid>")

    def test_stranger_gets_the_answer_for_a_missing_resource(self):
        user = structure_factories.UserFactory()
        missing = self._create(user, uuid="0" * 32)
        self.assertEqual(missing[0], status.HTTP_400_BAD_REQUEST)
        for payload in (
            {},
            {"limits": {"cpu": 1}},
            {"limits": {"cpu": 9999}},
            {"name": "taken"},
        ):
            self.assertEqual(self._create(user, **payload), missing)
        spelling = self.resource.uuid.hex
        for uuid in (str(uuid_lib.UUID(spelling)), spelling.upper()):
            self.assertEqual(self._create(user, uuid=uuid), missing)

    def test_token_bound_elsewhere_gets_the_answer_for_a_missing_resource(self):
        elsewhere = structure_factories.ProjectFactory(customer=self.fixture.customer)
        use_pat(
            self.client,
            self.fixture.admin,
            PermissionEnum.UPDATE_RESOURCE.value,
            bindings=[elsewhere],
        )
        self.assertEqual(self._create(), self._create(uuid="0" * 32))

    def test_reader_of_the_resource_is_refused_whatever_they_send(self):
        for payload in ({}, {"limits": {"cpu": 9999}}, {"name": "taken"}):
            code, _ = self._create(self.fixture.member, **payload)
            self.assertEqual(code, status.HTTP_403_FORBIDDEN)

    def test_editor_gets_the_detailed_error(self):
        code, text = self._create(self.fixture.admin, limits={"cpu": 9999})
        self.assertEqual(code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("37", text)
        code, _ = self._create(self.fixture.admin, limits={"cpu": 1})
        self.assertEqual(code, status.HTTP_201_CREATED)


@ddt
class ResourceProjectEditTest(ResourceProjectUpdateBase):
    BASENAMES = (
        "marketplace-resource-project",
        "marketplace-provider-resource-project",
    )

    def _patch(self, basename, query=""):
        self.client.force_authenticate(self.callers[basename])
        url = reverse(
            f"{basename}-detail", kwargs={"uuid": self.resource_project.uuid.hex}
        )
        return self.client.patch(url + query, {"name": "New name"}, format="json")

    def test_only_staff_delete_a_removed_project_for_good(self):
        self.resource_project.delete()
        rows = models.ResourceProject.objects.filter(pk=self.resource_project.pk)
        url = reverse(
            "marketplace-resource-project-detail",
            kwargs={"uuid": self.resource_project.uuid.hex},
        )
        url += "?include_removed=true&force=true"
        self.client.force_authenticate(self.callers["marketplace-resource-project"])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(rows.exists())
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(rows.exists())

    @data(*BASENAMES)
    def test_removed_project_cannot_be_edited(self, basename):
        self.resource_project.delete()
        for query in ("", "?include_removed=true"):
            response = self._patch(basename, query)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_removed_project_can_be_read_and_recovered(self):
        self.resource_project.delete()
        self.client.force_authenticate(self.callers["marketplace-resource-project"])
        url = reverse(
            "marketplace-resource-project-detail",
            kwargs={"uuid": self.resource_project.uuid.hex},
        )
        response = self.client.get(url + "?include_removed=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.post(url + "recover/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @data(*BASENAMES)
    def test_edit_keeps_what_the_site_agent_saved(self, basename):
        rows = models.ResourceProject.objects.filter(pk=self.resource_project.pk)
        with inject_before_lock(
            models.ResourceProject,
            lambda: rows.update(backend_id="new-id", state=CoreStates.OK),
        ) as injected:
            response = self._patch(basename)
        self.assertEqual(injected.triggered, 1)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.resource_project.refresh_from_db()
        self.assertEqual(self.resource_project.name, "New name")
        self.assertEqual(self.resource_project.backend_id, "new-id")
        self.assertEqual(self.resource_project.state, CoreStates.OK)

    @data(*BASENAMES)
    def test_project_removed_meanwhile_is_not_edited(self, basename):
        rows = models.ResourceProject.objects.filter(pk=self.resource_project.pk)
        with inject_before_lock(
            models.ResourceProject, lambda: rows.update(is_removed=True)
        ):
            response = self._patch(basename)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(rows.get().name, "Old name")
