"""Roles held on a call, round or proposal end when it is deleted."""

from importlib import import_module
from unittest import mock

from ddt import data, ddt
from django.apps import apps as django_apps
from django.contrib.contenttypes.models import ContentType
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions import tasks as permission_tasks
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole, RoundRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import contributions, handlers, models, workflow_service
from waldur_mastermind.proposal.enums import (
    ContributorSources,
    OutcomeSets,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    TeamScopes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_panel_round_chairs import RoundChairsBase
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    EvaluatorRoleTestMixin,
)

backfill = import_module(
    "waldur_mastermind.proposal.migrations.0094_call_workflow_backfill"
)
cleanup = import_module(
    "waldur_mastermind.proposal.migrations.0171_deactivate_orphaned_roles"
)

SCOPES = {
    "call": (factories.CallFactory, lambda: CallRole.REVIEWER),
    "round": (factories.RoundFactory, lambda: RoundRole.REVIEWER),
    "proposal": (factories.ProposalFactory, lambda: ProposalRole.MANAGER),
}


def _grant(model, object_id, role):
    """An active role, written without the signals of a grant."""
    return UserRole.objects.create(
        user=structure_factories.UserFactory(),
        role=role,
        content_type=ContentType.objects.get_for_model(model),
        object_id=object_id,
    )


@ddt
class ScopeDeletionTest(test.APITestCase):
    @data(*SCOPES)
    def test_roles_are_revoked_with_their_scope(self, name):
        factory, get_role = SCOPES[name]
        scope, other = factory(), factory()
        role = _grant(type(scope), scope.pk, get_role())
        other_role = _grant(type(scope), other.pk, get_role())

        scope.delete()

        role.refresh_from_db()
        other_role.refresh_from_db()
        self.assertFalse(role.is_active)
        self.assertEqual(role.revoke_reason, f"{name.capitalize()} deletion")
        self.assertTrue(other_role.is_active)

    def test_call_with_team_is_deleted_through_the_api(self):
        call = factories.CallFactory()
        for role in (CallRole.MANAGER, CallRole.REVIEWER, CallRole.PANEL_MEMBER):
            call.add_user(structure_factories.UserFactory(), role)
        roles = UserRole.objects.filter(scope=call)
        role_ids = list(roles.values_list("pk", flat=True))
        self.assertEqual(len(role_ids), 3)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        response = self.client.delete(factories.CallFactory.get_protected_url(call))

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            UserRole.objects.filter(pk__in=role_ids, is_active=True).exists()
        )


def _delete_instance(call_round):
    # As the API and an admin's delete page do.
    call_round.delete()


def _delete_queryset(call_round):
    # As the admin's bulk action does.
    models.Round.objects.filter(pk=call_round.pk).delete()


@ddt
class RoundUnderEvaluationDeletionTest(EvaluatorRoleTestMixin, test.APITestCase):
    """The API keeps a round that has proposals, Django admin does not. Its
    proposals are deleted with it, not moved on by its team losing their
    roles."""

    def setUp(self):
        super().setUp()
        # A review protects its round from deletion; the fixture adds one on
        # another proposal of the round.
        self.fixture.review.delete()
        panel_step = self.add_step(
            "panel-assessment",
            StepKinds.ASSESSMENT,
            "Panel assessment",
            2,
            outcome_set=OutcomeSets.DONE,
            contributor_source=f"{ContributorSources.CALL_ROLE}:panel_member",
            completer=ResponsibleRoles.CALL_MANAGER,
        )
        self.reach_assignment_step()
        self.assign(self.panel_1, is_lead=True)
        self.assign(self.panel_2)
        self.assertEqual(self.complete("done").status_code, status.HTTP_200_OK)

        # The team is the round's from here on.
        models.Call.objects.filter(pk=self.call.pk).update(team_scope=TeamScopes.ROUND)
        UserRole.objects.filter(scope=self.call, user=self.panel_3).delete()
        self.round = models.Round.objects.get(pk=self.proposal.round_id)
        self.round.add_user(self.panel_3, RoundRole.PANEL_MEMBER)
        self.role_on_round = UserRole.objects.get(scope=self.round, user=self.panel_3)
        self.slot = contributions.resolve_contribution(
            self.panel_3,
            models.ProposalWorkflowStepInstance.objects.get(
                proposal=self.proposal, call_step=panel_step
            ),
        )
        self.assertEqual(self.slot.status, StepContributionStatuses.PENDING)

    def spy(self):
        return mock.patch.object(
            workflow_service,
            "settle_evaluator_slots",
            wraps=workflow_service.settle_evaluator_slots,
        )

    @data(_delete_instance, _delete_queryset)
    def test_the_round_is_deleted_without_settling_its_slots(self, delete):
        with self.spy() as settle, self.captureOnCommitCallbacks(execute=True):
            delete(self.round)

        settle.assert_not_called()
        self.assertFalse(models.Round.objects.filter(pk=self.round.pk).exists())
        self.assertFalse(models.Proposal.objects.filter(pk=self.proposal.pk).exists())
        self.assertFalse(
            models.StepContribution.objects.filter(pk=self.slot.pk).exists()
        )
        self.role_on_round.refresh_from_db()
        self.assertFalse(self.role_on_round.is_active)

    def test_a_role_taken_away_still_settles_the_slot(self):
        with self.spy() as settle:
            self.role_on_round.revoke()

        settle.assert_called()
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.status, StepContributionStatuses.EXPIRED)


@ddt
class RoundWithPanelChairDeletionTest(RoundChairsBase):
    def setUp(self):
        super().setUp()
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.seat = models.CallPanelRoundChair.objects.create(
            panel=self.earth, round=self.first, chair=self.alice
        )

    def spy(self):
        return mock.patch.object(
            handlers,
            "end_evaluator_roles_no_longer_eligible",
            wraps=handlers.end_evaluator_roles_no_longer_eligible,
        )

    @data(_delete_instance, _delete_queryset)
    def test_the_chairs_evaluator_roles_are_left_to_the_deletion(self, delete):
        with self.spy() as end_roles, self.captureOnCommitCallbacks(execute=True):
            delete(self.first)

        end_roles.assert_not_called()
        self.assertFalse(models.Round.objects.filter(pk=self.first.pk).exists())
        self.assertFalse(
            models.CallPanelRoundChair.objects.filter(pk=self.seat.pk).exists()
        )
        # The other round and its proposals stay.
        self.assertTrue(
            models.Proposal.objects.filter(pk=self.earth_second.pk).exists()
        )

    def test_a_seat_cleared_by_itself_still_ends_them(self):
        with self.spy() as end_roles:
            self.seat.delete()

        end_roles.assert_called_once_with(self.call, [self.alice.pk])


@ddt
@override_config(DEACTIVATE_USER_IF_NO_ROLES=True)
class DeactivationOnScopeDeletionTest(test.APITestCase):
    """Whoever's only role goes with its scope is not locked out at once."""

    def assert_active(self, user, expected):
        user.refresh_from_db()
        self.assertEqual(user.is_active, expected)

    def test_an_applicant_deleting_their_only_draft_stays_active(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        proposal = factories.ProposalFactory()
        applicant = structure_factories.UserFactory()
        proposal.add_user(applicant, ProposalRole.MANAGER)
        self.client.force_authenticate(applicant)

        response = self.client.delete(factories.ProposalFactory.get_url(proposal))

        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, response.data
        )
        self.assertFalse(UserRole.objects.filter(user=applicant, is_active=True))
        self.assert_active(applicant, True)

    @data(*SCOPES)
    def test_the_holder_of_a_deleted_scopes_role_stays_active(self, name):
        factory, get_role = SCOPES[name]
        scope = factory()
        role = _grant(type(scope), scope.pk, get_role())

        scope.delete()

        role.refresh_from_db()
        self.assertFalse(role.is_active)
        self.assert_active(role.user, True)

    @data(*SCOPES)
    def test_the_periodic_sync_still_applies_the_policy(self, name):
        factory, get_role = SCOPES[name]
        scope = factory()
        role = _grant(type(scope), scope.pk, get_role())
        scope.delete()

        permission_tasks.sync_user_deactivation_status()

        self.assert_active(role.user, False)

    @data(*SCOPES)
    def test_a_role_taken_away_still_deactivates_at_once(self, name):
        factory, get_role = SCOPES[name]
        role = _grant(factory._meta.model, factory().pk, get_role())

        role.revoke()

        self.assert_active(role.user, False)


@ddt
class OrphanedRoleMigrationTest(test.APITestCase):
    def test_backfill_passes_over_a_role_on_a_deleted_call(self):
        call = factories.CallFactory()
        held = _grant(models.Call, call.pk, CallRole.REVIEWER)
        _grant(models.Call, call.pk + 1000, CallRole.REVIEWER)

        backfill.sync_call_reviewers(django_apps, None)

        entry = models.CallReviewerPool.objects.get()
        self.assertEqual(entry.call, call)
        self.assertEqual(entry.invited_user, held.user)

    @data(*SCOPES)
    def test_cleanup_ends_only_roles_whose_scope_is_gone(self, name):
        factory, get_role = SCOPES[name]
        scope = factory()
        held = _grant(type(scope), scope.pk, get_role())
        orphan = _grant(type(scope), scope.pk + 1000, get_role())

        cleanup.deactivate_orphaned_roles(django_apps, None)

        held.refresh_from_db()
        orphan.refresh_from_db()
        self.assertTrue(held.is_active)
        self.assertFalse(orphan.is_active)
        self.assertIsNotNone(orphan.expiration_time)
