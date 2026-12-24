"""Coverage for 0114_retire_awarded_project_roles: call mappings, invitations
and grants move from the retired awarded-project roles to the originals."""

from importlib import import_module

from django.apps import apps as django_apps
from django.test import TestCase

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import ProjectRole, ProposalRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.tests import factories as users_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.tests import factories

migration = import_module(
    "waldur_mastermind.proposal.migrations.0114_retire_awarded_project_roles"
)


def _replacements():
    return (
        (ProjectRole.PRINCIPAL_INVESTIGATOR, ProjectRole.MANAGER),
        (ProjectRole.CO_INVESTIGATOR, ProjectRole.ADMIN),
        (ProjectRole.COLLABORATOR, ProjectRole.MEMBER),
    )


def _migrate():
    migration.move_to_original_roles(django_apps, None)


class RetireAwardedProjectRolesTest(TestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()

    def test_moves_call_mappings(self):
        call = factories.CallFactory()
        call.proposalprojectrolemapping_set.all().delete()
        proposal_roles = (
            ProposalRole.MANAGER,
            ProposalRole.ADMIN,
            ProposalRole.MEMBER,
        )
        for proposal_role, (retired, _) in zip(proposal_roles, _replacements()):
            models.ProposalProjectRoleMapping.objects.create(
                call=call, proposal_role=proposal_role, project_role=retired
            )

        _migrate()

        self.assertEqual(
            {
                (m.proposal_role.name, present(m.project_role).name)
                for m in call.proposalprojectrolemapping_set.all()
            },
            {
                (RoleEnum.PROPOSAL_MANAGER, RoleEnum.PROJECT_MANAGER),
                (RoleEnum.PROPOSAL_ADMIN, RoleEnum.PROJECT_ADMIN),
                (RoleEnum.PROPOSAL_MEMBER, RoleEnum.PROJECT_MEMBER),
            },
        )

    def test_moves_grants(self):
        users = {}
        for retired, original in _replacements():
            user = structure_factories.UserFactory()
            self.project.add_user(user, retired)
            users[user] = original

        _migrate()

        for user, original in users.items():
            self.assertEqual(
                list(
                    UserRole.objects.filter(user=user, is_active=True).values_list(
                        "role__name", flat=True
                    )
                ),
                [original.name],
            )

    def test_moves_revoked_grants(self):
        user = structure_factories.UserFactory()
        grant = self.project.add_user(user, ProjectRole.COLLABORATOR)
        grant.is_active = False
        grant.save(update_fields=["is_active"])

        _migrate()

        grant.refresh_from_db()
        self.assertEqual(grant.role, ProjectRole.MEMBER)
        self.assertFalse(grant.is_active)

    def test_keeps_a_single_active_grant_when_the_original_is_already_held(self):
        user = structure_factories.UserFactory()
        retired = self.project.add_user(user, ProjectRole.COLLABORATOR)
        original = self.project.add_user(user, ProjectRole.MEMBER)

        _migrate()

        retired.refresh_from_db()
        self.assertFalse(retired.is_active)
        self.assertEqual(
            list(
                UserRole.objects.filter(user=user, is_active=True).values_list(
                    "pk", flat=True
                )
            ),
            [original.pk],
        )

    def test_moves_invitations(self):
        invitation = users_factories.ProjectInvitationFactory(
            scope=self.project, role=ProjectRole.PRINCIPAL_INVESTIGATOR
        )
        group_invitation = users_factories.ProjectGroupInvitationFactory(
            scope=self.project, role=ProjectRole.COLLABORATOR
        )
        auto_project_invitation = users_factories.CustomerGroupInvitationFactory(
            scope=self.project.customer,
            auto_create_project=True,
            project_role=ProjectRole.CO_INVESTIGATOR,
        )

        _migrate()

        invitation.refresh_from_db()
        group_invitation.refresh_from_db()
        auto_project_invitation.refresh_from_db()
        self.assertEqual(invitation.role, ProjectRole.MANAGER)
        self.assertEqual(group_invitation.role, ProjectRole.MEMBER)
        self.assertEqual(auto_project_invitation.project_role, ProjectRole.ADMIN)
