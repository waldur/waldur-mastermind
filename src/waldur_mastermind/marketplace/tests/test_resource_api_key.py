import datetime
from unittest import mock

from django.utils import timezone
from django_fsm import TransitionNotAllowed
from rest_framework import status, test
from rest_framework.request import Request
from rest_framework.reverse import reverse

from waldur_core.core import encryption
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.tests.helpers import reauthenticated
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ProjectRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.api_keys.models import ResourceApiKey
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.fixtures import MarketplaceFixture

States = models.ResourceApiKey.States
PUBLISH = "waldur_mastermind.marketplace.site_agent.utils.logging_tasks"
PREPARE = "waldur_mastermind.marketplace.site_agent.utils.prepare_messages"
MESSAGES = [{"vhost": "v", "topic": "t", "payload": "{}"}]


def list_url(action=None):
    name = "marketplace-resource-api-key-list"
    if action:
        name = f"marketplace-resource-api-key-{action}"
    return reverse(name)


def reveal_grant(user):
    # The grant a reveal on the API token or a session needs; how a reveal is
    # guarded is tested in test_reveal_reauthentication.
    return reauthenticated(user, ReauthenticationAction.REVEAL_API_KEY)


def detail_url(api_key, action=None):
    name = "marketplace-resource-api-key-detail"
    if action:
        name = f"marketplace-resource-api-key-{action}"
    return reverse(name, kwargs={"uuid": api_key.uuid.hex})


class ResourceApiKeyModelTest(test.APITestCase):
    def test_a_resource_owns_many_keys(self):
        resource = factories.ResourceFactory()
        models.ResourceApiKey.objects.create(resource=resource, client_id="cid-1")
        models.ResourceApiKey.objects.create(resource=resource, client_id="cid-2")
        self.assertEqual(ResourceApiKey.objects.filter(resource=resource).count(), 2)

    def test_client_id_is_unique_per_resource(self):
        resource = factories.ResourceFactory()
        models.ResourceApiKey.objects.create(resource=resource, client_id="cid-1")
        with self.assertRaises(Exception):
            models.ResourceApiKey.objects.create(resource=resource, client_id="cid-1")

    def test_state_transitions(self):
        key = models.ResourceApiKey.objects.create(
            resource=factories.ResourceFactory(), client_id="cid-1"
        )
        self.assertEqual(key.state, States.CREATING)
        key.set_ok()
        self.assertEqual(key.state, States.OK)
        key.set_updating()
        self.assertEqual(key.state, States.UPDATING)
        key.set_ok()
        key.set_updating()
        key.set_erred()
        self.assertEqual(key.state, States.ERRED)

    def test_updating_not_allowed_from_creating(self):
        key = models.ResourceApiKey.objects.create(
            resource=factories.ResourceFactory(), client_id="cid-1"
        )
        with self.assertRaises(TransitionNotAllowed):
            key.set_updating()

    def test_erred_key_can_be_recovered(self):
        # A failed apply must not strand the key: rotate and the agent's set_ok are
        # both allowed from Erred so it can be retried from the portal.
        key = models.ResourceApiKey.objects.create(
            resource=factories.ResourceFactory(), client_id="cid-1"
        )
        key.set_erred()
        self.assertEqual(key.state, States.ERRED)

        key.set_updating()  # portal rotate retry
        self.assertEqual(key.state, States.UPDATING)
        key.set_ok()  # agent reports the new value
        self.assertEqual(key.state, States.OK)


class ConsumerApiKeyTest(test.APITestCase):
    def setUp(self):
        self.fixture = MarketplaceFixture()
        self.resource = self.fixture.resource
        CustomerRole.OWNER.add_permission(
            PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY
        )
        for role in (CustomerRole.OWNER, ProjectRole.ADMIN, ProjectRole.MEMBER):
            role.add_permission(PermissionEnum.REVEAL_RESOURCE_API_KEY)
        self.key = models.ResourceApiKey.objects.create(
            resource=self.resource,
            client_id="cid-1",
            key_ciphertext=encryption.encrypt_value("sk-secret-one"),
            state=States.OK,
        )

    def test_member_can_list_keys(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(
            list_url(), {"resource_uuid": self.resource.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertNotIn("api_key", response.data[0])

    def test_outsider_sees_no_keys(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_member_can_reveal(self):
        self.client.force_authenticate(self.fixture.admin)
        with mock.patch(
            "waldur_mastermind.marketplace.api_keys.views.log.log_resource_api_key_revealed"
        ) as log_reveal:
            response = self.client.post(
                detail_url(self.key, "reveal"), **reveal_grant(self.fixture.admin)
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["api_key"], "sk-secret-one")
        # The audit event must identify which key was revealed, not just the
        # resource — a resource owns many keys.
        log_reveal.assert_called_once_with(self.key, self.fixture.admin)
        # The body carries a live secret; no cache may retain it.
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_undecryptable_key_is_a_clean_conflict(self):
        # A key stored under an encryption key that is no longer configured must
        # surface as a clear 409, not an opaque 500 — and must not be audit-logged
        # as revealed.
        self.key.key_ciphertext = "gAAAAnot-a-real-token"
        self.key.save()
        self.client.force_authenticate(self.fixture.admin)
        with mock.patch(
            "waldur_mastermind.marketplace.api_keys.views.log.log_resource_api_key_revealed"
        ) as log_reveal:
            response = self.client.post(
                detail_url(self.key, "reveal"), **reveal_grant(self.fixture.admin)
            )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("FIELD_ENCRYPTION_KEY", str(response.data))
        log_reveal.assert_not_called()

    def test_project_only_viewer_cannot_reveal(self):
        # A role on the project or organization is never a minimal-visibility
        # view, so this holds the assignee to it.
        self.key.user = self.fixture.admin
        self.key.save()
        self.client.force_authenticate(self.fixture.admin)
        with mock.patch(
            "waldur_mastermind.marketplace.resources.utils.is_resource_project_only_viewer",
            return_value=True,
        ):
            response = self.client.post(detail_url(self.key, "reveal"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_provider_user_cannot_reveal(self):
        # A provider-org member can reach the write actions (set_key etc.) but must
        # never read a consumer's live key. The shared queryset admits them; reveal
        # narrows back to consumer-side access.
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(detail_url(self.key, "reveal"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_and_support_outside_the_project_cannot_reveal(self):
        # Support is read-only, and staff hold no role here. Neither reads a
        # secret directly.
        assigned = models.ResourceApiKey.objects.create(
            resource=self.resource,
            client_id="cid-2",
            key_ciphertext=encryption.encrypt_value("sk-secret-two"),
            state=States.OK,
            user=self.fixture.admin,
        )
        for user in (self.fixture.staff, self.fixture.global_support):
            for key in (self.key, assigned):
                with self.subTest(user=user, key=key.client_id):
                    self.client.force_authenticate(user)
                    with mock.patch(
                        "waldur_mastermind.marketplace.api_keys.views.log.log_resource_api_key_revealed"
                    ) as log_reveal:
                        response = self.client.post(detail_url(key, "reveal"))
                    self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
                    log_reveal.assert_not_called()

    def test_staff_and_support_in_the_project_reveal_an_unassigned_key(self):
        for user in (self.fixture.staff, self.fixture.global_support):
            with self.subTest(user=user):
                self.fixture.project.add_user(user, ProjectRole.MEMBER)
                self.client.force_authenticate(user)
                response = self.client.post(
                    detail_url(self.key, "reveal"), **reveal_grant(user)
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["api_key"], "sk-secret-one")

    def test_staff_and_support_in_the_organization_reveal_an_unassigned_key(self):
        for user in (self.fixture.staff, self.fixture.global_support):
            with self.subTest(user=user):
                self.fixture.customer.add_user(user, CustomerRole.OWNER)
                self.client.force_authenticate(user)
                response = self.client.post(
                    detail_url(self.key, "reveal"), **reveal_grant(user)
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_staff_and_support_still_see_every_key_without_the_secret(self):
        for user in (self.fixture.staff, self.fixture.global_support):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                response = self.client.get(
                    list_url(), {"resource_uuid": self.resource.uuid.hex}
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [key["uuid"] for key in response.data], [self.key.uuid.hex]
                )
                self.assertNotIn("api_key", response.data[0])
                response = self.client.get(detail_url(self.key))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertNotIn("api_key", response.data)

    def test_reveal_only_from_ok(self):
        # A transitional key's stored value may not match the gateway; never hand
        # out a stale/dead value.
        self.key.set_updating()
        self.key.save()
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.post(detail_url(self.key, "reveal"))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_owner_can_rotate(self):
        self.client.force_authenticate(self.fixture.owner)
        with mock.patch(PREPARE, return_value=MESSAGES), mock.patch(PUBLISH):
            response = self.client.post(detail_url(self.key, "rotate"))
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.key.refresh_from_db()
        self.assertEqual(self.key.state, States.UPDATING)

    def test_rotate_only_from_ok(self):
        self.key.set_updating()
        self.key.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(detail_url(self.key, "rotate"))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_manager_without_permission_cannot_rotate(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(detail_url(self.key, "rotate"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_revoke_is_not_offered(self):
        # Removing a key is the delete command (DELETE), not a revoke action.
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(f"{detail_url(self.key)}revoke/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_rotate_rejected_when_resource_terminating(self):
        # A key command must not race the resource's termination cleanup.
        self.resource.state = self.resource.States.TERMINATING
        self.resource.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(detail_url(self.key, "rotate"))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.key.refresh_from_db()
        self.assertEqual(self.key.state, States.OK)


class ProviderApiKeyTest(test.APITestCase):
    def setUp(self):
        self.fixture = MarketplaceFixture()
        self.resource = self.fixture.resource
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_RESOURCE_API_KEY)

    def test_agent_reports_a_created_key(self):
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            list_url("report-created"),
            {
                "resource": self.resource.uuid.hex,
                "client_id": "cid-1",
                "api_key": "sk-fresh-key",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        key = models.ResourceApiKey.objects.get(resource=self.resource)
        self.assertEqual(key.state, States.OK)
        self.assertTrue(encryption.is_encrypted(key.key_ciphertext))
        self.assertEqual(encryption.decrypt_value(key.key_ciphertext), "sk-fresh-key")

    def test_two_keys_coexist(self):
        self.client.force_authenticate(self.fixture.offering_owner)
        for cid in ("cid-1", "cid-2"):
            self.client.post(
                list_url("report-created"),
                {
                    "resource": self.resource.uuid.hex,
                    "client_id": cid,
                    "api_key": f"sk-{cid}",
                },
            )
        self.assertEqual(
            ResourceApiKey.objects.filter(resource=self.resource).count(), 2
        )

    def test_an_unknown_resource_looks_like_a_forbidden_one(self):
        # A 400 for a resource that does not exist against a 403 for one that
        # does would tell any signed-in caller which resource UUIDs exist.
        self.client.force_authenticate(structure_factories.UserFactory())
        statuses = {
            self.client.post(
                list_url("report-created"),
                {"resource": resource_uuid, "client_id": "cid-1", "api_key": "sk-x"},
            ).status_code
            for resource_uuid in (self.resource.uuid.hex, "0" * 32, "not-a-uuid")
        }
        self.assertEqual(statuses, {status.HTTP_403_FORBIDDEN})

    def test_an_authorized_caller_still_gets_validation_errors(self):
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            list_url("report-created"),
            {"resource": self.resource.uuid.hex, "client_id": "cid-1"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("api_key", response.data)

    def test_a_body_naming_no_resource_is_a_validation_error(self):
        # It reveals nothing about which resources exist.
        self.client.force_authenticate(structure_factories.UserFactory())
        for body in ({"client_id": "cid-1", "api_key": "sk-x"}, ["cid-1"]):
            with self.subTest(body=body):
                response = self.client.post(
                    list_url("report-created"), body, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("resource", response.data)

    def test_consumer_cannot_report_created(self):
        CustomerRole.OWNER.add_permission(
            PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            list_url("report-created"),
            {
                "resource": self.resource.uuid.hex,
                "client_id": "cid-1",
                "api_key": "sk-x",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_agent_reports_rotated_value(self):
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.UPDATING
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            detail_url(key, "set-key"), {"api_key": "sk-rotated"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        key.refresh_from_db()
        self.assertEqual(key.state, States.OK)
        self.assertEqual(encryption.decrypt_value(key.key_ciphertext), "sk-rotated")

    def test_rotation_can_move_the_client_id(self):
        # An S3 rotation mints a new access key, so the public identifier moves with
        # the secret; Envoy's stable slot omits client_id and is unaffected.
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIAOLD", state=States.UPDATING
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            detail_url(key, "set-key"),
            {"api_key": "s3secret", "client_id": "AKIANEW"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        key.refresh_from_db()
        self.assertEqual(key.client_id, "AKIANEW")
        self.assertEqual(key.state, States.OK)
        self.assertEqual(encryption.decrypt_value(key.key_ciphertext), "s3secret")

    def test_omitted_client_id_is_kept(self):
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.UPDATING
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(detail_url(key, "set-key"), {"api_key": "sk-new"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        key.refresh_from_db()
        self.assertEqual(key.client_id, "cid-1")

    def test_client_id_taken_by_a_sibling_is_rejected(self):
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIAOLD", state=States.UPDATING
        )
        models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIASIBLING", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            detail_url(key, "set-key"),
            {"api_key": "s3secret", "client_id": "AKIASIBLING"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        key.refresh_from_db()
        self.assertEqual(key.client_id, "AKIAOLD")
        self.assertEqual(key.state, States.UPDATING)

    def test_concurrent_client_id_claim_is_a_clean_validation_error(self):
        # The sibling-collision check runs outside the row lock, so a concurrent
        # writer can claim the client_id between check and save. Simulate that by
        # blinding the check: the unique-constraint violation must surface as the
        # same 400, not a 500.
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIAOLD", state=States.UPDATING
        )
        models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIANEW", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        with mock.patch(
            "waldur_mastermind.marketplace.models.ResourceApiKey.objects.filter"
        ) as filter_mock:
            filter_mock.return_value.exclude.return_value.exists.return_value = False
            response = self.client.post(
                detail_url(key, "set-key"),
                {"api_key": "s3secret", "client_id": "AKIANEW"},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        key.refresh_from_db()
        self.assertEqual(key.client_id, "AKIAOLD")

    def test_agent_reports_erred(self):
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.UPDATING
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            detail_url(key, "set-erred"), {"error_message": "boom"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        key.refresh_from_db()
        self.assertEqual(key.state, States.ERRED)
        self.assertEqual(key.error_message, "boom")

    def test_provider_cannot_delete_a_key(self):
        # DELETE is the consumer's delete command; the provider side only
        # acknowledges it.
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.delete(detail_url(key))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        key.refresh_from_db()
        self.assertEqual(key.state, States.OK)

    def test_set_erred_rejected_from_ok(self):
        # A stale erred report must not clobber a key that a newer set_key landed OK.
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            detail_url(key, "set-erred"), {"error_message": "late failure"}
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        key.refresh_from_db()
        self.assertEqual(key.state, States.OK)

    def test_duplicate_report_created_upserts(self):
        # A retried or duplicated report must upsert on (resource, client_id), not
        # 500 on the unique constraint; the stored value reflects the last report.
        self.client.force_authenticate(self.fixture.offering_owner)
        for value in ("sk-first", "sk-second"):
            response = self.client.post(
                list_url("report-created"),
                {
                    "resource": self.resource.uuid.hex,
                    "client_id": "cid-1",
                    "api_key": value,
                },
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            ResourceApiKey.objects.filter(resource=self.resource).count(), 1
        )
        key = ResourceApiKey.objects.get(resource=self.resource)
        self.assertEqual(encryption.decrypt_value(key.key_ciphertext), "sk-second")

    def test_report_created_rejected_for_dead_resource(self):
        # A late report against a terminating/terminated resource must not
        # recreate rows the termination cleanup deletes.
        for resource_state in (
            self.resource.States.TERMINATING,
            self.resource.States.TERMINATED,
        ):
            self.resource.state = resource_state
            self.resource.save()
            self.client.force_authenticate(self.fixture.offering_owner)
            response = self.client.post(
                list_url("report-created"),
                {
                    "resource": self.resource.uuid.hex,
                    "client_id": "cid-1",
                    "api_key": "sk-orphan",
                },
            )
            self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
            self.assertFalse(
                ResourceApiKey.objects.filter(resource=self.resource).exists()
            )


class ProviderApiKeyScopeTest(test.APITestCase):
    """The provider actions must accept every scope the permission is granted at.

    permissions.yaml gives RESOURCE.MANAGE_API_KEY to CUSTOMER.OWNER (customer
    scope), CUSTOMER.MANAGER (service provider scope) and OFFERING.MANAGER
    (offering scope) — and a site agent, the caller these actions exist for, runs
    as the offering-scoped one.
    """

    def setUp(self):
        self.fixture = MarketplaceFixture()
        self.resource = self.fixture.resource
        # Test-DB system roles are created bare (migration 0002 imports no
        # permissions); grant exactly what production permissions.yaml gives each
        # of the three roles that hold this one.
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_RESOURCE_API_KEY)
        ServiceProviderRole.MANAGER.add_permission(
            PermissionEnum.MANAGE_RESOURCE_API_KEY
        )
        OfferingRole.MANAGER.add_permission(PermissionEnum.MANAGE_RESOURCE_API_KEY)
        # The service-provider-scoped role is held on the ServiceProvider object,
        # not on the Customer — that is precisely why a check against the customer
        # alone does not see it.
        self.provider_manager = structure_factories.UserFactory()
        self.fixture.service_provider.add_user(
            self.provider_manager, ServiceProviderRole.MANAGER
        )

    def provider_users(self):
        return (
            ("customer-owner", self.fixture.offering_owner),
            ("service-provider-manager", self.provider_manager),
            ("offering-manager", self.fixture.offering_manager),
        )

    def test_every_provider_role_can_report_a_created_key(self):
        for label, user in self.provider_users():
            with self.subTest(label):
                self.client.force_authenticate(user)
                response = self.client.post(
                    list_url("report-created"),
                    {
                        "resource": self.resource.uuid.hex,
                        "client_id": f"cid-{label}",
                        "api_key": "sk-fresh",
                    },
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_every_provider_role_can_set_a_key(self):
        for index, (label, user) in enumerate(self.provider_users()):
            with self.subTest(label):
                key = models.ResourceApiKey.objects.create(
                    resource=self.resource,
                    client_id=f"cid-{index}",
                    state=States.UPDATING,
                )
                self.client.force_authenticate(user)
                response = self.client.post(
                    detail_url(key, "set-key"), {"api_key": "sk-rotated"}
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                key.refresh_from_db()
                self.assertEqual(key.state, States.OK)

    def test_every_provider_role_can_report_erred(self):
        for index, (label, user) in enumerate(self.provider_users()):
            with self.subTest(label):
                key = models.ResourceApiKey.objects.create(
                    resource=self.resource,
                    client_id=f"cid-{index}",
                    state=States.UPDATING,
                )
                self.client.force_authenticate(user)
                response = self.client.post(
                    detail_url(key, "set-erred"), {"error_message": "boom"}
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                key.refresh_from_db()
                self.assertEqual(key.state, States.ERRED)

    def test_offering_manager_reaches_the_key(self):
        # The detail actions above are unreachable if the queryset hides the row:
        # an offering-scoped role is neither a connected project nor a connected
        # customer, so it used to 404 before any permission check ran.
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_manager)
        response = self.client.get(detail_url(key))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_no_provider_role_can_reveal(self):
        # Admitting the provider org to the write actions must not let it read a
        # consumer's live key: reveal stays consumer-side only, even for a
        # provider role that holds the reveal permission.
        for role in (
            CustomerRole.OWNER,
            ServiceProviderRole.MANAGER,
            OfferingRole.MANAGER,
        ):
            role.add_permission(PermissionEnum.REVEAL_RESOURCE_API_KEY)
        key = models.ResourceApiKey.objects.create(
            resource=self.resource,
            client_id="cid-1",
            key_ciphertext=encryption.encrypt_value("sk-secret-one"),
            state=States.OK,
        )
        for label, user in self.provider_users():
            with self.subTest(label):
                self.client.force_authenticate(user)
                response = self.client.post(detail_url(key, "reveal"))
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_role_must_be_held_on_this_resource_offering(self):
        outsider = MarketplaceFixture().offering_manager
        key = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.UPDATING
        )
        self.client.force_authenticate(outsider)
        response = self.client.post(
            list_url("report-created"),
            {
                "resource": self.resource.uuid.hex,
                "client_id": "cid-2",
                "api_key": "sk-x",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.post(
            detail_url(key, "set-key"), {"api_key": "sk-rotated"}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class ResourceHasApiKeysTest(test.APITestCase):
    """The portal decides to offer key management from the resource itself.

    Nothing in the resource payload identifies the backend — croit-s3 and the Envoy
    inference offering share an offering type — so the resource reports whether it
    owns keys.
    """

    def setUp(self):
        self.fixture = MarketplaceFixture()
        self.resource = self.fixture.resource
        self.client.force_authenticate(self.fixture.staff)

    def _get_resource(self):
        url = reverse(
            "marketplace-resource-detail", kwargs={"uuid": self.resource.uuid.hex}
        )
        return self.client.get(url)

    def test_false_when_the_resource_has_no_keys(self):
        response = self._get_resource()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["has_api_keys"])

    def test_true_when_the_resource_has_a_key(self):
        models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIA1", state=States.OK
        )
        response = self._get_resource()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["has_api_keys"])

    def test_getter_falls_back_without_the_annotation(self):
        # The serializer is also instantiated on un-annotated instances (e.g.
        # marketplace_script tasks), where contributions still load on demand.
        models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIA1", state=States.OK
        )
        resource = models.Resource.objects.get(pk=self.resource.pk)
        raw = test.APIRequestFactory().get("/", {"field": "has_api_keys"})
        test.force_authenticate(raw, user=self.fixture.staff)
        request = Request(raw)
        request.user = self.fixture.staff
        serializer = resources_serializers.ResourceSerializer(
            resource,
            context={
                "request": request,
                "view": mock.Mock(request=request, read_only_project_actions=()),
            },
        )
        self.assertTrue(serializer.data["has_api_keys"])

    def test_provider_resource_list_is_annotated(self):
        # The provider viewset shares ResourceSerializer, so contributions load
        # has_api_keys in a single batch query for the page.
        models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="AKIA1", state=States.OK
        )
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.get(reverse("marketplace-provider-resource-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_uuid = {row["uuid"]: row for row in response.data}
        self.assertTrue(by_uuid[self.resource.uuid.hex]["has_api_keys"])


class ResourceApiKeyFilterTest(test.APITestCase):
    """The agent's reconciliation pass finds stuck keys by listing, not by command."""

    def setUp(self):
        self.fixture = MarketplaceFixture()
        self.resource = self.fixture.resource
        self.stuck = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-1", state=States.UPDATING
        )
        self.settled = models.ResourceApiKey.objects.create(
            resource=self.resource, client_id="cid-2", state=States.OK
        )
        self.client.force_authenticate(self.fixture.staff)

    def test_filter_by_state(self):
        response = self.client.get(list_url(), {"state": States.UPDATING})
        self.assertEqual([key["uuid"] for key in response.data], [self.stuck.uuid.hex])

    def test_filter_by_several_states(self):
        response = self.client.get(list_url(), {"state": [States.UPDATING, States.OK]})
        self.assertEqual(len(response.data), 2)

    def test_filter_by_offering(self):
        other = factories.ResourceFactory()
        models.ResourceApiKey.objects.create(
            resource=other, client_id="cid-3", state=States.UPDATING
        )
        response = self.client.get(
            list_url(), {"offering_uuid": self.resource.offering.uuid.hex}
        )
        self.assertEqual(
            {key["uuid"] for key in response.data},
            {self.stuck.uuid.hex, self.settled.uuid.hex},
        )

    def test_filter_by_modification_time(self):
        # The agent only wants keys stuck long enough to be a lost reply rather
        # than one still in flight.
        past = timezone.now() - datetime.timedelta(hours=1)
        models.ResourceApiKey.objects.filter(pk=self.stuck.pk).update(modified=past)
        cutoff = (timezone.now() - datetime.timedelta(minutes=30)).isoformat()

        response = self.client.get(list_url(), {"modified_before": cutoff})

        self.assertEqual([key["uuid"] for key in response.data], [self.stuck.uuid.hex])

    def test_status_carries_the_resource_backend_id(self):
        # A reconcile has no command carrying it, and rotate_resource_key needs it.
        self.resource.backend_id = "res-backend-1"
        self.resource.save()
        response = self.client.get(
            list_url(), {"resource_uuid": self.resource.uuid.hex}
        )
        self.assertEqual(
            {key["resource_backend_id"] for key in response.data}, {"res-backend-1"}
        )
