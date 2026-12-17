from rest_framework import status

from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import bindings, enums
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_bindings import BindingTestBase


class SelectorPreviewTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.owner)

    def preview(self, selector, component=None):
        data = {"selector": selector}
        if component is not None:
            data["component"] = component.uuid.hex
        return self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "preview_selector/",
            data,
            format="json",
        )

    def names(self, rows):
        return [row["name"] for row in rows]

    def test_new_selector_lists_what_it_would_bind_and_saves_nothing(self):
        self.web.selector = {"type": "manual"}
        self.web.save()
        self.vm("kp-db-1")
        self.vm("kp-db-2")
        self.vm("kp-web-1")
        response = self.preview({"type": "resource", "name_glob": "kp-db-*"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.names(response.data["would_bind"]), ["kp-db-1", "kp-db-2"]
        )
        row = response.data["would_bind"][0]
        self.assertEqual(row["offering_name"], self.offering.name)
        self.assertEqual(row["project_name"], self.project.name)
        self.assertEqual(response.data["would_unbind"], [])
        self.assertEqual(response.data["kept"], [])
        self.assertEqual(self.environment.components.count(), 1)

    def test_changed_selector_of_a_component(self):
        self.vm("kp-web-1")
        self.vm("kp-web-old")
        self.vm("kp-web-2")
        self.assertEqual(self.live(self.web).count(), 3)
        response = self.preview(
            {"type": "resource", "name_glob": "kp-web-[0-9]"}, component=self.web
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.names(response.data["kept"]), ["kp-web-1", "kp-web-2"])
        self.assertEqual(response.data["would_bind"], [])
        (gone,) = response.data["would_unbind"]
        self.assertEqual(gone["name"], "kp-web-old")
        self.assertEqual(gone["reason"], bindings.NO_LONGER_MATCHES)
        # Nothing was saved or unbound.
        self.assertEqual(self.live(self.web).count(), 3)

    def test_manual_selector_unbinds_selected_resources_only(self):
        self.vm("kp-web-1")
        handpicked = self.vm("handpicked")
        bindings.bind(self.web, handpicked, enums.BindingOrigins.MANUAL)
        response = self.preview({"type": "manual"}, component=self.web)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (gone,) = response.data["would_unbind"]
        self.assertEqual(gone["name"], "kp-web-1")
        self.assertEqual(gone["reason"], bindings.SELECTOR_REMOVED)

    def test_resource_held_by_another_component_is_named(self):
        self.vm("kp-web-1")
        response = self.preview({"type": "resource", "name_glob": "kp-*"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (held,) = response.data["held_elsewhere"]
        self.assertEqual(held["name"], "kp-web-1")
        self.assertEqual(held["component_name"], "web")
        self.assertEqual(held["component_uuid"], self.web.uuid.hex)
        self.assertEqual(held["environment_name"], self.environment.name)
        self.assertEqual(response.data["would_bind"], [])

    def test_other_organisations_resources_are_not_selected(self):
        marketplace_factories.ResourceFactory(
            name="kp-web-9", offering=self.offering, plan=self.plan
        )
        response = self.preview({"type": "resource", "name_glob": "kp-web-*"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["would_bind"], [])

    def test_invalid_selector_is_refused(self):
        response = self.preview({"type": "resource", "colour": "blue"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("selector", response.data)

    def test_component_of_another_environment_is_refused(self):
        other = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer)
        )
        response = self.preview({"type": "manual"}, component=other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("component", response.data)

    def test_project_member_may_not_preview(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.preview({"type": "manual"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_project_level_user_is_told_about_their_projects_only(self):
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        self.vm("kp-db-1")
        self.vm("kp-db-2", project=other_project)
        user = structure_factories.UserFactory()
        other_project.add_user(user, ProjectRole.MEMBER)
        result = bindings.preview(
            self.environment, {"type": "resource", "name_glob": "kp-db-*"}, user=user
        )
        self.assertEqual(self.names(result["would_bind"]), ["kp-db-2"])
