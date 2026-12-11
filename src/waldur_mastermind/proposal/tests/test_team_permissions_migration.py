from importlib import import_module

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.migrations.state import ProjectState
from rest_framework import test

from waldur_core.permissions.models import Role, RolePermission
from waldur_mastermind.proposal import models

migration = import_module("waldur_mastermind.proposal.migrations.0125_team_permissions")

TEAM_PERMISSIONS = ("PROPOSAL.EVALUATE", "PROPOSAL.REVIEW")


class TeamPermissionsMigrationTest(test.APITestCase):
    def setUp(self):
        # Descriptor-free historical models, as the migration gets them.
        self.historical_apps = ProjectState.from_apps(apps).apps
        RolePermission.objects.filter(permission__in=TEAM_PERMISSIONS).delete()
        Role.objects.filter(name__startswith="ROUND.").delete()
        self.call_ct = ContentType.objects.get_for_model(models.Call)

    def migrate(self):
        migration.grant_team_permissions(self.historical_apps, None)

    def permissions_of(self, role):
        return set(
            RolePermission.objects.filter(role=role).values_list(
                "permission", flat=True
            )
        )

    def test_call_roles_and_their_clones_get_their_team_permission(self):
        panel_member, _ = Role.objects.get_or_create(
            name="CALL.PANEL_MEMBER",
            content_type=self.call_ct,
            defaults={"is_system_role": True},
        )
        reviewer, _ = Role.objects.get_or_create(
            name="CALL.REVIEWER",
            content_type=self.call_ct,
            defaults={"is_system_role": True},
        )
        clone = Role.objects.create(
            name="CALL.acme.PANEL_MEMBER",
            content_type=self.call_ct,
            template=panel_member,
        )
        unrelated = Role.objects.create(
            name="CALL.acme.CUSTOM", content_type=self.call_ct
        )

        self.migrate()
        self.migrate()  # idempotent

        self.assertIn("PROPOSAL.EVALUATE", self.permissions_of(panel_member))
        self.assertIn("PROPOSAL.EVALUATE", self.permissions_of(clone))
        self.assertIn("PROPOSAL.REVIEW", self.permissions_of(reviewer))
        self.assertNotIn("PROPOSAL.REVIEW", self.permissions_of(panel_member))
        self.assertFalse(set(TEAM_PERMISSIONS) & self.permissions_of(unrelated))

    def test_round_roles_are_created_with_their_permissions(self):
        self.migrate()
        self.migrate()  # idempotent

        round_ct = ContentType.objects.get_for_model(models.Round)
        panel_member = Role.objects.get(name="ROUND.PANEL_MEMBER")
        reviewer = Role.objects.get(name="ROUND.REVIEWER")
        for role in (panel_member, reviewer):
            self.assertEqual(role.content_type, round_ct)
            self.assertTrue(role.is_system_role)
        self.assertEqual(panel_member.description, "Round panel member")
        self.assertEqual(
            self.permissions_of(panel_member), {"PROPOSAL.LIST", "PROPOSAL.EVALUATE"}
        )
        self.assertEqual(
            self.permissions_of(reviewer), {"PROPOSAL.LIST", "PROPOSAL.REVIEW"}
        )

    def test_a_round_role_created_bare_gets_its_permissions(self):
        bare = Role.objects.create(
            name="ROUND.REVIEWER",
            content_type=ContentType.objects.get_for_model(models.Round),
            is_system_role=True,
        )

        self.migrate()

        self.assertEqual(
            self.permissions_of(bare), {"PROPOSAL.LIST", "PROPOSAL.REVIEW"}
        )
