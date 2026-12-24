"""The federated access sync against keystoneclient itself.

The other federated access tests mock keystoneclient, so they cannot tell
whether its calls match the Keystone API, or whether Keystone's responses
parse into what the sync expects; a missing include_names went unnoticed that
way. These run the real client over HTTP faked with responses, with bodies
shaped like Keystone's, and fail on any request the sync makes that is not
listed here.
"""

import uuid
from typing import Any, cast
from unittest import mock

import responses
from django.test import TestCase
from keystoneauth1 import session as ks_session
from keystoneauth1 import token_endpoint
from keystoneclient.v3 import client as keystone_client
from responses import matchers

from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_openstack.backend import OpenStackBackend

from .. import fixtures

KEYSTONE = "http://keystone.test/v3"
DOMAIN_ID = "endusers-id"
ROLES = {"member": "member-role-id", "manager": "manager-role-id"}


class FederatedAccessKeystoneContractTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.service_settings = self.fixture.settings
        self.service_settings.options = {"federated_user_domain": "endusers"}
        self.service_settings.save()
        self.backend = OpenStackBackend(settings=self.service_settings)

        keystone = keystone_client.Client(
            session=ks_session.Session(
                auth=token_endpoint.Token(KEYSTONE, "admin-token")
            )
        )
        for target, kwargs in (
            (
                "waldur_openstack.backend.get_keystone_client",
                {"return_value": keystone},
            ),
            (
                "waldur_openstack.backend.OpenStackBackend.admin_session",
                {"new_callable": mock.PropertyMock},
            ),
            ("waldur_core.core.tasks.BackendMethodTask.delay", {}),
        ):
            patcher = mock.patch(target, **cast(dict[str, Any], kwargs))
            patcher.start()
            self.addCleanup(patcher.stop)

        self.responses = responses.RequestsMock(assert_all_requests_are_fired=True)
        self.responses.start()
        self.addCleanup(self.responses.reset)
        self.addCleanup(self.responses.stop)

    def add_member(self, role):
        user = structure_factories.UserFactory(username=str(uuid.uuid4()))
        self.tenant.project.add_user(user, role)
        return user

    def expect_get(self, path, body, params=None, status=200):
        self.responses.add(
            responses.GET,
            f"{KEYSTONE}{path}",
            json=body,
            status=status,
            match=[matchers.query_param_matcher(params or {})],
        )

    def expect_context(self):
        self.expect_get(
            "/domains",
            {"domains": [{"id": DOMAIN_ID, "name": "endusers"}], "links": {}},
            {"name": "endusers"},
        )
        for name, role_id in ROLES.items():
            self.expect_get(
                "/roles",
                {"roles": [{"id": role_id, "name": name}], "links": {}},
                {"name": name},
            )

    def expect_assignments(self, role_name, user_ids, user_id=None):
        # As Keystone lists them without include_names: IDs only.
        params = {
            "scope.project.id": self.tenant.backend_id,
            "role.id": ROLES[role_name],
        }
        if user_id:
            params["user.id"] = user_id
        self.expect_get(
            "/role_assignments",
            {
                "role_assignments": [
                    {
                        "user": {"id": keystone_user_id},
                        "role": {"id": ROLES[role_name]},
                        "scope": {"project": {"id": self.tenant.backend_id}},
                        "links": {"assignment": f"{KEYSTONE}/assignment"},
                    }
                    for keystone_user_id in user_ids
                ],
                "links": {},
            },
            params,
        )

    def expect_user(self, keystone_user_id, name="user", status=200):
        body = {
            "user": {
                "id": keystone_user_id,
                "name": name,
                "domain_id": DOMAIN_ID,
                "enabled": True,
            }
        }
        if status == 404:
            body = {"error": {"code": 404, "message": "Could not find user."}}
        self.expect_get(f"/users/{keystone_user_id}", body, status=status)

    def expect_role_change(self, method, keystone_user_id, role_name):
        self.responses.add(
            method,
            f"{KEYSTONE}/projects/{self.tenant.backend_id}/users/"
            f"{keystone_user_id}/roles/{ROLES[role_name]}",
            status=204,
        )

    def test_tenant_sync_grants_new_and_revokes_former_members(self):
        member = self.add_member(ProjectRole.MEMBER)
        member_id = uuid.UUID(member.username).hex
        self.expect_context()
        self.expect_assignments("manager", [])
        self.expect_assignments("member", ["former-member-id", "deleted-user-id"])
        self.expect_user("former-member-id")
        self.expect_user("deleted-user-id", status=404)
        self.expect_user(member_id)
        self.expect_role_change(responses.PUT, member_id, "member")
        self.expect_role_change(responses.DELETE, "former-member-id", "member")
        self.expect_role_change(responses.DELETE, "deleted-user-id", "member")

        self.backend.sync_federated_tenant_access(self.tenant)

    def test_admin_gets_manager_besides_member(self):
        admin = self.add_member(ProjectRole.ADMIN)
        admin_id = uuid.UUID(admin.username).hex
        self.expect_context()
        self.expect_user(admin_id)
        self.expect_assignments("manager", [], user_id=admin_id)
        self.expect_assignments("member", [admin_id], user_id=admin_id)
        self.expect_user(admin_id)
        self.expect_role_change(responses.PUT, admin_id, "manager")

        self.backend.sync_federated_user_access(self.tenant, admin.uuid.hex)

    def test_shadow_user_is_found_by_federated_identity(self):
        self.service_settings.options = {
            "federated_user_domain": "endusers",
            "federated_user_match": "federation",
            "federated_idp_id": "keycloak",
        }
        self.service_settings.save()
        member = self.add_member(ProjectRole.MEMBER)
        self.expect_context()
        self.expect_get(
            "/users",
            {
                "users": [
                    {
                        "id": "shadow-user-id",
                        "name": "alice",
                        "domain_id": DOMAIN_ID,
                        "enabled": True,
                    }
                ],
                "links": {},
            },
            {
                "idp_id": "keycloak",
                "protocol_id": "openid",
                "unique_id": member.username,
            },
        )
        self.expect_assignments("manager", [], user_id="shadow-user-id")
        self.expect_assignments("member", [], user_id="shadow-user-id")
        self.expect_role_change(responses.PUT, "shadow-user-id", "member")

        self.backend.sync_federated_user_access(self.tenant, member.uuid.hex)
