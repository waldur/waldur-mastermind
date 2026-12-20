"""Support's user list filtered by any role and the scope it is held on.

``role`` and ``role_scope_uuid`` on ``/api/users/`` match one grant together:
the role must be held on that scope, not merely each somewhere.
"""

import datetime

from django.db import connection
from django.test import utils as django_test
from django.utils import timezone
from rest_framework import status, test

from waldur_core.permissions.fixtures import (
    CallRole,
    CustomerRole,
    OfferingRole,
    ProjectRole,
    ProposalRole,
)
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.tests import factories as proposal_factories
from waldur_mastermind.proposal.tests import fixtures


class UserRoleFilterTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call_a = self.fixture.call
        self.call_b = proposal_factories.CallFactory(manager=self.fixture.manager)
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)
        self.url = structure_factories.UserFactory.get_list_url()

    def _usernames(self, **params):
        response = self.client.get(self.url, {"page_size": 100, **params})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["username"] for row in response.data}

    def _user(self, scope, role, **grant):
        user = structure_factories.UserFactory()
        scope.add_user(user, role)
        if grant:
            UserRole.objects.filter(user=user).update(**grant)
        return user

    def test_role_matches_holders_on_any_scope(self):
        manager_a = self._user(self.call_a, CallRole.MANAGER)
        manager_b = self._user(self.call_b, CallRole.MANAGER)
        reviewer = self._user(self.call_a, CallRole.REVIEWER)

        usernames = self._usernames(role=CallRole.MANAGER.uuid.hex)

        self.assertIn(manager_a.username, usernames)
        self.assertIn(manager_b.username, usernames)
        self.assertNotIn(reviewer.username, usernames)

    def test_role_and_scope_narrow_to_one_call(self):
        manager_a = self._user(self.call_a, CallRole.MANAGER)
        manager_b = self._user(self.call_b, CallRole.MANAGER)

        usernames = self._usernames(
            role=CallRole.MANAGER.uuid.hex, role_scope_uuid=self.call_a.uuid.hex
        )

        self.assertEqual(usernames, {manager_a.username})
        self.assertNotIn(manager_b.username, usernames)

    def test_role_and_scope_must_be_the_same_grant(self):
        # Reviews call B and manages call A: not a reviewer of call A.
        user = self._user(self.call_b, CallRole.REVIEWER)
        self.call_a.add_user(user, CallRole.MANAGER)
        reviewer_a = self._user(self.call_a, CallRole.REVIEWER)

        usernames = self._usernames(
            role=CallRole.REVIEWER.uuid.hex, role_scope_uuid=self.call_a.uuid.hex
        )

        self.assertIn(reviewer_a.username, usernames)
        self.assertNotIn(user.username, usernames)

    def test_several_roles_match_any_of_them(self):
        manager = self._user(self.call_a, CallRole.MANAGER)
        reviewer = self._user(self.call_a, CallRole.REVIEWER)
        member = self._user(self.call_a, CallRole.PANEL_MEMBER)

        response = self.client.get(
            self.url,
            {"role": [CallRole.MANAGER.uuid.hex, CallRole.REVIEWER.uuid.hex]},
        )

        usernames = {row["username"] for row in response.data}
        self.assertIn(manager.username, usernames)
        self.assertIn(reviewer.username, usernames)
        self.assertNotIn(member.username, usernames)

    def test_scope_alone_matches_any_role_on_it(self):
        manager = self._user(self.call_a, CallRole.MANAGER)
        reviewer = self._user(self.call_a, CallRole.REVIEWER)
        elsewhere = self._user(self.call_b, CallRole.MANAGER)
        owner = self._user(self.fixture.customer, CustomerRole.OWNER)

        usernames = self._usernames(role_scope_uuid=self.call_a.uuid.hex)

        self.assertIn(manager.username, usernames)
        self.assertIn(reviewer.username, usernames)
        self.assertNotIn(elsewhere.username, usernames)
        self.assertNotIn(owner.username, usernames)

    def test_scope_works_for_other_scope_types(self):
        owner = self._user(self.fixture.customer, CustomerRole.OWNER)
        proposal_manager = self._user(self.fixture.proposal, ProposalRole.MANAGER)

        self.assertIn(
            owner.username,
            self._usernames(
                role=CustomerRole.OWNER.uuid.hex,
                role_scope_uuid=self.fixture.customer.uuid.hex,
            ),
        )
        self.assertEqual(
            self._usernames(role_scope_uuid=self.fixture.proposal.uuid.hex),
            {proposal_manager.username}
            | set(
                UserRole.objects.filter(
                    object_id=self.fixture.proposal.id,
                    content_type__model="proposal",
                    is_active=True,
                ).values_list("user__username", flat=True)
            ),
        )

    def test_inactive_grants_are_not_matched(self):
        revoked = self._user(self.call_a, CallRole.MANAGER, is_active=False)

        self.assertNotIn(
            revoked.username, self._usernames(role=CallRole.MANAGER.uuid.hex)
        )
        self.assertNotIn(
            revoked.username,
            self._usernames(role_scope_uuid=self.call_a.uuid.hex),
        )

    def test_expired_grants_are_not_matched(self):
        expired = self._user(
            self.call_a,
            CallRole.MANAGER,
            expiration_time=timezone.now() - datetime.timedelta(minutes=1),
        )
        current = self._user(
            self.call_a,
            CallRole.MANAGER,
            expiration_time=timezone.now() + datetime.timedelta(days=1),
        )

        usernames = self._usernames(
            role=CallRole.MANAGER.uuid.hex, role_scope_uuid=self.call_a.uuid.hex
        )

        self.assertNotIn(expired.username, usernames)
        self.assertIn(current.username, usernames)

    def test_unknown_scope_matches_nobody(self):
        self._user(self.call_a, CallRole.MANAGER)

        self.assertEqual(self._usernames(role_scope_uuid="0" * 32), set())

    def test_scope_of_another_type_than_the_role_matches_nobody(self):
        self._user(self.call_a, CallRole.MANAGER)
        self._user(self.fixture.customer, CustomerRole.OWNER)

        self.assertEqual(
            self._usernames(
                role=CallRole.MANAGER.uuid.hex,
                role_scope_uuid=self.fixture.customer.uuid.hex,
            ),
            set(),
        )

    def test_legacy_role_name_filters_keep_working(self):
        owner = self._user(self.fixture.customer, CustomerRole.OWNER)
        project_admin = self._user(self.fixture.proposal_project, ProjectRole.ADMIN)
        reviewer = self._user(self.call_a, CallRole.REVIEWER)

        self.assertIn(
            owner.username,
            self._usernames(organization_roles=CustomerRole.OWNER.name),
        )
        self.assertIn(
            project_admin.username,
            self._usernames(project_roles=ProjectRole.ADMIN.name),
        )
        # Unchanged: neither checks the scope type of the role.
        self.assertIn(
            reviewer.username,
            self._usernames(project_roles=CallRole.REVIEWER.name),
        )

    def test_legacy_role_name_filters_skip_expired_grants(self):
        # A grant past its expiration time stays active until the periodic
        # deactivation task runs; neither filter should match it meanwhile.
        expired = {"expiration_time": timezone.now() - datetime.timedelta(minutes=1)}
        current = {"expiration_time": timezone.now() + datetime.timedelta(days=1)}
        expired_owner = self._user(self.fixture.customer, CustomerRole.OWNER, **expired)
        owner = self._user(self.fixture.customer, CustomerRole.OWNER, **current)
        expired_admin = self._user(
            self.fixture.proposal_project, ProjectRole.ADMIN, **expired
        )
        admin = self._user(self.fixture.proposal_project, ProjectRole.ADMIN, **current)

        owners = self._usernames(organization_roles=CustomerRole.OWNER.name)
        admins = self._usernames(project_roles=ProjectRole.ADMIN.name)

        self.assertIn(owner.username, owners)
        self.assertNotIn(expired_owner.username, owners)
        self.assertIn(admin.username, admins)
        self.assertNotIn(expired_admin.username, admins)

    def test_legacy_role_name_filters_list_a_user_once(self):
        user = self._user(self.fixture.customer, CustomerRole.OWNER)
        self.fixture.proposal_project.add_user(user, ProjectRole.ADMIN)
        other = structure_factories.CustomerFactory()
        other.add_user(user, CustomerRole.OWNER)

        other_project = structure_factories.ProjectFactory(customer=other)
        other_project.add_user(user, ProjectRole.ADMIN)

        for params in (
            {"organization_roles": CustomerRole.OWNER.name},
            {"project_roles": ProjectRole.ADMIN.name},
            {
                "organization_roles": CustomerRole.OWNER.name,
                "project_roles": ProjectRole.ADMIN.name,
            },
        ):
            response = self.client.get(self.url, {"page_size": 100, **params})
            usernames = [row["username"] for row in response.data]
            self.assertEqual(usernames.count(user.username), 1, params)


class UserListQueryCountTest(test.APITestCase):
    """A page of users costs one query per scope type on it, whatever the
    number of users or grants: a call's or proposal's organization is loaded
    with the scope, not once per grant."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)
        self.url = structure_factories.UserFactory.get_list_url()

    def _add_users(self, count):
        for _i in range(count):
            user = structure_factories.UserFactory()
            self.fixture.customer.add_user(user, CustomerRole.OWNER)
            self.fixture.proposal_project.add_user(user, ProjectRole.ADMIN)
            offering = marketplace_factories.OfferingFactory(
                customer=self.fixture.customer
            )
            offering.add_user(user, OfferingRole.MANAGER)
            for _j in range(2):
                call = proposal_factories.CallFactory(manager=self.fixture.manager)
                call.add_user(user, CallRole.MANAGER)
                round_ = proposal_factories.RoundFactory(call=call)
                proposal = proposal_factories.ProposalFactory(round=round_)
                proposal.add_user(user, ProposalRole.MEMBER)

    def _get(self, **params):
        response = self.client.get(self.url, {"page_size": 50, **params})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_query_count_does_not_grow_with_users_or_grants(self):
        self._add_users(1)
        self._get()  # warm ContentType and permission caches

        with django_test.CaptureQueriesContext(connection) as baseline:
            response = self._get()
        scope_types = {
            p["scope_type"] for row in response.data for p in row["permissions"]
        }
        self.assertTrue(
            {"customer", "project", "offering", "call", "proposal"} <= scope_types
        )

        self._add_users(4)

        with self.assertNumQueries(len(baseline)):
            self._get()

    def test_role_and_scope_filters_add_no_queries_per_user(self):
        self._add_users(1)
        params = {
            "role": CallRole.MANAGER.uuid.hex,
            "role_scope_uuid": self.fixture.call.uuid.hex,
        }
        self.fixture.call.add_user(structure_factories.UserFactory(), CallRole.MANAGER)
        self._get(**params)

        with django_test.CaptureQueriesContext(connection) as baseline:
            self._get(**params)

        for _i in range(4):
            self.fixture.call.add_user(
                structure_factories.UserFactory(), CallRole.MANAGER
            )

        with self.assertNumQueries(len(baseline)):
            response = self._get(**params)
        self.assertEqual(len(response.data), 5)

    def test_call_and_proposal_grants_carry_their_organization(self):
        self._add_users(1)
        response = self._get(role=CallRole.MANAGER.uuid.hex)

        grants = [
            p
            for row in response.data
            for p in row["permissions"]
            if p["scope_type"] in ("call", "proposal")
        ]
        self.assertTrue(grants)
        for grant in grants:
            self.assertEqual(grant["customer_uuid"], self.fixture.customer.uuid.hex)
