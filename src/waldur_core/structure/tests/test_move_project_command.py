from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import has_user
from waldur_core.structure.tests import factories, fixtures


class MoveProjectCommandTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.admin = self.fixture.admin
        self.manager = self.fixture.manager
        self.new_customer = factories.CustomerFactory()

    def move(self, *args):
        call_command(
            "move_project",
            "--project",
            self.project.uuid.hex,
            "--customer",
            self.new_customer.uuid.hex,
            *args,
            stdout=StringIO(),
        )
        self.project.refresh_from_db()

    def test_roles_survive_move_with_preserve_flag(self):
        self.move("--preserve-user-permissions")

        self.assertEqual(self.project.customer, self.new_customer)
        self.assertTrue(has_user(self.project, self.admin))
        self.assertTrue(has_user(self.project, self.manager))

    def test_roles_are_revoked_without_preserve_flag(self):
        self.move()

        self.assertEqual(self.project.customer, self.new_customer)
        self.assertFalse(has_user(self.project, self.admin))
        self.assertFalse(has_user(self.project, self.manager))
        revoked = UserRole.objects.filter(scope=self.project, is_active=False)
        self.assertEqual(revoked.count(), 2)
        for role in revoked:
            self.assertIsNone(role.revoked_by)
