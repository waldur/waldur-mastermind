"""A grant can record why it was made.

The Peer Review Office grants a reviewer access to a call only once the
expert's contract is signed, and records that contract on the grant.
"""

import uuid

from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions import utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, GlobalRole, ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories, fixtures

REASON = "Contract EHPC-2026-123 signed on 2026-12-01"


class GrantReasonTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.staff = factories.UserFactory(is_staff=True)
        self.target = factories.UserFactory()
        self.client.force_authenticate(self.staff)

    def _url(self, action):
        return factories.ProjectFactory.get_url(self.project, action=action)

    def _grant(self, **extra):
        return self.client.post(
            self._url("add_user"),
            {"user": self.target.uuid.hex, "role": ProjectRole.ADMIN.name, **extra},
        )

    def _target_grant(self):
        return UserRole.objects.get(
            user=self.target, role=ProjectRole.ADMIN, is_active=True
        )

    def _listed_grant(self):
        response = self.client.get(
            self._url("list_users"), {"user": self.target.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        return response.data[0]

    def _granted_event(self):
        return Event.objects.filter(event_type=EventType.ROLE_GRANTED).latest("created")

    def _assert_no_event_tells(self, reason):
        # Event feeds reach people who may not see the reason, members of a
        # project or of a proposal's team among them.
        for event in Event.objects.all():
            self.assertNotIn(reason, event.message)
            self.assertNotIn(reason, str(event.context))

    def test_reason_is_stored_and_listed_but_not_logged(self):
        response = self._grant(reason=REASON)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        self.assertEqual(self._target_grant().grant_reason, REASON)
        self.assertEqual(self._listed_grant()["grant_reason"], REASON)

        self.assertEqual(
            self._granted_event().context["reason"], "Manual role assignment via API"
        )
        self._assert_no_event_tells(REASON)

    def test_without_reason_grant_reason_is_empty(self):
        response = self._grant()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        self.assertEqual(self._target_grant().grant_reason, "")
        self.assertEqual(self._listed_grant()["grant_reason"], "")
        # The event still says how the role was granted.
        self.assertEqual(
            self._granted_event().context["reason"], "Manual role assignment via API"
        )

    def test_blank_reason_is_accepted_and_stored_empty(self):
        response = self._grant(reason="")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self._target_grant().grant_reason, "")

    def test_overlong_reason_is_rejected(self):
        response = self._grant(reason="x" * 501)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", response.data)
        self.assertFalse(
            UserRole.objects.filter(user=self.target, role=ProjectRole.ADMIN).exists()
        )

    def test_updating_expiration_keeps_reason(self):
        self._grant(reason=REASON)
        response = self.client.post(
            self._url("update_user"),
            {
                "user": self.target.uuid.hex,
                "role": ProjectRole.ADMIN.name,
                "expiration_time": "2099-01-01",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        grant = self._target_grant()
        self.assertEqual(grant.expiration_time.year, 2099)
        self.assertEqual(grant.grant_reason, REASON)

    def test_add_user_util_stores_a_systems_reason(self):
        grant = utils.add_user(
            self.project, self.target, ProjectRole.ADMIN, reason="Matched rule X"
        )
        self.assertEqual(grant.grant_reason, "Matched rule X")
        self.assertEqual(self._granted_event().context["reason"], "Matched rule X")

    def test_add_user_util_keeps_grant_reason_out_of_the_event(self):
        grant = utils.add_user(
            self.project,
            self.target,
            ProjectRole.ADMIN,
            reason="Copied from another team.",
            grant_reason=REASON,
        )
        self.assertEqual(grant.grant_reason, REASON)
        self.assertEqual(
            self._granted_event().context["reason"], "Copied from another team."
        )
        self._assert_no_event_tells(REASON)

    def test_add_user_util_does_not_store_default_reason(self):
        grant = utils.add_user(self.project, self.target, ProjectRole.ADMIN)
        grant.refresh_from_db()
        self.assertEqual(grant.grant_reason, "")
        self.assertEqual(
            self._granted_event().context["reason"],
            "System-initiated role assignment",
        )

    def test_user_permissions_list_does_not_show_reason(self):
        # Its serializer is also every user's permissions in /api/users/,
        # which anyone who can see the user reads.
        self._grant(reason=REASON)
        response = self.client.get(
            "/api/user-permissions/", {"user": self.target.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("grant_reason", response.data[0])

    def _update(self, **extra):
        return self.client.post(
            self._url("update_user"),
            {
                "user": self.target.uuid.hex,
                "role": ProjectRole.ADMIN.name,
                "expiration_time": "2099-01-01",
                **extra,
            },
        )

    def test_updating_with_reason_replaces_it(self):
        self._grant(reason=REASON)
        renewed = "Contract EHPC-2027-045 signed on 2027-01-10"
        response = self._update(reason=renewed)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        grant = self._target_grant()
        self.assertEqual(grant.grant_reason, renewed)
        self.assertEqual(grant.expiration_time.year, 2099)
        self.assertTrue(
            Event.objects.filter(event_type=EventType.ROLE_UPDATED).exists()
        )
        self._assert_no_event_tells(renewed)

    def test_updating_with_blank_reason_keeps_it(self):
        self._grant(reason=REASON)
        response = self._update(reason="")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._target_grant().grant_reason, REASON)

    def _restore(self, grant, **extra):
        return self.client.post(
            f"/api/user-permissions/{grant.uuid.hex}/restore/", extra
        )

    def test_restoring_with_grant_reason_replaces_it(self):
        self._grant(reason=REASON)
        grant = self._target_grant()
        grant.revoke(self.staff, reason="Contract ended")
        renewed = "Contract EHPC-2027-045 signed on 2027-01-10"

        response = self._restore(grant, reason="Renewed", grant_reason=renewed)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        grant.refresh_from_db()
        self.assertTrue(grant.is_active)
        self.assertEqual(grant.grant_reason, renewed)
        self.assertEqual(self._granted_event().context["reason"], "Renewed")
        self._assert_no_event_tells(renewed)

    def test_restoring_with_reason_only_keeps_grant_reason(self):
        # Why it is restored is not what the grant rests on.
        self._grant(reason=REASON)
        grant = self._target_grant()
        grant.revoke(self.staff, reason="Contract ended")

        response = self._restore(grant, reason="Revoked by mistake")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        grant.refresh_from_db()
        self.assertEqual(grant.grant_reason, REASON)
        self.assertEqual(self._granted_event().context["reason"], "Revoked by mistake")

    def test_restoring_with_overlong_grant_reason_is_rejected(self):
        self._grant(reason=REASON)
        grant = self._target_grant()
        grant.revoke(self.staff, reason="Contract ended")
        response = self._restore(grant, grant_reason="x" * 501)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("grant_reason", response.data)

    def test_restoring_without_reason_keeps_it(self):
        self._grant(reason=REASON)
        grant = self._target_grant()
        grant.revoke(self.staff, reason="Contract ended")

        response = self._restore(grant)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        grant.refresh_from_db()
        self.assertEqual(grant.grant_reason, REASON)
        self.assertEqual(
            self._granted_event().context["reason"], "Manual role restore via API"
        )


class GrantReasonVisibilityTest(test.APITestCase):
    """A reason may name a private arrangement such as a contract: those who
    manage the team see every reason, other members only their own."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.target = factories.UserFactory()
        utils.add_user(
            self.project, self.target, ProjectRole.ADMIN, grant_reason=REASON
        )
        self.member = self.fixture.member
        UserRole.objects.filter(user=self.member, is_active=True).update(
            grant_reason="Own contract"
        )

    def _reasons(self, viewer):
        self.client.force_authenticate(viewer)
        response = self.client.get(
            factories.ProjectFactory.get_url(self.project, action="list_users")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {
            uuid.UUID(str(row["user_uuid"])).hex: row["grant_reason"]
            for row in response.data
        }

    def test_member_sees_only_own_reason(self):
        reasons = self._reasons(self.member)
        self.assertEqual(reasons[self.target.uuid.hex], "")
        self.assertEqual(reasons[self.member.uuid.hex], "Own contract")

    def test_project_manager_with_team_permission_sees_all(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        reasons = self._reasons(self.fixture.manager)
        self.assertEqual(reasons[self.target.uuid.hex], REASON)
        self.assertEqual(reasons[self.member.uuid.hex], "Own contract")

    def test_owner_with_team_permission_on_organization_sees_all(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.assertEqual(
            self._reasons(self.fixture.owner)[self.target.uuid.hex], REASON
        )

    def test_support_sees_all(self):
        reasons = self._reasons(self.fixture.global_support)
        self.assertEqual(reasons[self.target.uuid.hex], REASON)

    def test_member_does_not_read_reason_on_the_user(self):
        # A user's permissions in /api/users/ cover every scope, the
        # viewer's or not.
        self.client.force_authenticate(self.member)
        for url in (
            factories.UserFactory.get_url(self.target),
            factories.UserFactory.get_list_url(),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertNotIn(REASON, response.content.decode())

    def test_member_does_not_read_reason_in_the_project_events(self):
        granted = "Contract EHPC-2026-777"
        self.client.force_authenticate(factories.UserFactory(is_staff=True))
        response = self.client.post(
            factories.ProjectFactory.get_url(self.project, action="add_user"),
            {
                "user": factories.UserFactory().uuid.hex,
                "role": ProjectRole.ADMIN.name,
                "reason": granted,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        self.client.force_authenticate(self.member)
        response = self.client.get(
            "/api/events/",
            {"scope": factories.ProjectFactory.get_url(self.project)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data, "the member reads the project's events")
        self.assertNotIn(granted, response.content.decode())


class GlobalGrantReasonTest(test.APITestCase):
    def test_site_role_grant_stores_reason(self):
        staff = factories.UserFactory(is_staff=True)
        holder = factories.UserFactory()
        role = GlobalRole.get("GLOBAL.ORDER_DESK")
        self.client.force_authenticate(staff)
        response = self.client.post(
            reverse("global-user-role-list"),
            {"user": holder.uuid.hex, "role": role.uuid.hex, "reason": REASON},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["grant_reason"], REASON)
        self.assertEqual(
            UserRole.objects.get(user=holder, role=role).grant_reason, REASON
        )
