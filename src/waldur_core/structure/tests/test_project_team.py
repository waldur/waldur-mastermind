from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.tests.factories import RoleFactory
from waldur_core.structure import models
from waldur_core.structure.tests import factories, fixtures

PROJECT_ADMIN = RoleEnum.PROJECT_ADMIN
PROJECT_MANAGER = RoleEnum.PROJECT_MANAGER


class ProjectTeamTestMixin(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.admin = self.fixture.admin
        self.manager = self.fixture.manager
        self.empty_project = factories.ProjectFactory(customer=self.fixture.customer)
        # Sees the project but not its team: a project role without
        # PROJECT.VIEW_TEAM, on a project in another organization.
        self.outsider_project = factories.ProjectFactory()
        self.reader = factories.UserFactory()
        reader_role = RoleFactory(
            name="PROJECT.READER",
            content_type=ContentType.objects.get_for_model(models.Project),
        )
        self.outsider_project.add_user(self.reader, reader_role)
        self.project.add_user(self.reader, reader_role)

    def get(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ProjectFactory.get_list_url(), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data


class ProjectTeamFieldTest(ProjectTeamTestMixin):
    def teams(self, user):
        rows = self.get(user, field=["uuid", "team"])
        return {row["uuid"]: row["team"] for row in rows}

    def test_lists_each_role_with_its_user(self):
        team = self.teams(self.fixture.staff)[self.project.uuid.hex]
        self.assertEqual(
            sorted((m["user_uuid"], m["role_name"]) for m in team),
            sorted(
                [
                    (self.admin.uuid.hex, PROJECT_ADMIN),
                    (self.manager.uuid.hex, PROJECT_MANAGER),
                    (self.reader.uuid.hex, "PROJECT.READER"),
                ]
            ),
        )

    def test_project_without_members_has_empty_team(self):
        self.assertEqual(
            self.teams(self.fixture.staff)[self.empty_project.uuid.hex], []
        )

    def test_team_is_null_where_viewer_may_not_list_it(self):
        teams = self.teams(self.reader)
        self.assertIsNone(teams[self.outsider_project.uuid.hex])

    def test_owner_sees_teams_of_organization_projects(self):
        teams = self.teams(self.fixture.owner)
        self.assertEqual(len(teams[self.project.uuid.hex]), 3)

    def test_left_out_unless_requested(self):
        rows = self.get(self.fixture.staff)
        self.assertTrue(rows)
        self.assertTrue(all("team" not in row for row in rows))

    def test_query_count_does_not_grow_with_projects(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.get(self.fixture.staff, field=["uuid", "team"])
            return len(queries)

        count()  # Warm the caches the first request fills.
        before = count()
        for _ in range(5):
            project = factories.ProjectFactory(customer=self.fixture.customer)
            project.add_user(factories.UserFactory(), PROJECT_ADMIN)
        self.assertEqual(count(), before)


class ProjectTeamFilterTest(ProjectTeamTestMixin):
    def uuids(self, user, **params):
        return sorted(row["uuid"] for row in self.get(user, field=["uuid"], **params))

    def test_role_alone_finds_projects_where_anyone_holds_it(self):
        self.assertEqual(
            self.uuids(self.fixture.staff, user_role=PROJECT_MANAGER),
            [self.project.uuid.hex],
        )

    def test_role_alone_skips_deactivated_users(self):
        self.manager.is_active = False
        self.manager.save()
        self.assertEqual(self.uuids(self.fixture.staff, user_role=PROJECT_MANAGER), [])

    def test_person_filter_skips_teams_viewer_may_not_list(self):
        outsider = factories.UserFactory()
        self.outsider_project.add_user(outsider, PROJECT_ADMIN)
        self.assertEqual(
            self.uuids(self.reader, user_uuid_with_active_role=outsider.uuid.hex),
            [],
        )

    def test_role_filter_skips_teams_viewer_may_not_list(self):
        self.assertEqual(
            self.uuids(self.reader, user_role="PROJECT.READER"),
            [],
        )

    def test_user_may_always_find_own_projects(self):
        self.assertEqual(
            self.uuids(self.reader, user_uuid_with_active_role=self.reader.uuid.hex),
            sorted([self.project.uuid.hex, self.outsider_project.uuid.hex]),
        )
