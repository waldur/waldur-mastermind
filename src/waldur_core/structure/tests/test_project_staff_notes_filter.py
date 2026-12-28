from rest_framework import test

from waldur_core.structure.tests import factories, fixtures


class ProjectStaffNotesFilterTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.project.staff_notes = "Granted via the 2026 pilot"
        self.project.save()
        factories.ProjectFactory(customer=self.fixture.customer)

    def list_projects(self, user, text="pilot"):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProjectFactory.get_list_url(), {"staff_notes": text}
        )
        return [row["uuid"] for row in response.data]

    def test_staff_finds_project_by_staff_notes(self):
        self.assertEqual(
            self.list_projects(self.fixture.staff), [self.project.uuid.hex]
        )

    def test_match_ignores_case(self):
        self.assertEqual(
            self.list_projects(self.fixture.staff, "PILOT"), [self.project.uuid.hex]
        )

    def test_support_finds_project_by_staff_notes(self):
        support = factories.UserFactory(is_support=True)
        self.assertEqual(self.list_projects(support), [self.project.uuid.hex])

    def test_owner_cannot_filter_by_staff_notes(self):
        self.assertEqual(self.list_projects(self.fixture.owner), [])
