"""A call's people and their positions (``protected-calls/{uuid}/people``):
role grants, panel chairs and members, evaluator roles and expert contracts,
read by those who run the call (CALL.VIEW_PEOPLE)."""

from pathlib import Path

import yaml
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CallRole,
    CustomerRole,
    ProposalRole,
    RoundRole,
)
from waldur_core.permissions.models import Role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import ProposalRoleEligibility
from waldur_mastermind.proposal.tests import factories


class CallPeopleTestBase(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.organisation = factories.CallManagingOrganisationFactory(
            customer=self.customer
        )
        self.call = factories.CallFactory(manager=self.organisation)
        self.round = factories.RoundFactory(call=self.call)
        self.organizer_role = Role.objects.get_system_role(
            "CUSTOMER.CALL_ORGANIZER",
            content_type=ContentType.objects.get_for_model(
                models.CallManagingOrganisation
            ),
        )
        # Mirrors permissions.yaml: call managers, call organisers and the
        # owners of the organisation running the call read its people.
        for role in (CallRole.MANAGER, self.organizer_role, CustomerRole.OWNER):
            role.add_permission(PermissionEnum.VIEW_CALL_PEOPLE)
            role.add_permission(PermissionEnum.LIST_CALLS)

        self.manager = self.user_with(self.call, CallRole.MANAGER)
        self.url = factories.CallFactory.get_protected_url(self.call, "people")

    def user_with(self, scope, role, **kwargs):
        user = structure_factories.UserFactory(**kwargs)
        scope.add_user(user, role)
        return user

    def evaluator_role(self, key="lead_rapporteur", name="Lead rapporteur"):
        return models.CallProposalRole.objects.create(
            call=self.call,
            key=key,
            name=name,
            eligible_from=ProposalRoleEligibility.ANY_USER,
            min_holders=0,
            max_holders=3,
        )

    def assign(self, role, user, proposal=None, **kwargs):
        return models.ProposalRoleAssignment.objects.create(
            proposal=proposal or factories.ProposalFactory(round=self.round),
            role=role,
            user=user,
            **kwargs,
        )

    def get(self, user, **params):
        self.client.force_authenticate(user)
        return self.client.get(self.url, {"page_size": 100, **params})

    def rows(self, user=None, **params):
        response = self.get(user or self.manager, **params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def positions(self, user=None, **params):
        return {
            (row["user_username"], row["kind"], row["scope_type"], row["position_name"])
            for row in self.rows(user, **params)
        }


class CallPeopleListTest(CallPeopleTestBase):
    def test_lists_every_kind_of_position_with_its_scope(self):
        self.user_with(self.call, CallRole.REVIEWER, username="reviewer")
        member = self.user_with(self.call, CallRole.PANEL_MEMBER, username="member")
        vice = self.user_with(self.call, CallRole.PANEL_MEMBER, username="vice")
        self.user_with(self.round, RoundRole.REVIEWER, username="round_reviewer")
        models.Call.objects.filter(pk=self.call.pk).update(
            panel_chair=member, panel_vice_chair=vice
        )
        round_chair = structure_factories.UserFactory(username="round_chair")
        models.Round.objects.filter(pk=self.round.pk).update(panel_chair=round_chair)
        panel = models.CallPanel.objects.create(
            call=self.call, name="Physics", chair=member
        )
        panel.members.add(member, vice)
        rapporteur = structure_factories.UserFactory(username="rapporteur")
        assignment = self.assign(self.evaluator_role(), rapporteur, is_lead=True)
        expert = structure_factories.UserFactory(username="expert")
        models.ExpertContract.objects.create(
            user=expert, call=self.call, round=self.round
        )

        self.assertEqual(
            self.positions(),
            {
                (self.manager.username, "call_role", "call", "CALL.MANAGER"),
                ("reviewer", "call_role", "call", "CALL.REVIEWER"),
                ("member", "call_role", "call", "CALL.PANEL_MEMBER"),
                ("vice", "call_role", "call", "CALL.PANEL_MEMBER"),
                ("round_reviewer", "call_role", "round", "ROUND.REVIEWER"),
                ("member", "panel_chair", "call", None),
                ("vice", "panel_vice_chair", "call", None),
                ("round_chair", "panel_chair", "round", None),
                ("member", "panel_chair", "panel", None),
                ("member", "panel_member", "panel", None),
                ("vice", "panel_member", "panel", None),
                ("rapporteur", "evaluator_role", "proposal", "Lead rapporteur"),
                ("expert", "expert_contract", "round", None),
            },
        )

        rows = self.rows()
        evaluator = next(row for row in rows if row["kind"] == "evaluator_role")
        self.assertEqual(evaluator["scope_uuid"], assignment.proposal.uuid.hex)
        self.assertEqual(evaluator["scope_slug"], assignment.proposal.slug)
        self.assertEqual(evaluator["position_uuid"], assignment.role.uuid.hex)
        self.assertTrue(evaluator["is_lead"])
        self.assertIsNotNone(evaluator["since"])
        contract = next(row for row in rows if row["kind"] == "expert_contract")
        self.assertIsNone(contract["contract_signed_on"])
        self.assertEqual(contract["scope_uuid"], self.round.uuid.hex)
        manager_row = next(
            row for row in rows if row["user_uuid"] == self.manager.uuid.hex
        )
        self.assertEqual(manager_row["user_email"], self.manager.email)
        self.assertEqual(manager_row["scope_name"], self.call.name)

    def test_paginated_with_a_count(self):
        for _ in range(3):
            self.user_with(self.call, CallRole.REVIEWER)
        self.client.force_authenticate(self.manager)
        response = self.client.get(self.url, {"page_size": 2})
        self.assertEqual(len(response.data), 2)
        self.assertEqual(response["X-Result-Count"], "4")
        response = self.client.head(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["X-Result-Count"], "4")

    def test_rows_are_ordered_by_kind(self):
        self.assign(self.evaluator_role(), structure_factories.UserFactory())
        kinds = [row["kind"] for row in self.rows()]
        self.assertEqual(kinds, ["call_role", "evaluator_role"])

    def test_inactive_grants_and_revoked_or_blocked_evaluator_roles_are_not_listed(
        self,
    ):
        former = self.user_with(self.call, CallRole.REVIEWER, username="former")
        self.call.remove_user(former, CallRole.REVIEWER)
        role = self.evaluator_role()
        revoked = structure_factories.UserFactory(username="revoked")
        self.assign(role, revoked, revoked_at=timezone.now())
        conflicted = structure_factories.UserFactory(username="conflicted")
        assignment = self.assign(role, conflicted)
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=conflicted),
            proposal=assignment.proposal,
        )
        applicant = structure_factories.UserFactory(username="applicant")
        proposal = factories.ProposalFactory(round=self.round)
        proposal.add_user(applicant, ProposalRole.MEMBER)
        self.assign(role, applicant, proposal=proposal)
        awaiting = structure_factories.UserFactory(username="awaiting")
        self.assign(role, awaiting, coi_confirmation_required=True)

        usernames = {row["user_username"] for row in self.rows()}
        self.assertEqual(usernames, {self.manager.username, "awaiting"})


class CallPeopleFilterTest(CallPeopleTestBase):
    def setUp(self):
        super().setUp()
        self.physics_chair = self.user_with(
            self.call, CallRole.PANEL_MEMBER, username="physics_chair"
        )
        self.biology_chair = self.user_with(
            self.call, CallRole.PANEL_MEMBER, username="biology_chair"
        )
        self.physics = models.CallPanel.objects.create(
            call=self.call, name="Physics", chair=self.physics_chair
        )
        self.physics.members.add(self.physics_chair)
        self.biology = models.CallPanel.objects.create(
            call=self.call, name="Biology", chair=self.biology_chair
        )
        self.biology.members.add(self.biology_chair)
        self.call_chair = structure_factories.UserFactory(username="call_chair")
        models.Call.objects.filter(pk=self.call.pk).update(panel_chair=self.call_chair)

        self.lead = self.evaluator_role()
        self.second = self.evaluator_role("second_rapporteur", "Second rapporteur")
        self.physics_proposal = factories.ProposalFactory(
            round=self.round, panel=self.physics
        )
        self.biology_proposal = factories.ProposalFactory(
            round=self.round, panel=self.biology
        )
        self.lead_holder = structure_factories.UserFactory(username="lead_holder")
        self.second_holder = structure_factories.UserFactory(username="second_holder")
        self.assign(self.lead, self.lead_holder, proposal=self.physics_proposal)
        self.assign(self.lead, self.lead_holder, proposal=self.biology_proposal)
        self.assign(self.second, self.second_holder, proposal=self.physics_proposal)

    def test_panel_chair_kind_lists_every_chair_of_the_call(self):
        self.assertEqual(
            self.positions(kind="panel_chair"),
            {
                ("call_chair", "panel_chair", "call", None),
                ("physics_chair", "panel_chair", "panel", None),
                ("biology_chair", "panel_chair", "panel", None),
            },
        )

    def test_kind_is_repeatable(self):
        kinds = {
            row["kind"] for row in self.rows(kind=["panel_chair", "evaluator_role"])
        }
        self.assertEqual(kinds, {"panel_chair", "evaluator_role"})

    def test_evaluator_role_lists_its_holders_with_their_proposals(self):
        rows = self.rows(evaluator_role_uuid=self.lead.uuid.hex)
        self.assertEqual(
            {(row["user_username"], row["scope_uuid"]) for row in rows},
            {
                ("lead_holder", self.physics_proposal.uuid.hex),
                ("lead_holder", self.biology_proposal.uuid.hex),
            },
        )

    def test_panel_lists_its_seats_and_the_evaluator_roles_on_its_proposals(self):
        self.assertEqual(
            {
                (row["user_username"], row["kind"], row["scope_uuid"])
                for row in self.rows(panel_uuid=self.physics.uuid.hex)
            },
            {
                ("physics_chair", "panel_chair", self.physics.uuid.hex),
                ("physics_chair", "panel_member", self.physics.uuid.hex),
                ("lead_holder", "evaluator_role", self.physics_proposal.uuid.hex),
                ("second_holder", "evaluator_role", self.physics_proposal.uuid.hex),
            },
        )

    def test_user_filters(self):
        self.assertEqual(
            {row["user_username"] for row in self.rows(search_string="HOLDER")},
            {"lead_holder", "second_holder"},
        )
        self.assertEqual(
            {row["kind"] for row in self.rows(user_uuid=self.physics_chair.uuid.hex)},
            {"call_role", "panel_chair", "panel_member"},
        )

    def test_panel_or_evaluator_role_of_another_call_is_refused(self):
        other_call = factories.CallFactory()
        other_panel = models.CallPanel.objects.create(call=other_call, name="Other")
        other_role = models.CallProposalRole.objects.create(
            call=other_call, key="other", name="Other"
        )
        for params in (
            {"panel_uuid": other_panel.uuid.hex},
            {"evaluator_role_uuid": other_role.uuid.hex},
            {"kind": "nonsense"},
        ):
            response = self.get(self.manager, **params)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class CallPeoplePermissionTest(CallPeopleTestBase):
    def test_permissions_yaml_grants_it_to_those_who_run_calls(self):
        path = Path(settings.BASE_DIR) / "docker/rootfs/etc/waldur/permissions.yaml"
        holders = {
            row["role"]
            for row in yaml.safe_load(path.read_text())
            if PermissionEnum.VIEW_CALL_PEOPLE.value in row["permissions"]
        }
        self.assertEqual(
            holders, {"CALL.MANAGER", "CUSTOMER.CALL_ORGANIZER", "CUSTOMER.OWNER"}
        )

    def test_those_who_run_the_call_read_the_list(self):
        organiser = self.user_with(self.organisation, self.organizer_role)
        owner = self.user_with(self.customer, CustomerRole.OWNER)
        staff = structure_factories.UserFactory(is_staff=True)
        support = structure_factories.UserFactory(is_support=True)
        for user in (self.manager, organiser, owner, staff, support):
            self.assertEqual(self.get(user).status_code, status.HTTP_200_OK, user)

    def test_owner_of_another_organisation_is_refused(self):
        other_customer = structure_factories.CustomerFactory()
        owner = self.user_with(other_customer, CustomerRole.OWNER)
        # Not seeing the call at all.
        self.assertEqual(self.get(owner).status_code, status.HTTP_404_NOT_FOUND)
        # Seeing it as one of its reviewers: their own organisation counts
        # for nothing here.
        self.call.add_user(owner, CallRole.REVIEWER)
        self.assertEqual(self.get(owner).status_code, status.HTTP_403_FORBIDDEN)

    def test_others_are_refused(self):
        reviewer = self.user_with(self.call, CallRole.REVIEWER)
        panel_member = self.user_with(self.call, CallRole.PANEL_MEMBER)
        panel_chair = self.user_with(self.call, CallRole.PANEL_MEMBER)
        models.CallPanel.objects.create(call=self.call, name="P", chair=panel_chair)
        for user in (reviewer, panel_member, panel_chair):
            self.assertEqual(
                self.get(user).status_code, status.HTTP_403_FORBIDDEN, user
            )

    def test_applicant_cannot_see_the_list(self):
        applicant = structure_factories.UserFactory()
        proposal = factories.ProposalFactory(round=self.round)
        proposal.add_user(applicant, ProposalRole.MANAGER)
        # The applicant team does not see the call's management side at all.
        self.assertEqual(self.get(applicant).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.get(structure_factories.UserFactory()).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_manager_on_an_applicant_team_sees_its_evaluators_too(self):
        role = self.evaluator_role()
        own = factories.ProposalFactory(round=self.round)
        own.add_user(self.manager, ProposalRole.MEMBER)
        self.assign(role, structure_factories.UserFactory(username="own_eval"), own)
        self.assign(role, structure_factories.UserFactory(username="other_eval"))

        def evaluators(user):
            return {
                row["user_username"] for row in self.rows(user, kind="evaluator_role")
            }

        self.assertEqual(evaluators(self.manager), {"own_eval", "other_eval"})


class CallPeopleQueryCountTest(CallPeopleTestBase):
    def add_people(self, count):
        role = self.evaluator_role(f"role_{count}", f"Role {count}")
        call_round = factories.RoundFactory(call=self.call)
        for _ in range(count):
            reviewer = self.user_with(self.call, CallRole.REVIEWER)
            self.user_with(call_round, RoundRole.PANEL_MEMBER)
            panel = models.CallPanel.objects.create(
                call=self.call, name="Panel", chair=reviewer
            )
            panel.members.add(reviewer)
            self.assign(
                role,
                structure_factories.UserFactory(),
                factories.ProposalFactory(round=call_round, panel=panel),
            )
            models.ExpertContract.objects.create(
                user=structure_factories.UserFactory(), call=self.call, round=call_round
            )
        models.Round.objects.filter(pk=call_round.pk).update(
            panel_chair=structure_factories.UserFactory()
        )

    def count_queries(self):
        self.client.force_authenticate(self.manager)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return len(queries)

    def test_a_page_runs_a_fixed_number_of_queries(self):
        self.add_people(1)
        few = self.count_queries()
        self.add_people(6)
        self.assertEqual(self.count_queries(), few)
