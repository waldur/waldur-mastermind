"""A domain panel's chair named round by round (waldur/waldur-mastermind#1718).

The JU appoints different chairs for different cut-offs of the same call: on
a call whose team is per round, a panel's chair chairs it for one round only,
and another person may chair the same panel in the next.
"""

import datetime
import importlib
import json
import os
import tempfile
from io import StringIO

from django.apps import apps
from django.core.management import call_command
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CallRole, RoundRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.tests.factories import rename_role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_people,
    call_positions,
    call_team,
    models,
    panels,
    proposal_roles,
)
from waldur_mastermind.proposal.enums import (
    PanelReads,
    ProposalRoleEligibility,
    ProposalStates,
    TeamScopes,
)
from waldur_mastermind.proposal.tests.test_workflow_checks import (
    decision,
    document,
    found,
    role,
    step,
)

from . import factories

SIGNED = datetime.date(2026, 12, 1)

migration = importlib.import_module(
    "waldur_mastermind.proposal.migrations.0156_callpanelroundchair"
)


class RoundChairsBase(test.APITestCase):
    """A per-round call keeping its panels to their own proposals, with two
    rounds, an Earth and a Physics panel, and a proposal of each panel in
    each round."""

    def setUp(self):
        for permission in (
            PermissionEnum.UPDATE_CALL,
            PermissionEnum.LIST_CALLS,
            PermissionEnum.LIST_ROUNDS,
            PermissionEnum.CREATE_CALL_PERMISSION,
            PermissionEnum.UPDATE_CALL_PERMISSION,
            PermissionEnum.DELETE_CALL_PERMISSION,
        ):
            CallRole.MANAGER.add_permission(permission)
        self.call = factories.CallFactory(
            team_scope=TeamScopes.ROUND, panel_reads=PanelReads.OWN_PANEL
        )
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.first = factories.RoundFactory(call=self.call)
        self.second = factories.RoundFactory(call=self.call)
        self.earth = models.CallPanel.objects.create(
            call=self.call, key="earth", name="Earth"
        )
        self.physics = models.CallPanel.objects.create(
            call=self.call, key="physics", name="Physics"
        )
        self.earth_first = self.proposal(self.first, self.earth)
        self.earth_second = self.proposal(self.second, self.earth)
        self.physics_first = self.proposal(self.first, self.physics)
        self.alice = structure_factories.UserFactory()
        self.bob = structure_factories.UserFactory()
        self.earth.members.set([self.alice, self.bob])
        self.chair_role = models.CallProposalRole.objects.create(
            call=self.call,
            key="domain_panel_chair",
            name="Domain Panel Chair",
            eligible_from=ProposalRoleEligibility.PANEL_CHAIR,
            min_holders=1,
            max_holders=1,
        )

    def proposal(self, call_round, panel):
        return factories.ProposalFactory(
            round=call_round, state=ProposalStates.SUBMITTED, panel=panel
        )

    def set_chair(self, call_round, panel, user, by=None):
        self.client.force_authenticate(by or self.manager)
        return self.client.post(
            factories.RoundFactory.get_own_url(call_round, "set_domain_panel_chair"),
            {"panel": panel.uuid.hex, "chair": user.uuid.hex if user else None},
            format="json",
        )

    def list_uuids(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ProposalFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def eligible_chair(self, proposal):
        return list(panels.eligible_users(self.chair_role, proposal))


class AppointTest(RoundChairsBase):
    def test_a_chair_appointed_for_one_round_chairs_it_alone(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [
                (row["round_uuid"], row["chair_uuid"])
                for row in response.data["round_chairs"]
            ],
            [(self.first.uuid.hex, self.alice.uuid.hex)],
        )
        self.assertEqual(self.eligible_chair(self.earth_first), [self.alice])
        self.assertEqual(self.eligible_chair(self.earth_second), [])
        self.assertIsNone(panels.chair_of_panel(self.earth))
        # Reads only the round's proposals of their domain.
        self.assertEqual(self.list_uuids(self.alice), {self.earth_first.uuid.hex})

    def test_the_seat_does_not_follow_the_chair_into_another_round(self):
        # Alice chairs Earth in the first round and sits on the second's
        # panel as a member of Earth only: no chair seat there.
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.second.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(self.eligible_chair(self.earth_second), [])
        self.assertIsNone(panels.chair_of(self.earth_second))

    def test_another_person_chairs_the_same_panel_in_another_round(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.second.add_user(self.bob, RoundRole.PANEL_MEMBER)
        self.assertEqual(
            self.set_chair(self.first, self.earth, self.alice).status_code,
            status.HTTP_200_OK,
        )
        response = self.set_chair(self.second, self.earth, self.bob)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.eligible_chair(self.earth_first), [self.alice])
        self.assertEqual(self.eligible_chair(self.earth_second), [self.bob])
        self.assertEqual(self.list_uuids(self.alice), {self.earth_first.uuid.hex})
        self.assertEqual(self.list_uuids(self.bob), {self.earth_second.uuid.hex})

    def test_null_empties_the_seat(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.set_chair(self.first, self.earth, self.alice)
        response = self.set_chair(self.first, self.earth, None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["round_chairs"], [])

    def test_a_chair_must_hold_the_panel_member_role_on_the_round(self):
        self.second.add_user(self.alice, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_a_chair_must_sit_on_the_panel(self):
        outsider = structure_factories.UserFactory()
        self.first.add_user(outsider, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, outsider)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_chair_must_hold_the_rounds_panel_role(self):
        rename_role(RoundRole.PANEL_MEMBER, "Cut-off expert")
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["chair"],
            "The chair must hold the Cut-off expert role on this round.",
        )

    def test_a_panel_of_another_call_is_refused(self):
        other = models.CallPanel.objects.create(
            call=factories.CallFactory(team_scope=TeamScopes.ROUND),
            key="other",
            name="Other",
        )
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        other.members.add(self.alice)
        response = self.set_chair(self.first, other, self.alice)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_an_unknown_user_is_refused_as_one_off_the_panel(self):
        response = self.set_chair(
            self.first, self.earth, structure_factories.UserFactory.build()
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.data["chair"][0]),
            "The chair must be one of the panel's members.",
        )

    def test_a_manager_of_another_call_may_not_appoint(self):
        other_manager = structure_factories.UserFactory()
        factories.CallFactory().add_user(other_manager, CallRole.MANAGER)
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.alice, by=other_manager)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_the_workflow_check_counts_a_panel_chaired_in_every_round(self):
        data = document(
            [step("administrative_check"), decision()],
            [role("chair", eligible_from="panel:chair", max_holders=1)],
        )
        data["panels"] = [{"key": "earth", "name": "Earth"}]

        def earth_unchaired():
            return any(
                "'Earth'" in finding["message"]
                for finding in found(data, "panel_without_chair", call=self.call)
            )

        self.assertTrue(earth_unchaired())
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.second.add_user(self.bob, RoundRole.PANEL_MEMBER)
        self.set_chair(self.first, self.earth, self.alice)
        self.assertTrue(earth_unchaired())
        self.set_chair(self.second, self.earth, self.bob)
        self.assertFalse(earth_unchaired())

    def test_a_panel_member_may_not_appoint(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.alice, by=self.alice)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_the_panels_own_chair_is_refused_on_a_per_round_call(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(self.call, "panels")
            + f"{self.earth.uuid.hex}/",
            {"chair": self.alice.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_call_wide_team_sets_its_chair_on_the_panel(self):
        self.call.team_scope = TeamScopes.CALL
        self.call.save()
        self.call.add_user(self.alice, CallRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_chair_is_listed_among_the_calls_people_and_positions(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.set_chair(self.first, self.earth, self.alice)
        rows = [
            row
            for row in call_people.people(
                self.call, kinds=[call_people.PersonKind.PANEL_CHAIR]
            )
            if row["scope_type"] == call_people.PositionScope.PANEL
        ]
        self.assertEqual(
            [(row["user"], row["position_name"]) for row in rows],
            [(self.alice, self.first.name)],
        )
        self.assertIn(
            call_positions.CallPosition.PANEL_CHAIR,
            call_positions.positions_of(self.alice),
        )


class SeatEndsTest(RoundChairsBase):
    def setUp(self):
        super().setUp()
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.set_chair(self.first, self.earth, self.alice)

    def test_revoking_the_round_role_empties_the_seat(self):
        UserRole.objects.get(user=self.alice, is_active=True).revoke()
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_a_lapsed_call_grant_empties_the_seats_it_held(self):
        # A call grant left over on a per-round call still counts for every
        # round; once it goes, so do the seats it held.
        self.first.add_user(self.bob, RoundRole.PANEL_MEMBER)
        self.call.add_user(self.bob, CallRole.PANEL_MEMBER)
        models.CallPanelRoundChair.objects.create(
            panel=self.earth, round=self.second, chair=self.bob
        )
        UserRole.objects.get(
            user=self.bob, is_active=True, role__name=RoleEnum.CALL_PANEL_MEMBER
        ).revoke()
        self.assertFalse(
            models.CallPanelRoundChair.objects.filter(chair=self.bob).exists()
        )

    def test_leaving_the_panel_empties_the_seat(self):
        self.earth.members.remove(self.alice)
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_a_chair_replaced_loses_the_role_held_as_chair(self):
        assignment = proposal_roles.assign(
            self.earth_first, self.chair_role, self.alice, assigned_by=self.manager
        )
        self.first.add_user(self.bob, RoundRole.PANEL_MEMBER)
        response = self.set_chair(self.first, self.earth, self.bob)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        assignment.refresh_from_db()
        self.assertIsNotNone(assignment.revoked_at)
        self.assertEqual(self.eligible_chair(self.earth_first), [self.bob])


class ExpertContractTest(RoundChairsBase):
    def setUp(self):
        super().setUp()
        # Granted before the call required contracts: kept, but opens nothing.
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.call.requires_expert_contract = True
        self.call.save()

    def test_a_chair_without_a_contract_for_the_round_is_refused(self):
        models.ExpertContract.objects.create(
            user=self.alice, call=self.call, round=self.second, signed_on=SIGNED
        )
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("chair", response.data)

    def test_copying_a_team_seats_no_chair_without_a_contract(self):
        models.ExpertContract.objects.create(
            user=self.alice, call=self.call, round=self.first, signed_on=SIGNED
        )
        self.set_chair(self.first, self.earth, self.alice)
        # Alice holds the second round's role from before contracts were
        # required, and no contract for it.
        self.second.add_user(self.alice, RoundRole.PANEL_MEMBER)
        call_team._copy_panel_chairs(self.first, self.second)
        self.assertFalse(
            models.CallPanelRoundChair.objects.filter(round=self.second).exists()
        )

    def test_a_chair_with_a_contract_for_the_round_is_seated(self):
        models.ExpertContract.objects.create(
            user=self.alice, call=self.call, round=self.first, signed_on=SIGNED
        )
        response = self.set_chair(self.first, self.earth, self.alice)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.list_uuids(self.alice), {self.earth_first.uuid.hex})


class TeamScopeTest(RoundChairsBase):
    def setUp(self):
        super().setUp()
        self.call.team_scope = TeamScopes.CALL
        self.call.save()
        self.call.add_user(self.alice, CallRole.PANEL_MEMBER)
        self.earth.chair = self.alice
        self.earth.save()

    def test_to_per_round_the_chair_chairs_the_named_rounds(self):
        call_team.set_team_scope(
            self.call, TeamScopes.ROUND, self.manager, rounds=[self.first]
        )
        self.earth.refresh_from_db()
        self.assertIsNone(self.earth.chair)
        self.assertEqual(
            list(models.CallPanelRoundChair.objects.values_list("round", "chair")),
            [(self.first.pk, self.alice.pk)],
        )
        self.assertEqual(self.eligible_chair(self.earth_first), [self.alice])
        self.assertEqual(self.eligible_chair(self.earth_second), [])

    def test_back_to_the_call_the_first_rounds_chair_chairs_every_round(self):
        call_team.set_team_scope(
            self.call, TeamScopes.ROUND, self.manager, rounds=[self.first]
        )
        call_team.set_team_scope(self.call, TeamScopes.CALL, self.manager)
        self.earth.refresh_from_db()
        self.assertEqual(self.earth.chair, self.alice)
        self.assertFalse(models.CallPanelRoundChair.objects.exists())

    def test_copying_a_rounds_team_copies_its_chairs(self):
        call_team.set_team_scope(
            self.call, TeamScopes.ROUND, self.manager, rounds=[self.first]
        )
        self.first = models.Round.objects.get(pk=self.first.pk)
        self.second = models.Round.objects.get(pk=self.second.pk)
        _, skipped = call_team.copy_team(self.first, self.second, self.manager)
        self.assertEqual(skipped, [], skipped)
        self.assertTrue(
            call_team.holds(self.alice, self.second, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertEqual(self.eligible_chair(self.earth_second), [self.alice])


class MigrationTest(RoundChairsBase):
    def test_a_per_round_calls_chair_chairs_every_current_round(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.second.add_user(self.alice, RoundRole.PANEL_MEMBER)
        models.CallPanel.objects.filter(pk=self.earth.pk).update(chair=self.alice)
        call_wide = factories.CallFactory(team_scope=TeamScopes.CALL)
        kept = models.CallPanel.objects.create(
            call=call_wide, key="kept", name="Kept", chair=self.bob
        )
        reads_before = self.list_uuids(self.alice)

        migration.chair_every_round(apps, None)

        self.earth.refresh_from_db()
        self.assertIsNone(self.earth.chair)
        self.assertEqual(
            set(
                models.CallPanelRoundChair.objects.values_list(
                    "panel", "round", "chair"
                )
            ),
            {
                (self.earth.pk, self.first.pk, self.alice.pk),
                (self.earth.pk, self.second.pk, self.alice.pk),
            },
        )
        # A call whose team is the call's keeps its chair on the panel.
        kept.refresh_from_db()
        self.assertEqual(kept.chair, self.bob)
        # Access does not change on upgrade.
        self.assertEqual(self.list_uuids(self.alice), reads_before)
        self.assertEqual(self.eligible_chair(self.earth_first), [self.alice])
        self.assertEqual(self.eligible_chair(self.earth_second), [self.alice])

    def test_no_seat_in_a_round_the_chair_holds_no_role_for(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        models.CallPanel.objects.filter(pk=self.earth.pk).update(chair=self.alice)
        migration.chair_every_round(apps, None)
        self.assertEqual(
            list(models.CallPanelRoundChair.objects.values_list("round", flat=True)),
            [self.first.pk],
        )
        # A role granted there later does not make them its chair.
        self.second.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.assertEqual(self.eligible_chair(self.earth_second), [])


class ImportTest(RoundChairsBase):
    def import_panels(self, entries):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "structure.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"call_panels": entries}, f)
            call_command("import_structure", "-i", path, stdout=StringIO())

    def entry(self, round_chairs):
        return {
            "call_uuid": self.call.uuid.hex,
            "key": "earth",
            "member_uuids": [self.alice.uuid.hex, self.bob.uuid.hex],
            "chair_uuid": None,
            "round_chairs": round_chairs,
        }

    def test_importing_the_same_seats_again_keeps_the_chairs_roles(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.first.add_user(self.bob, RoundRole.PANEL_MEMBER)
        seats = [{"round_uuid": self.first.uuid.hex, "chair_uuid": self.alice.uuid.hex}]
        self.import_panels([self.entry(seats)])
        assignment = proposal_roles.assign(
            self.earth_first, self.chair_role, self.alice, assigned_by=self.manager
        )
        self.import_panels([self.entry(seats)])
        assignment.refresh_from_db()
        self.assertIsNone(assignment.revoked_at)
        self.assertEqual(self.eligible_chair(self.earth_first), [self.alice])

    def test_a_seat_left_out_of_the_file_goes(self):
        self.first.add_user(self.alice, RoundRole.PANEL_MEMBER)
        self.import_panels(
            [
                self.entry(
                    [
                        {
                            "round_uuid": self.first.uuid.hex,
                            "chair_uuid": self.alice.uuid.hex,
                        }
                    ]
                )
            ]
        )
        self.import_panels([self.entry([])])
        self.assertFalse(models.CallPanelRoundChair.objects.exists())
