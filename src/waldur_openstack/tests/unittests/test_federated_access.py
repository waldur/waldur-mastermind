import uuid
from typing import Any
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from keystoneclient import exceptions as keystone_exceptions

from waldur_core.core import events as domain_events
from waldur_core.core import identity_events
from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.logging.enums import EVENT_GROUP_MAPPING, EventGroup, EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests import factories as permissions_factories
from waldur_core.structure.models import Project
from waldur_core.structure.tests import factories as structure_factories
from waldur_openstack import executors, handlers, tasks
from waldur_openstack.exceptions import OpenStackBackendError
from waldur_openstack.serializers import OpenStackServiceSerializer

from .. import factories, fixtures
from .test_backend import BaseBackendTestCase

FEDERATED_OPTIONS = {"federated_user_domain": "endusers"}
DOMAIN_ID = "endusers-id"


def federated_user():
    return structure_factories.UserFactory(username=str(uuid.uuid4()))


def sync_calls(mocked_delay):
    return [
        c
        for c in mocked_delay.call_args_list
        if len(c.args) > 1 and str(c.args[1]).startswith("sync_federated_")
    ]


@mock.patch("waldur_core.core.tasks.BackendMethodTask.delay")
class FederatedAccessHandlerTest(TestCase):
    def setUp(self):
        self.tenant = factories.TenantFactory(
            service_settings=factories.SettingsFactory(options=FEDERATED_OPTIONS)
        )
        self.user = federated_user()

    def test_project_role_grant_is_synced_after_commit(self, mocked_delay):
        # The suite runs on_commit callbacks inline; collect them instead, so
        # the test shows the sync waits for the commit and sees the new role.
        callbacks = []
        with mock.patch.object(transaction, "on_commit", side_effect=callbacks.append):
            self.tenant.project.add_user(self.user, ProjectRole.MEMBER)

        self.assertEqual(sync_calls(mocked_delay), [])

        for callback in callbacks:
            callback()

        self.assertEqual(
            sync_calls(mocked_delay),
            [
                mock.call(
                    core_utils.serialize_instance(self.tenant),
                    "sync_federated_user_access",
                    self.user.uuid.hex,
                )
            ],
        )

    def test_project_role_revoke_is_synced(self, mocked_delay):
        permission = self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        mocked_delay.reset_mock()

        permission.revoke()

        self.assertEqual(len(sync_calls(mocked_delay)), 1)

    def test_customer_role_does_not_grant_access(self, mocked_delay):
        self.tenant.project.customer.add_user(self.user, CustomerRole.OWNER)

        self.assertEqual(sync_calls(mocked_delay), [])

    def test_nothing_is_synced_when_feature_is_disabled(self, mocked_delay):
        self.tenant.service_settings.options = {}
        self.tenant.service_settings.save()

        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)

        self.assertEqual(sync_calls(mocked_delay), [])

    def test_tenant_without_backend_id_is_skipped(self, mocked_delay):
        self.tenant.backend_id = ""
        self.tenant.save()

        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)

        self.assertEqual(sync_calls(mocked_delay), [])

    def test_tenant_moved_to_another_project_is_reconciled(self, mocked_delay):
        new_project = structure_factories.ProjectFactory(
            customer=self.tenant.project.customer
        )
        self.tenant.project = new_project

        self.tenant.save(update_fields=["project"])

        self.assertEqual(
            sync_calls(mocked_delay),
            [
                mock.call(
                    core_utils.serialize_instance(self.tenant),
                    "sync_federated_tenant_access",
                )
            ],
        )

    def test_other_tenant_updates_are_not_reconciled(self, mocked_delay):
        self.tenant.name = "renamed"

        self.tenant.save(update_fields=["name"])
        self.tenant.save()

        self.assertEqual(sync_calls(mocked_delay), [])

    def reconcile_call(self, previous_options):
        return mock.call(
            core_utils.serialize_instance(self.tenant),
            "reconcile_federated_tenant_access",
            previous_options,
        )

    def change_options(self, **options):
        settings = self.tenant.service_settings
        settings.options = {**settings.options, **options}
        settings.save(update_fields=["options"])

    def test_disabling_reconciles_tenants_with_previous_options(self, mocked_delay):
        self.change_options(federated_user_domain="")

        self.assertEqual(sync_calls(mocked_delay), [])
        self.assertEqual(
            mocked_delay.call_args_list, [self.reconcile_call(FEDERATED_OPTIONS)]
        )

    def test_enabling_reconciles_tenants_at_once(self, mocked_delay):
        settings = self.tenant.service_settings
        settings.options = {}
        settings.save()
        mocked_delay.reset_mock()

        self.change_options(federated_user_domain="endusers")

        self.assertEqual(mocked_delay.call_args_list, [self.reconcile_call({})])

    def test_renaming_a_role_reconciles_tenants(self, mocked_delay):
        self.change_options(federated_admin_role="member")

        self.assertEqual(
            mocked_delay.call_args_list, [self.reconcile_call(FEDERATED_OPTIONS)]
        )

    def test_other_option_changes_do_not_reconcile(self, mocked_delay):
        self.change_options(console_type="spice")

        self.assertEqual(mocked_delay.call_args_list, [])

    def test_option_changes_without_the_feature_do_not_reconcile(self, mocked_delay):
        settings = self.tenant.service_settings
        settings.options = {}
        settings.save()
        mocked_delay.reset_mock()

        self.change_options(federated_member_role="reader")

        self.assertEqual(mocked_delay.call_args_list, [])

    def user_sync_call(self):
        return mock.call(
            core_utils.serialize_instance(self.tenant),
            "sync_federated_user_access",
            self.user.uuid.hex,
        )

    def test_deactivated_user_tenants_are_synced(self, mocked_delay):
        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        mocked_delay.reset_mock()

        self.user.is_active = False
        self.user.save()

        self.assertEqual(sync_calls(mocked_delay), [self.user_sync_call()])

    def test_reactivated_user_tenants_are_synced(self, mocked_delay):
        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        self.user.is_active = False
        self.user.save()
        mocked_delay.reset_mock()

        self.user.is_active = True
        self.user.save()

        self.assertEqual(sync_calls(mocked_delay), [self.user_sync_call()])

    def test_other_user_updates_are_not_synced(self, mocked_delay):
        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        mocked_delay.reset_mock()

        self.user.first_name = "Renamed"
        self.user.save()

        self.assertEqual(sync_calls(mocked_delay), [])

    def test_identity_sync_syncs_user_tenants(self, mocked_delay):
        self.tenant.service_settings.options = {
            **FEDERATED_OPTIONS,
            "federated_user_field": "preferred_username",
            "federated_user_match": "name",
        }
        self.tenant.service_settings.save()
        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        mocked_delay.reset_mock()

        domain_events.publish(
            identity_events.UserIdentitySynced(
                user=self.user, source="keycloak", created=False
            )
        )

        self.assertEqual(
            sync_calls(mocked_delay),
            [
                mock.call(
                    core_utils.serialize_instance(self.tenant),
                    "sync_federated_user_access",
                    self.user.uuid.hex,
                )
            ],
        )

    def test_identity_sync_is_skipped_for_username_mapping(self, mocked_delay):
        self.tenant.project.add_user(self.user, ProjectRole.MEMBER)
        mocked_delay.reset_mock()

        domain_events.publish(
            identity_events.UserIdentitySynced(
                user=self.user, source="keycloak", created=False
            )
        )

        self.assertEqual(sync_calls(mocked_delay), [])


class FederatedAccessBackendTestMixin(ApiTestCaseHost):
    fixture: Any
    mocked_keystone: Any

    def setUp(self):
        super().setUp()
        self.fixture.settings.options = FEDERATED_OPTIONS
        self.fixture.settings.save()
        self.roles = {
            name: mock.Mock(id=f"{name}-id") for name in ("member", "manager")
        }
        self.mocked_keystone.domains.find.return_value = mock.Mock(id=DOMAIN_ID)
        self.mocked_keystone.roles.find.side_effect = lambda name: self.roles[name]
        self.mocked_keystone.users.get.return_value = mock.Mock(domain_id=DOMAIN_ID)
        # Users of the assignments below; others get users.get's return value.
        self.keystone_users = {}
        self.mocked_keystone.users.get.side_effect = self.get_keystone_user
        self.mocked_keystone.role_assignments.list.return_value = []

    def get_keystone_user(self, user_id):
        keystone_user = self.keystone_users.get(user_id, mock.DEFAULT)
        if isinstance(keystone_user, Exception):
            raise keystone_user
        return keystone_user

    def set_options(self, **options):
        self.fixture.settings.options = {**FEDERATED_OPTIONS, **options}
        self.fixture.settings.save()

    def assignment(self, user_id, role_name, domain_id=DOMAIN_ID, name="user"):
        keystone_user = mock.Mock(id=user_id, domain_id=domain_id)
        keystone_user.name = name
        self.keystone_users[user_id] = keystone_user
        # As listed without include_names: IDs only.
        return mock.Mock(user={"id": user_id}, role={"id": f"{role_name}-id"})

    def listed_roles(self):
        return [
            c.kwargs["role"]
            for c in self.mocked_keystone.role_assignments.list.call_args_list
        ]

    def events(self, event_type):
        return Event.objects.filter(event_type=event_type)

    def granted(self):
        return [
            (c.args[0], c.kwargs["user"])
            for c in self.mocked_keystone.roles.grant.call_args_list
        ]

    def revoked(self):
        return [
            (c.args[0], c.kwargs["user"])
            for c in self.mocked_keystone.roles.revoke.call_args_list
        ]


class SyncFederatedUserAccessTest(FederatedAccessBackendTestMixin, BaseBackendTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            self.user = federated_user()
        self.keystone_user_id = uuid.UUID(self.user.username).hex

    def sync(self):
        self.backend.sync_federated_user_access(self.tenant, self.user.uuid.hex)

    def add_to_project(self, role):
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            return self.tenant.project.add_user(self.user, role)

    def test_member_gets_member_role(self):
        self.add_to_project(ProjectRole.MEMBER)
        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["member"], self.keystone_user_id)]
        )
        self.assertEqual(self.revoked(), [])
        # Listed per managed role, without names, which cost a user lookup
        # per assignment.
        self.mocked_keystone.role_assignments.list.assert_has_calls(
            [
                mock.call(
                    project=self.tenant.backend_id,
                    role=self.roles[name],
                    user=self.keystone_user_id,
                )
                for name in ("manager", "member")
            ]
        )
        self.assertEqual(self.mocked_keystone.role_assignments.list.call_count, 2)

    def test_promoted_user_keeps_member_role(self):
        # Services check role:member literally, and manager implies member
        # only on clouds bootstrapped since 2023.2.
        self.add_to_project(ProjectRole.ADMIN)
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
        ]

        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["manager"], self.keystone_user_id)]
        )
        self.assertEqual(self.revoked(), [])

    def test_demoted_user_loses_only_admin_role(self):
        self.add_to_project(ProjectRole.MEMBER)
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
            self.assignment(self.keystone_user_id, "manager"),
        ]

        self.sync()

        self.assertEqual(self.granted(), [])
        self.assertEqual(
            self.revoked(), [(self.roles["manager"], self.keystone_user_id)]
        )

    def test_role_already_held_is_left_alone(self):
        self.add_to_project(ProjectRole.MEMBER)
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
        ]

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()
        self.mocked_keystone.roles.revoke.assert_not_called()
        self.assertFalse(
            self.events(EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED).exists()
        )

    def test_grant_is_logged(self):
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        event = self.events(EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED).get()
        self.assertEqual(event.context["federated_user_id"], self.keystone_user_id)
        self.assertEqual(event.context["role_name"], "member")
        self.assertEqual(event.context["affected_user_uuid"], self.user.uuid.hex)
        self.assertIn(self.tenant.name, event.message)

    def test_revoke_is_logged(self):
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
        ]

        self.sync()

        event = self.events(EventType.OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED).get()
        self.assertEqual(event.context["role_name"], "member")

    def test_admin_and_manager_get_admin_role_besides_member_role(self):
        for role in (ProjectRole.ADMIN, ProjectRole.MANAGER):
            self.mocked_keystone.roles.grant.reset_mock()
            permission = self.add_to_project(role)
            self.sync()

            self.assertCountEqual(
                self.granted(),
                [
                    (self.roles["manager"], self.keystone_user_id),
                    (self.roles["member"], self.keystone_user_id),
                ],
            )
            with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
                permission.revoke()

    def test_admin_role_is_configurable(self):
        self.roles["admin"] = mock.Mock(id="admin-id")
        self.set_options(federated_admin_role="admin")
        self.add_to_project(ProjectRole.ADMIN)

        self.sync()

        self.assertCountEqual(
            self.granted(),
            [
                (self.roles["admin"], self.keystone_user_id),
                (self.roles["member"], self.keystone_user_id),
            ],
        )

    def test_admin_role_can_be_member_role(self):
        self.set_options(federated_admin_role="member")
        self.add_to_project(ProjectRole.ADMIN)

        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["member"], self.keystone_user_id)]
        )

    def custom_project_role(self, template=None):
        return permissions_factories.RoleFactory(
            content_type=ContentType.objects.get_for_model(Project),
            template=template,
        )

    def test_custom_project_role_grants_nothing(self):
        # A custom role may be view-only; only known roles map to OpenStack.
        self.add_to_project(self.custom_project_role())
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
        ]

        self.sync()

        self.assertEqual(self.granted(), [])
        self.assertEqual(
            self.revoked(), [(self.roles["member"], self.keystone_user_id)]
        )

    def test_custom_role_cloned_from_member_maps_to_member(self):
        self.add_to_project(self.custom_project_role(template=ProjectRole.MEMBER))

        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["member"], self.keystone_user_id)]
        )

    def test_custom_role_cloned_from_admin_maps_to_admin(self):
        self.add_to_project(self.custom_project_role(template=ProjectRole.ADMIN))

        self.sync()

        self.assertCountEqual(
            self.granted(),
            [
                (self.roles["manager"], self.keystone_user_id),
                (self.roles["member"], self.keystone_user_id),
            ],
        )

    def test_missing_role_is_skipped_and_others_are_granted(self):
        # manager does not exist on clouds bootstrapped before 2023.2.
        def find_role(name):
            if name == "manager":
                raise keystone_exceptions.NotFound()
            return self.roles[name]

        self.mocked_keystone.roles.find.side_effect = find_role
        self.add_to_project(ProjectRole.ADMIN)

        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["member"], self.keystone_user_id)]
        )

    def test_nothing_happens_when_no_managed_role_exists(self):
        self.mocked_keystone.roles.find.side_effect = keystone_exceptions.NotFound()
        self.add_to_project(ProjectRole.ADMIN)

        self.sync()

        self.mocked_keystone.role_assignments.list.assert_not_called()
        self.mocked_keystone.roles.grant.assert_not_called()

    def test_removed_user_loses_all_managed_roles(self):
        permission = self.add_to_project(ProjectRole.MEMBER)
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            permission.revoke()
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
            self.assignment(self.keystone_user_id, "manager"),
        ]
        # manager is revoked first; member is already gone by then.
        self.mocked_keystone.roles.revoke.side_effect = [
            None,
            keystone_exceptions.NotFound(),
        ]

        self.sync()

        self.assertEqual(self.granted(), [])
        self.assertEqual(
            {role for role, _ in self.revoked()},
            {self.roles["member"], self.roles["manager"]},
        )
        self.assertEqual(
            [
                e.context["role_name"]
                for e in self.events(EventType.OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED)
            ],
            ["manager"],
        )

    def test_deactivated_user_loses_all_managed_roles(self):
        self.add_to_project(ProjectRole.ADMIN)
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            self.user.is_active = False
            self.user.save()
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(self.keystone_user_id, "member"),
            self.assignment(self.keystone_user_id, "manager"),
        ]

        self.sync()

        self.assertEqual(self.granted(), [])
        self.assertCountEqual(
            self.revoked(),
            [
                (self.roles["manager"], self.keystone_user_id),
                (self.roles["member"], self.keystone_user_id),
            ],
        )

    def test_user_outside_federated_domain_is_skipped(self):
        self.add_to_project(ProjectRole.MEMBER)
        self.mocked_keystone.users.get.return_value = mock.Mock(domain_id="other")

        self.sync()

        self.assertEqual(self.granted(), [])
        self.assertEqual(self.revoked(), [])

    def test_user_unknown_to_keystone_is_skipped(self):
        self.add_to_project(ProjectRole.MEMBER)
        self.mocked_keystone.users.get.side_effect = keystone_exceptions.NotFound()

        self.sync()

        self.assertEqual(self.granted(), [])

    def test_user_without_identifier_is_ignored(self):
        self.set_options(federated_user_field="civil_number")
        self.user.civil_number = ""
        self.user.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()
        self.mocked_keystone.users.get.assert_not_called()

    def test_user_from_the_identity_provider_is_synced(self):
        self.set_options(federated_registration_method="keycloak")
        self.user.registration_method = "keycloak"
        self.user.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.assertEqual(
            self.granted(), [(self.roles["member"], self.keystone_user_id)]
        )

    def test_user_from_elsewhere_is_not_looked_up(self):
        # Local accounts and users of other identity providers have no
        # Keystone user to find.
        self.set_options(federated_registration_method="keycloak")
        self.user.registration_method = "default"
        self.user.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.get.assert_not_called()
        self.mocked_keystone.roles.grant.assert_not_called()

    def test_non_uuid_identifier_is_used_as_is(self):
        self.set_options(federated_user_field="civil_number")
        self.user.civil_number = "keystone-user-id"
        self.user.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.get.assert_called_once_with("keystone-user-id")
        self.assertEqual(self.granted(), [(self.roles["member"], "keystone-user-id")])

    def test_user_can_be_matched_by_name(self):
        self.set_options(federated_user_field="email", federated_user_match="name")
        self.mocked_keystone.users.list.return_value = [mock.Mock(id="by-name-id")]
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_called_once_with(
            domain=DOMAIN_ID, name=self.user.email
        )
        self.mocked_keystone.users.get.assert_not_called()
        self.assertEqual(self.granted(), [(self.roles["member"], "by-name-id")])

    def test_ambiguous_name_is_skipped(self):
        self.set_options(federated_user_match="name")
        self.mocked_keystone.users.list.return_value = [
            mock.Mock(id="first"),
            mock.Mock(id="second"),
        ]
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()

    def test_unknown_name_is_skipped(self):
        self.set_options(federated_user_match="name")
        self.mocked_keystone.users.list.return_value = []
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()

    def set_federation_options(self, **options):
        self.set_options(
            federated_user_match="federation", federated_idp_id="keycloak", **options
        )

    def test_user_can_be_matched_by_federated_identity(self):
        self.set_federation_options()
        self.mocked_keystone.users.list.return_value = [
            mock.Mock(id="shadow-user-id", domain_id=DOMAIN_ID)
        ]
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        # The subject is passed as the identity provider sends it, with dashes.
        self.mocked_keystone.users.list.assert_called_once_with(
            idp_id="keycloak", protocol_id="openid", unique_id=self.user.username
        )
        self.mocked_keystone.users.get.assert_not_called()
        self.assertEqual(self.granted(), [(self.roles["member"], "shadow-user-id")])

    def test_federated_identity_is_url_quoted_as_keystone_stores_it(self):
        # Keystone's mapped plugin stores the unique ID URL-quoted
        # (validate_and_prepare_federated_user: user["id"] = parse.quote(...)),
        # so an email claim is kept as alice%40example.org.
        self.set_federation_options(federated_user_field="email")
        self.user.email = "alice@example.org"
        self.user.save()
        self.mocked_keystone.users.list.return_value = []
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_called_once_with(
            idp_id="keycloak", protocol_id="openid", unique_id="alice%40example.org"
        )

    def test_federation_protocol_is_configurable(self):
        self.set_federation_options(federated_protocol_id="saml2")
        self.mocked_keystone.users.list.return_value = []
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_called_once_with(
            idp_id="keycloak", protocol_id="saml2", unique_id=self.user.username
        )

    def test_federation_without_identity_provider_is_skipped(self):
        self.set_options(federated_user_match="federation")
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_not_called()
        self.mocked_keystone.roles.grant.assert_not_called()

    def test_shadow_user_outside_federated_domain_is_skipped(self):
        self.set_federation_options()
        self.mocked_keystone.users.list.return_value = [
            mock.Mock(id="shadow-user-id", domain_id="other-domain-id")
        ]
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()

    def test_user_can_be_matched_by_preferred_username(self):
        self.set_options(
            federated_user_field="preferred_username", federated_user_match="name"
        )
        self.user.details = {"preferred_username": "jdoe"}
        self.user.save()
        self.mocked_keystone.users.list.return_value = [mock.Mock(id="jdoe-id")]
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_called_once_with(
            domain=DOMAIN_ID, name="jdoe"
        )
        self.assertEqual(self.granted(), [(self.roles["member"], "jdoe-id")])

    def test_user_without_preferred_username_is_ignored(self):
        self.set_options(
            federated_user_field="preferred_username", federated_user_match="name"
        )
        self.user.details = {}
        self.user.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.users.list.assert_not_called()
        self.mocked_keystone.roles.grant.assert_not_called()

    def test_nothing_happens_when_feature_is_disabled(self):
        self.fixture.settings.options = {}
        self.fixture.settings.save()
        self.add_to_project(ProjectRole.MEMBER)

        self.sync()

        self.mocked_keystone.roles.grant.assert_not_called()


class SyncFederatedTenantAccessTest(
    FederatedAccessBackendTestMixin, BaseBackendTestCase
):
    def test_tenant_access_is_reconciled_with_project_membership(self):
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            admin = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
            self.tenant.project.add_user(admin, ProjectRole.ADMIN)
        member_id = uuid.UUID(member.username).hex
        admin_id = uuid.UUID(admin.username).hex
        former_member_id = uuid.uuid4().hex
        self.mocked_keystone.role_assignments.list.return_value = [
            # In sync already.
            self.assignment(member_id, "member"),
            # Promoted in Waldur since the last sync.
            self.assignment(admin_id, "member"),
            # No longer a project member.
            self.assignment(former_member_id, "member"),
            # Waldur's own users live in another domain and are left alone.
            self.assignment("tenant-user-id", "member", domain_id="waldur-id"),
            # Roles the sync does not manage are left alone.
            self.assignment(member_id, "load-balancer_member"),
        ]

        self.backend.sync_federated_tenant_access(self.tenant)

        self.assertEqual(self.granted(), [(self.roles["manager"], admin_id)])
        self.assertEqual(self.revoked(), [(self.roles["member"], former_member_id)])

    def test_waldur_users_in_the_federated_domain_are_left_alone(self):
        # A single-domain setup: Waldur's tenant and service users share the
        # federated domain and hold managed roles, without being project members.
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment("tenant-user-id", "member", name=self.tenant.user_username),
            self.assignment(
                "admin-user-id", "manager", name=self.fixture.settings.username
            ),
        ]

        self.backend.sync_federated_tenant_access(self.tenant)

        self.assertEqual(self.revoked(), [])

    def test_new_member_is_verified_before_grant(self):
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
        self.mocked_keystone.users.get.return_value = mock.Mock(domain_id="other")

        self.backend.sync_federated_tenant_access(self.tenant)

        self.assertEqual(self.granted(), [])

    def test_members_already_assigned_are_not_looked_up_again(self):
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
        member_id = uuid.UUID(member.username).hex
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment(member_id, "member"),
        ]

        self.backend.sync_federated_tenant_access(self.tenant)

        # Once, to see the assignment is in the federated domain; resolving
        # the member does not look them up again.
        self.mocked_keystone.users.get.assert_called_once_with(member_id)
        self.assertEqual(self.granted(), [])
        self.assertEqual(self.revoked(), [])

    def test_assignment_of_a_user_keystone_no_longer_knows_is_revoked(self):
        # E.g. deleted at the identity provider. With include_names its
        # domain came back empty and the assignment was never revoked.
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment("gone-id", "member"),
        ]
        self.keystone_users["gone-id"] = keystone_exceptions.NotFound()

        self.backend.sync_federated_tenant_access(self.tenant)

        self.assertEqual(self.revoked(), [(self.roles["member"], "gone-id")])

    def test_identity_lookup_errors_revoke_nothing(self):
        # An unreachable identity backend must not look like deleted users.
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment("former-member-id", "member"),
        ]
        self.keystone_users["former-member-id"] = (
            keystone_exceptions.ServiceUnavailable()
        )

        with self.assertRaises(OpenStackBackendError):
            self.backend.sync_federated_tenant_access(self.tenant)

        self.mocked_keystone.roles.revoke.assert_not_called()

    def reconcile(self, previous_options):
        self.backend.reconcile_federated_tenant_access(self.tenant, previous_options)

    def test_disabling_revokes_roles_granted_before(self):
        self.set_options(federated_user_domain="")
        self.mocked_keystone.role_assignments.list.return_value = [
            self.assignment("former-member-id", "member"),
            self.assignment("former-admin-id", "manager"),
            self.assignment("other-domain-id", "member", domain_id="other-id"),
        ]

        self.reconcile(FEDERATED_OPTIONS)

        self.mocked_keystone.domains.find.assert_called_once_with(name="endusers")
        self.assertCountEqual(
            self.revoked(),
            [
                (self.roles["member"], "former-member-id"),
                (self.roles["manager"], "former-admin-id"),
            ],
        )
        self.assertEqual(self.granted(), [])

    def test_renamed_role_is_revoked_and_new_role_granted(self):
        self.roles["reader"] = mock.Mock(id="reader-id")
        self.set_options(federated_member_role="reader")
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
        member_id = uuid.UUID(member.username).hex
        self.mocked_keystone.role_assignments.list.side_effect = [
            # Assignments of the previous role no longer managed: member.
            [self.assignment(member_id, "member")],
            # Assignments of the current roles: manager and reader.
            [],
            [],
        ]

        self.reconcile(FEDERATED_OPTIONS)

        self.assertEqual(self.revoked(), [(self.roles["member"], member_id)])
        self.assertEqual(self.granted(), [(self.roles["reader"], member_id)])

    def test_enabling_syncs_without_revoking(self):
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)

        self.reconcile({})

        self.assertEqual(self.revoked(), [])
        self.assertEqual(
            self.granted(),
            [(self.roles["member"], uuid.UUID(member.username).hex)],
        )

    def test_only_identity_provider_users_are_resolved(self):
        self.set_options(federated_registration_method="keycloak")
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            member.registration_method = "keycloak"
            member.save()
            local_user = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
            self.tenant.project.add_user(local_user, ProjectRole.MEMBER)

        self.backend.sync_federated_tenant_access(self.tenant)

        self.mocked_keystone.users.get.assert_called_once_with(
            uuid.UUID(member.username).hex
        )

    def test_tenant_access_is_reconciled_when_matching_by_name(self):
        self.set_options(federated_user_field="email", federated_user_match="name")
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            member = federated_user()
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
        self.mocked_keystone.users.list.return_value = [mock.Mock(id="by-name-id")]

        self.backend.sync_federated_tenant_access(self.tenant)

        self.mocked_keystone.users.list.assert_called_once_with(
            domain=DOMAIN_ID, name=member.email
        )
        self.assertEqual(self.granted(), [(self.roles["member"], "by-name-id")])

    def test_users_sharing_a_keystone_user_get_the_higher_role(self):
        self.set_options(federated_user_field="email", federated_user_match="name")
        with mock.patch("waldur_core.core.tasks.BackendMethodTask.delay"):
            admin = federated_user()
            member = federated_user()
            self.tenant.project.add_user(admin, ProjectRole.ADMIN)
            self.tenant.project.add_user(member, ProjectRole.MEMBER)
        self.mocked_keystone.users.list.return_value = [mock.Mock(id="shared-id")]

        self.backend.sync_federated_tenant_access(self.tenant)

        self.assertCountEqual(
            self.granted(),
            [
                (self.roles["manager"], "shared-id"),
                (self.roles["member"], "shared-id"),
            ],
        )
        event = self.events(EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED).get(
            context__role_name="manager"
        )
        self.assertEqual(event.context["affected_user_uuid"], admin.uuid.hex)


class FederatedRoleEventGroupTest(SimpleTestCase):
    def test_events_are_in_openstack_and_permission_audit_logs(self):
        for event in (
            EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED,
            EventType.OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED,
        ):
            for group in (EventGroup.OPENSTACK_RESOURCES, EventGroup.PERMISSIONS):
                with self.subTest(event=event, group=group):
                    self.assertIn(event, EVENT_GROUP_MAPPING[group])


class FederatedUserMappingOptionsTest(TestCase):
    def serializer(self, **options):
        return OpenStackServiceSerializer(data={"password": "secret", **options})

    def test_mapping_options_are_accepted(self):
        serializer = self.serializer(
            federated_user_field="email", federated_user_match="name"
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["options"]["federated_user_field"], "email"
        )
        self.assertEqual(
            serializer.validated_data["options"]["federated_user_match"], "name"
        )

    def test_registration_method_is_accepted(self):
        serializer = self.serializer(federated_registration_method="keycloak")

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["options"]["federated_registration_method"],
            "keycloak",
        )

    def test_federation_options_are_accepted(self):
        serializer = self.serializer(
            federated_user_match="federation",
            federated_idp_id="keycloak",
            federated_protocol_id="openid",
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        options = serializer.validated_data["options"]
        self.assertEqual(options["federated_idp_id"], "keycloak")
        self.assertEqual(options["federated_protocol_id"], "openid")

    def test_unsupported_user_field_is_rejected(self):
        serializer = self.serializer(federated_user_field="password")

        self.assertFalse(serializer.is_valid())
        self.assertIn("federated_user_field", serializer.errors)

    def test_unsupported_match_is_rejected(self):
        serializer = self.serializer(federated_user_match="email")

        self.assertFalse(serializer.is_valid())
        self.assertIn("federated_user_match", serializer.errors)


@mock.patch("waldur_openstack.tasks.create_offerings_for_volume_and_instance")
@mock.patch("waldur_core.core.tasks.BackendMethodTask.delay")
class TenantCreationFederatedAccessTest(TestCase):
    def create_tenant(self, options):
        return factories.TenantFactory(
            service_settings=factories.SettingsFactory(options=options)
        )

    def test_tenant_creation_does_not_depend_on_federated_access(self, *mocks):
        tenant = fixtures.OpenStackFixture().tenant

        steps = [
            task.args[1]
            for task in executors.get_tenant_create_tasks(tenant).tasks
            if len(task.args) > 1
        ]

        self.assertNotIn("sync_federated_tenant_access", steps)

    def test_federated_access_is_synced_once_tenant_is_created(self, mocked_delay, _):
        tenant = self.create_tenant(FEDERATED_OPTIONS)
        serialized_tenant = core_utils.serialize_instance(tenant)

        tasks.TenantCreateSuccessTask().run(serialized_tenant)

        self.assertEqual(
            sync_calls(mocked_delay),
            [mock.call(serialized_tenant, "sync_federated_tenant_access")],
        )

    def test_federated_access_is_not_synced_when_disabled(self, mocked_delay, _):
        tenant = self.create_tenant({})

        tasks.TenantCreateSuccessTask().run(core_utils.serialize_instance(tenant))

        self.assertEqual(sync_calls(mocked_delay), [])


@mock.patch("waldur_core.core.tasks.BackendMethodTask.delay")
class PeriodicFederatedAccessSyncTest(TestCase):
    def test_only_tenants_with_federated_access_are_synced(self, mocked_delay):
        enabled = factories.TenantFactory(
            service_settings=factories.SettingsFactory(options=FEDERATED_OPTIONS)
        )
        factories.TenantFactory()

        tasks.sync_federated_tenant_access()

        mocked_delay.assert_called_once_with(
            core_utils.serialize_instance(enabled), "sync_federated_tenant_access"
        )


class IdentitySyncSubscriptionTest(SimpleTestCase):
    def test_federated_access_is_queued_on_commit(self):
        # It only queues tasks, which must see what the login committed.
        self.assertIn(
            (
                handlers.sync_federated_tenant_access_on_identity_sync,
                domain_events.Tier.ON_COMMIT,
            ),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(identity_events.UserIdentitySynced)
            ],
        )
