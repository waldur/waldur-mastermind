"""Direct unit tests of ``marketplace.accounts.services`` without APIClient."""

from __future__ import annotations

import datetime
import logging
import types
import uuid
from unittest import mock

from django.db import connection
from django.db.models.signals import post_save
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import encryption
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import services as accounts_services
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.enums import (
    AccountScopes,
    CourseAccountState,
    OfferingStates,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories, fixtures


class AccountServicesPureChecksTest(SimpleTestCase):
    """Pure rule tests that run without database access."""

    def test_check_state_transition_accepts_valid_and_rejects_invalid(self):
        ou = types.SimpleNamespace(state=OfferingUserStates.CREATING)
        accounts_services.check_offering_user_state_transition(
            ou,  # type: ignore[arg-type]
            (OfferingUserStates.CREATING,),
            "OK",
        )

        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.check_offering_user_state_transition(
                ou,  # type: ignore[arg-type]
                (OfferingUserStates.DELETING,),
                "DELETED",
            )
        self.assertIn("detail", ctx.exception.detail)
        self.assertIn("Creating", str(ctx.exception.detail["detail"]))

    def test_refuse_deletion_ack_on_live_account_raises_conflict(self):
        live = types.SimpleNamespace(state=OfferingUserStates.OK)
        with self.assertRaises(IncorrectStateException):
            accounts_services.check_offering_user_state_transition(
                live,  # type: ignore[arg-type]
                (OfferingUserStates.DELETING,),
                "DELETED",
                refuse_live_deletion_ack=True,
            )

    def test_check_offering_username_generation_policy_blocks_service_provider(self):
        provider_managed = types.SimpleNamespace(
            resolve_account_setting=lambda key, default=None: "service_provider"
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.check_offering_username_generation_policy(
                provider_managed  # type: ignore[arg-type]
            )

        generated = types.SimpleNamespace(
            resolve_account_setting=lambda key, default=None: "waldur_username"
        )
        accounts_services.check_offering_username_generation_policy(
            generated  # type: ignore[arg-type]
        )

    def test_derive_home_dir_preserves_explicit_override_and_updates_derived(self):
        # Absent homeDir gets derived when username is assigned.
        self.assertEqual(
            accounts_services._derive_home_dir_on_username_change(
                {"uidnumber": 1001},
                prefix="/home/hpc/",
                old_username="",
                new_username="alice",
            ),
            {"uidnumber": 1001, "homeDir": "/home/hpc/alice"},
        )
        # Previously derived homeDir follows a rename.
        self.assertEqual(
            accounts_services._derive_home_dir_on_username_change(
                {"homeDir": "/home/hpc/alice"},
                prefix="/home/hpc/",
                old_username="alice",
                new_username="alice2",
            ),
            {"homeDir": "/home/hpc/alice2"},
        )
        # Explicit operator override is untouched.
        self.assertIsNone(
            accounts_services._derive_home_dir_on_username_change(
                {"homeDir": "/custom/alice"},
                prefix="/home/hpc/",
                old_username="alice",
                new_username="alice2",
            )
        )
        # Empty string homeDir is treated as unset, not as a custom override.
        self.assertEqual(
            accounts_services._derive_home_dir_on_username_change(
                {"homeDir": ""},
                prefix="/home/hpc/",
                old_username="",
                new_username="alice",
            ),
            {"homeDir": "/home/hpc/alice"},
        )
        # Empty new username leaves metadata untouched.
        self.assertIsNone(
            accounts_services._derive_home_dir_on_username_change(
                {"homeDir": "/home/hpc/alice"},
                prefix="/home/hpc/",
                old_username="alice",
                new_username="",
            )
        )

    def test_create_offering_user_refuses_disallowed_offering(self):
        offering = types.SimpleNamespace(plugin_options={})
        user = types.SimpleNamespace()
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.create_offering_user(
                user=user,  # type: ignore[arg-type]
                offering=offering,  # type: ignore[arg-type]
                username="alice",
            )


class OfferingUserServicesTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.offering = factories.OfferingFactory(
            shared=True,
            customer=self.fixture.customer,
            state=OfferingStates.ACTIVE,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "homedir_prefix": "/home/hpc/",
            },
        )
        self.user = structure_factories.UserFactory()

    def test_create_offering_user_sets_ok_with_username_and_rejects_duplicate(self):
        ou = accounts_services.create_offering_user(
            user=self.user, offering=self.offering, username="alice"
        )
        self.assertEqual(ou.username, "alice")
        self.assertEqual(ou.state, OfferingUserStates.OK)

        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.create_offering_user(
                user=self.user, offering=self.offering, username="alice2"
            )

    def test_offering_user_lifecycle_transitions_and_stale_deletion_conflict(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username=""
        )
        self.assertEqual(ou.state, OfferingUserStates.CREATION_REQUESTED)

        ou = accounts_services.begin_creating_offering_user(offering_user=ou)
        self.assertEqual(ou.state, OfferingUserStates.CREATING)

        ou = accounts_services.set_offering_user_pending_additional_validation(
            offering_user=ou,
            comment="Verify identity",
            comment_url="https://example.com/verify",
        )
        self.assertEqual(ou.state, OfferingUserStates.PENDING_ADDITIONAL_VALIDATION)
        self.assertEqual(ou.service_provider_comment, "Verify identity")

        ou = accounts_services.set_offering_user_pending_account_linking(
            offering_user=ou,
            comment="Link account",
            comment_url="https://example.com/link",
        )
        self.assertEqual(ou.state, OfferingUserStates.PENDING_ACCOUNT_LINKING)

        ou = accounts_services.complete_offering_user_validation(
            offering_user=ou, actor=self.fixture.staff
        )
        self.assertEqual(ou.state, OfferingUserStates.OK)
        self.assertEqual(ou.service_provider_comment, "")

        ou = accounts_services.request_offering_user_deletion(
            offering_user=ou, actor=self.fixture.staff
        )
        self.assertEqual(ou.state, OfferingUserStates.DELETION_REQUESTED)

        ou = accounts_services.begin_deleting_offering_user(
            offering_user=ou, actor=self.fixture.staff
        )
        self.assertEqual(ou.state, OfferingUserStates.DELETING)

        # Simulate concurrent restore to OK before agent acknowledges deletion.
        accounts_models.OfferingUser.objects.filter(pk=ou.pk).update(
            state=OfferingUserStates.OK
        )
        with self.assertRaises(IncorrectStateException):
            accounts_services.acknowledge_offering_user_deletion(
                offering_user=ou, actor=self.fixture.staff
            )

        # Restore DELETING in DB and acknowledge deletion cleanly.
        accounts_models.OfferingUser.objects.filter(pk=ou.pk).update(
            state=OfferingUserStates.DELETING
        )
        ou = accounts_services.acknowledge_offering_user_deletion(
            offering_user=ou, actor=self.fixture.staff
        )
        self.assertEqual(ou.state, OfferingUserStates.DELETED)

    def test_deletion_ack_releases_provider_account_after_its_transaction(self):
        account = factories.ServiceProviderAccountFactory(
            service_provider=factories.ServiceProviderFactory(
                customer=self.fixture.customer
            ),
            user=self.user,
            state=OfferingUserStates.OK,
        )
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username=account.username,
            service_provider_account=account,
            state=OfferingUserStates.DELETING,
        )
        cascade = accounts_tasks.request_provider_account_deletion_for_user
        depth_before = len(connection.atomic_blocks)
        depth_at_cascade = []

        def record_depth(user, **kwargs):
            depth_at_cascade.append(len(connection.atomic_blocks))
            cascade(user, **kwargs)

        with mock.patch.object(
            accounts_tasks,
            "request_provider_account_deletion_for_user",
            side_effect=record_depth,
        ):
            accounts_services.acknowledge_offering_user_deletion(
                offering_user=ou, actor=self.fixture.staff
            )

        # The cascade reads the states of the account's other offering users,
        # so it must not run inside the transaction of the transition: two
        # concurrent acknowledgements would each miss the other's commit.
        self.assertEqual(depth_at_cascade, [depth_before])
        account.refresh_from_db()
        self.assertEqual(account.state, OfferingUserStates.DELETED)

    def test_restriction_comments_and_runtime_state_commands(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        ou = accounts_services.set_offering_user_restricted(
            offering_user=ou, is_restricted=True
        )
        self.assertTrue(ou.is_restricted)

        ou = accounts_services.update_offering_user_comments(
            offering_user=ou,
            service_provider_comment="Check ToS",
            service_provider_comment_url="https://example.com/tos",
            actor=self.fixture.staff,
        )
        self.assertEqual(ou.service_provider_comment, "Check ToS")
        self.assertEqual(ou.service_provider_comment_url, "https://example.com/tos")

        ou = accounts_services.update_offering_user_runtime_state(
            offering_user=ou,
            runtime_state=OfferingUserRuntimeStates.PENDING_ACCOUNT_LINKING,
            service_provider_comment="Still pending",
            actor=self.fixture.staff,
        )
        self.assertEqual(
            ou.runtime_state, OfferingUserRuntimeStates.PENDING_ACCOUNT_LINKING
        )
        self.assertEqual(ou.service_provider_comment, "Still pending")

        # Deleted account rejects comment and runtime_state updates under lock.
        accounts_models.OfferingUser.objects.filter(pk=ou.pk).update(
            state=OfferingUserStates.DELETED
        )
        with self.assertRaises(IncorrectStateException):
            accounts_services.update_offering_user_comments(
                offering_user=ou, service_provider_comment="Late"
            )
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.update_offering_user_runtime_state(
                offering_user=ou,
                runtime_state=OfferingUserRuntimeStates.ACTIVE,
            )

    def test_initial_password_store_mismatch_deleted_and_clear(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        ou = accounts_services.set_initial_password(
            offering_user=ou, password="s3cr3t-password", derived_for="alice"
        )
        self.assertEqual(
            encryption.decrypt_value(ou.initial_password_ciphertext),
            "s3cr3t-password",
        )

        # Mismatched username fails with 409.
        with self.assertRaises(IncorrectStateException):
            accounts_services.set_initial_password(
                offering_user=ou, password="other", derived_for="stale-name"
            )

        self.assertTrue(accounts_services.clear_initial_password(offering_user=ou))
        self.assertFalse(accounts_services.clear_initial_password(offering_user=ou))

        # Deleted account refuses initial password with 409.
        accounts_models.OfferingUser.objects.filter(pk=ou.pk).update(
            state=OfferingUserStates.DELETED
        )
        with self.assertRaises(IncorrectStateException):
            accounts_services.set_initial_password(
                offering_user=ou, password="new-password"
            )

    def test_set_posix_attributes_updates_and_rolls_back_on_conflict(self):
        service_provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        factories.PosixIdPoolFactory(
            service_provider=service_provider,
            min_uid=100000,
            max_uid=100100,
            next_uid=100000,
            min_gid=100000,
            max_gid=100100,
            next_gid=100000,
        )
        ou1 = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        ou2 = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=structure_factories.UserFactory(),
            username="bob",
        )

        res1 = accounts_services.set_posix_attributes(
            offering_user=ou1,
            login_shell="/bin/zsh",
            home_directory="/custom/alice",
            uidnumber=100010,
            primarygroup=100020,
        )
        self.assertEqual(res1.uidnumber, 100010)
        self.assertEqual(res1.primarygroup, 100020)
        ou1.refresh_from_db()
        self.assertEqual(ou1.backend_metadata["loginShell"], "/bin/zsh")
        self.assertEqual(ou1.backend_metadata["homeDir"], "/custom/alice")

        # Valid UID + conflicting GID must roll back the UID allocation too.
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.set_posix_attributes(
                offering_user=ou2,
                uidnumber=100011,
                primarygroup=100020,
            )
        self.assertIn("primarygroup", ctx.exception.detail)
        ou2.refresh_from_db()
        self.assertNotIn("uidnumber", ou2.backend_metadata or {})

    def test_update_provider_account_derives_home_dir_and_propagates(self):
        provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer,
            account_options={"homedir_prefix": "/home/prov/"},
        )
        account = factories.ServiceProviderAccountFactory(
            service_provider=provider,
            user=self.user,
            username="alice",
            backend_metadata={"homeDir": "/home/prov/alice"},
        )
        backed = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username="alice",
            service_provider_account=account,
            backend_metadata={"homeDir": "/home/prov/alice"},
        )

        updated = accounts_services.update_provider_account(
            account=account,
            updates={"username": "alice_new"},
            actor=self.fixture.staff,
        )
        self.assertEqual(updated.username, "alice_new")
        self.assertEqual(updated.backend_metadata["homeDir"], "/home/prov/alice_new")
        backed.refresh_from_db()
        self.assertEqual(backed.username, "alice_new")
        self.assertEqual(backed.backend_metadata["homeDir"], "/home/prov/alice_new")

    def test_refresh_offering_usernames_updates_unbacked_only(self):
        self.offering.plugin_options["username_generation_policy"] = "waldur_username"
        self.offering.save()
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="outdated"
        )
        restricted = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=structure_factories.UserFactory(),
            username="keep_me",
            is_restricted=True,
        )

        count = accounts_services.refresh_offering_usernames(offering=self.offering)
        self.assertEqual(count, 1)
        ou.refresh_from_db()
        restricted.refresh_from_db()
        self.assertEqual(ou.username, self.user.username)
        self.assertEqual(restricted.username, "keep_me")


class ProviderUsernameAndCourseAccountServicesTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.offering.plugin_options = {
            **self.fixture.offering.plugin_options,
            "service_provider_can_create_offering_user": True,
        }
        self.fixture.offering.save()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()

    def test_set_provider_username_creates_offering_user_and_rejects_unknown_user(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.set_provider_username(
                service_provider=self.fixture.service_provider,
                user_uuid=uuid.uuid4(),
                username="jdoe",
            )

        updated = accounts_services.set_provider_username(
            service_provider=self.fixture.service_provider,
            user_uuid=self.fixture.admin.uuid,
            username="jdoe",
            actor=self.fixture.staff,
        )
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].username, "jdoe")
        self.assertEqual(updated[0].state, OfferingUserStates.OK)

    def test_course_accounts_bulk_deduplicates_skips_existing_and_schedules_tasks(self):
        self.fixture.project.kind = ProjectKind.COURSE
        self.fixture.project.end_date = datetime.date(2030, 1, 1)
        self.fixture.project.save(update_fields=["kind", "end_date"])
        factories.CourseAccountFactory(
            project=self.fixture.project, email="existing@example.com"
        )
        with (
            mock.patch.object(
                accounts_tasks.create_course_account_task, "delay"
            ) as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = accounts_services.create_course_accounts_bulk(
                project=self.fixture.project,
                course_accounts=[
                    {"email": "EXISTING@example.com", "description": "skip"},
                    {"email": "new1@example.com", "description": "first"},
                    {"email": "New1@Example.com", "description": "dup"},
                    {"email": "new2@example.com", "description": "second"},
                ],
                owner_username=self.fixture.staff.username,
            )

        self.assertEqual(
            [a.email for a in created], ["new1@example.com", "new2@example.com"]
        )
        self.assertTrue(all(a.state == CourseAccountState.PENDING for a in created))
        self.assertEqual(mock_delay.call_count, 2)

    def test_request_course_account_closure_rechecks_state_under_lock(self):
        account = factories.CourseAccountFactory(
            project=self.fixture.project,
            user=self.fixture.admin,
            state=CourseAccountState.OK,
        )
        # A concurrent close has already finished since the view read the row.
        accounts_models.CourseAccount.objects.filter(pk=account.pk).update(
            state=CourseAccountState.CLOSED
        )
        with (
            mock.patch.object(
                accounts_tasks.close_course_account_task, "delay"
            ) as mock_close,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with self.assertRaises(IncorrectStateException):
                accounts_services.request_course_account_closure(course_account=account)
        mock_close.assert_not_called()
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)

    def test_request_course_account_closure_and_retry_dispatch_expected_tasks(self):
        account = factories.CourseAccountFactory(
            project=self.fixture.project,
            user=self.fixture.admin,
            state=CourseAccountState.OK,
        )
        with (
            mock.patch.object(
                accounts_tasks.close_course_account_task, "delay"
            ) as mock_close,
            self.captureOnCommitCallbacks(execute=True),
        ):
            closed = accounts_services.request_course_account_closure(
                course_account=account
            )
        self.assertEqual(closed.state, CourseAccountState.PENDING)
        mock_close.assert_called_once_with(account.uuid.hex)

        # Failed close (user is set) retries close task.
        accounts_models.CourseAccount.objects.filter(pk=account.pk).update(
            state=CourseAccountState.ERRED
        )
        with (
            mock.patch.object(
                accounts_tasks.close_course_account_task, "delay"
            ) as mock_close,
            self.captureOnCommitCallbacks(execute=True),
        ):
            retried = accounts_services.retry_course_account(
                course_account=account, owner_username=self.fixture.staff.username
            )
        self.assertEqual(retried.state, CourseAccountState.PENDING)
        mock_close.assert_called_once_with(account.uuid.hex)

        # Failed create (user is None) retries create task.
        uncreated = factories.CourseAccountFactory(
            project=self.fixture.project,
            user=None,
            email="uncreated@example.com",
            state=CourseAccountState.ERRED,
        )
        with (
            mock.patch.object(
                accounts_tasks.create_course_account_task, "delay"
            ) as mock_create,
            self.captureOnCommitCallbacks(execute=True),
        ):
            retried_create = accounts_services.retry_course_account(
                course_account=uncreated, owner_username=self.fixture.staff.username
            )
        self.assertEqual(retried_create.state, CourseAccountState.PENDING)
        mock_create.assert_called_once_with(
            uncreated.uuid.hex, self.fixture.staff.username
        )


class AccountServicesAuditFixesTest(TestCase):
    """Regression tests for defects identified in #1695."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.provider = self.fixture.service_provider
        self.offering = self.fixture.offering
        self.offering.state = OfferingStates.ACTIVE
        self.offering.plugin_options = {
            **(self.offering.plugin_options or {}),
            "service_provider_can_create_offering_user": True,
            "homedir_prefix": "/home/hpc/",
        }
        self.offering.save()
        self.user = structure_factories.UserFactory()

    def test_pending_account_linking_emits_updated_event_with_feed_scopes(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username="",
            state=OfferingUserStates.CREATING,
        )
        logging_models.Event.objects.all().delete()

        accounts_services.set_offering_user_pending_account_linking(
            offering_user=ou,
            comment="Link your account",
        )

        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type=EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED.value
            ).exists()
        )
        transition_event = logging_models.Event.objects.get(
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED.value,
            message__contains="pending account linking",
        )
        feed_scope_ids = set(
            logging_models.Feed.objects.filter(event=transition_event).values_list(
                "object_id", flat=True
            )
        )
        self.assertIn(self.offering.id, feed_scope_ids)
        self.assertIn(self.offering.customer.id, feed_scope_ids)

    def test_restriction_and_initial_password_events_populate_feed_scopes(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        logging_models.Event.objects.all().delete()

        accounts_services.set_offering_user_restricted(
            offering_user=ou, is_restricted=True
        )
        accounts_services.set_initial_password(
            offering_user=ou, password="s3cr3t-password", derived_for="alice"
        )
        self.assertTrue(accounts_services.clear_initial_password(offering_user=ou))

        for event_type in (
            EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED,
            EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_SET,
            EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_CLEARED,
        ):
            event = logging_models.Event.objects.get(event_type=event_type.value)
            feed_scope_ids = set(
                logging_models.Feed.objects.filter(event=event).values_list(
                    "object_id", flat=True
                )
            )
            self.assertIn(self.offering.id, feed_scope_ids)
            self.assertIn(self.offering.customer.id, feed_scope_ids)

    def test_update_offering_user_enforces_allowlist_and_single_save(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.update_offering_user(
                offering_user=ou,
                updates={"state": OfferingUserStates.DELETED},
            )
        self.assertIn("state", ctx.exception.detail)

        save_calls: list[int] = []

        def on_save(sender, instance, **kwargs):
            if instance.pk == ou.pk:
                save_calls.append(instance.pk)

        post_save.connect(on_save, sender=accounts_models.OfferingUser)
        try:
            updated = accounts_services.update_offering_user(
                offering_user=ou, updates={"username": "alice_renamed"}
            )
        finally:
            post_save.disconnect(on_save, sender=accounts_models.OfferingUser)

        self.assertEqual(len(save_calls), 1)
        self.assertEqual(updated.username, "alice_renamed")
        self.assertEqual(updated.backend_metadata["homeDir"], "/home/hpc/alice_renamed")

    def test_update_provider_account_enforces_allowlist_uniqueness_and_single_save(
        self,
    ):
        self.provider.account_options["homedir_prefix"] = "/home/prov/"
        self.provider.save()
        other = factories.ServiceProviderAccountFactory(
            service_provider=self.provider, username="TakenName"
        )
        account = factories.ServiceProviderAccountFactory(
            service_provider=self.provider,
            user=self.user,
            username="alice",
            backend_metadata={"homeDir": "/home/prov/alice"},
        )

        # Disallowed field rejected.
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.update_provider_account(
                account=account, updates={"state": OfferingUserStates.DELETED}
            )
        self.assertIn("state", ctx.exception.detail)

        # Case-insensitive duplicate rejected under lock.
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.update_provider_account(
                account=account, updates={"username": other.username.lower()}
            )
        self.assertIn("username", ctx.exception.detail)

        # Single save on rename + homeDir derivation.
        save_calls: list[int] = []

        def on_save(sender, instance, **kwargs):
            if instance.pk == account.pk:
                save_calls.append(instance.pk)

        post_save.connect(on_save, sender=accounts_models.ServiceProviderAccount)
        try:
            updated = accounts_services.update_provider_account(
                account=account, updates={"username": "alice2"}
            )
        finally:
            post_save.disconnect(on_save, sender=accounts_models.ServiceProviderAccount)

        self.assertEqual(len(save_calls), 1)
        self.assertEqual(updated.backend_metadata["homeDir"], "/home/prov/alice2")

    def test_set_posix_attributes_projects_onto_provider_backed_sibling_and_handles_stale_parent(
        self,
    ):
        factories.PosixIdPoolFactory(
            service_provider=self.provider,
            min_uid=100000,
            max_uid=100100,
            next_uid=100000,
            min_gid=200000,
            max_gid=200100,
            next_gid=200000,
        )
        unbacked_offering = self.offering
        backed_offering = factories.OfferingFactory(
            customer=self.provider.customer,
            state=OfferingStates.ACTIVE,
            plugin_options={"account_scope": AccountScopes.PROVIDER},
        )
        provider_account = factories.ServiceProviderAccountFactory(
            service_provider=self.provider,
            user=self.user,
            username="alice",
            backend_metadata={"uidnumber": 100001, "primarygroup": 200001},
        )
        backed_ou = accounts_models.OfferingUser.objects.create(
            offering=backed_offering,
            user=self.user,
            service_provider_account=provider_account,
        )
        unbacked_ou = accounts_models.OfferingUser.objects.create(
            offering=unbacked_offering,
            user=self.user,
            username="alice",
        )

        # Pinning on unbacked_ou must project onto backed_ou through its ServiceProviderAccount
        # rather than failing in OfferingUser._refuse_delegated_write().
        res = accounts_services.set_posix_attributes(
            offering_user=unbacked_ou,
            uidnumber=100050,
            primarygroup=200050,
        )
        self.assertEqual(res.uidnumber, 100050)
        self.assertEqual(res.primarygroup, 200050)
        provider_account.refresh_from_db()
        backed_ou.refresh_from_db()
        self.assertEqual(provider_account.backend_metadata["uidnumber"], 100050)
        self.assertEqual(provider_account.backend_metadata["primarygroup"], 200050)
        self.assertEqual(backed_ou.backend_metadata["uidnumber"], 100050)
        self.assertEqual(backed_ou.backend_metadata["primarygroup"], 200050)

        # Stale in-memory offering_user (service_provider_account_id=None while DB is backed)
        # still locks parent first and writes through to parent cleanly.
        stale_backed = accounts_models.OfferingUser.objects.get(pk=backed_ou.pk)
        stale_backed.service_provider_account = None
        stale_backed.backend_metadata = {"uidnumber": 999999}
        accounts_services.set_posix_attributes(
            offering_user=stale_backed,
            login_shell="/bin/zsh",
        )
        provider_account.refresh_from_db()
        self.assertEqual(provider_account.backend_metadata["loginShell"], "/bin/zsh")
        self.assertEqual(provider_account.backend_metadata["uidnumber"], 100050)

        # Deleted offering user is refused.
        accounts_models.OfferingUser.objects.filter(pk=unbacked_ou.pk).update(
            state=OfferingUserStates.DELETED
        )
        with self.assertRaises(IncorrectStateException):
            accounts_services.set_posix_attributes(
                offering_user=unbacked_ou, login_shell="/bin/sh"
            )

    def test_empty_password_invalid_runtime_state_and_noop_comments(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.set_initial_password(offering_user=ou, password="")
        self.assertIn("password", ctx.exception.detail)

        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.update_offering_user_runtime_state(
                offering_user=ou, runtime_state="nonexistent_state"
            )
        self.assertIn("runtime_state", ctx.exception.detail)

        with self.assertNoLogs(
            "waldur_mastermind.marketplace.accounts.services", level=logging.INFO
        ):
            accounts_services.update_offering_user_comments(offering_user=ou)

    def test_set_provider_username_refuses_provider_scope_without_creating_rows(self):
        self.provider.account_options["account_scope"] = AccountScopes.PROVIDER
        self.provider.save()
        self.fixture.resource.state = ResourceStates.OK
        self.fixture.resource.save()
        admin = self.fixture.admin
        # Clear rows created eagerly by the role_granted signal on fixture.admin.
        accounts_models.OfferingUser.objects.filter(
            offering=self.offering, user=admin
        ).delete()
        accounts_models.ServiceProviderAccount.objects.filter(
            service_provider=self.provider, user=admin
        ).delete()
        logging_models.Event.objects.all().delete()

        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.set_provider_username(
                service_provider=self.provider,
                user_uuid=admin.uuid,
                username="jdoe",
            )

        self.assertFalse(
            accounts_models.ServiceProviderAccount.objects.filter(
                service_provider=self.provider, user=admin
            ).exists()
        )
        self.assertFalse(
            accounts_models.OfferingUser.objects.filter(
                offering=self.offering, user=admin
            ).exists()
        )
        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type=EventType.MARKETPLACE_OFFERING_USER_CREATED.value
            ).exists()
        )

    def test_refresh_offering_usernames_checks_state_skips_deleted_and_updates_homedir(
        self,
    ):
        self.offering.plugin_options["username_generation_policy"] = "waldur_username"
        self.offering.save()

        live_ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username="old_name",
            backend_metadata={"homeDir": "/home/hpc/old_name"},
        )
        deleted_user = structure_factories.UserFactory()
        deleted_ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=deleted_user,
            username="keep_deleted",
            state=OfferingUserStates.DELETED,
        )

        count = accounts_services.refresh_offering_usernames(offering=self.offering)
        self.assertEqual(count, 1)

        live_ou.refresh_from_db()
        deleted_ou.refresh_from_db()
        self.assertEqual(live_ou.username, self.user.username)
        self.assertEqual(
            live_ou.backend_metadata["homeDir"], f"/home/hpc/{self.user.username}"
        )
        self.assertEqual(deleted_ou.username, "keep_deleted")

        self.offering.state = OfferingStates.PAUSED
        self.offering.save(update_fields=["state"])
        with self.assertRaises(IncorrectStateException):
            accounts_services.refresh_offering_usernames(offering=self.offering)

    def test_create_course_accounts_bulk_validates_project_invariants_under_lock(self):
        # Default (non-course) project rejected.
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.create_course_accounts_bulk(
                project=self.fixture.project,
                course_accounts=[{"email": "a@example.com"}],
                owner_username=self.fixture.staff.username,
            )

        # Course project without end_date rejected.
        self.fixture.project.kind = ProjectKind.COURSE
        self.fixture.project.end_date = None
        self.fixture.project.save(update_fields=["kind", "end_date"])
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.create_course_accounts_bulk(
                project=self.fixture.project,
                course_accounts=[{"email": "a@example.com"}],
                owner_username=self.fixture.staff.username,
            )

    def test_deletion_ack_cascades_only_to_affected_provider_account(self):
        account = factories.ServiceProviderAccountFactory(
            service_provider=self.provider,
            user=self.user,
            state=OfferingUserStates.OK,
        )
        unrelated_account = factories.ServiceProviderAccountFactory(
            user=self.user,
            state=OfferingUserStates.OK,
        )
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username=account.username,
            service_provider_account=account,
            state=OfferingUserStates.DELETING,
        )

        accounts_services.acknowledge_offering_user_deletion(
            offering_user=ou, actor=self.fixture.staff
        )

        account.refresh_from_db()
        unrelated_account.refresh_from_db()
        self.assertEqual(account.state, OfferingUserStates.DELETED)
        self.assertEqual(unrelated_account.state, OfferingUserStates.OK)

    def test_offering_user_serializer_refuses_reparenting_on_update(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering, user=self.user, username="alice"
        )
        other_user = structure_factories.UserFactory()
        other_offering = factories.OfferingFactory(customer=self.provider.customer)
        request = types.SimpleNamespace(
            method="PATCH",
            user=self.fixture.staff,
            query_params=QueryDict(),
            build_absolute_uri=lambda x: x,
        )

        serializer = accounts_serializers.OfferingUserSerializer(
            instance=ou,
            data={"user": structure_factories.UserFactory.get_url(other_user)},
            partial=True,
            context={"request": request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("user", serializer.errors)

        serializer = accounts_serializers.OfferingUserSerializer(
            instance=ou,
            data={"offering": factories.OfferingFactory.get_url(other_offering)},
            partial=True,
            context={"request": request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("offering", serializer.errors)

        # Passing the existing user/offering unchanged (e.g. PUT) is accepted
        # and stripped before delegating to update_offering_user.
        serializer = accounts_serializers.OfferingUserSerializer(
            instance=ou,
            data={
                "user": structure_factories.UserFactory.get_url(self.user),
                "offering": factories.OfferingFactory.get_url(self.offering),
                "username": "alice_put",
            },
            partial=True,
            context={"request": request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(set(serializer.validated_data.keys()), {"username"})
        updated = serializer.save()
        self.assertEqual(updated.username, "alice_put")

    def test_update_offering_user_refuses_backed_username_and_skips_homedir_when_posix_disabled(
        self,
    ):
        provider_account = factories.ServiceProviderAccountFactory(
            service_provider=self.provider, user=self.user, username="alice"
        )
        backed = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            service_provider_account=provider_account,
        )
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            accounts_services.update_offering_user(
                offering_user=backed, updates={"username": "bob"}
            )
        self.assertIn("username", ctx.exception.detail)

        username_only = factories.OfferingFactory(
            customer=self.provider.customer,
            state=OfferingStates.ACTIVE,
            plugin_options={
                "enable_posix_account": False,
                "username_generation_policy": "waldur_username",
            },
        )
        ou = accounts_models.OfferingUser.objects.create(
            offering=username_only, user=self.user, username="old_name"
        )
        updated = accounts_services.update_offering_user(
            offering_user=ou, updates={"username": "manual_name"}
        )
        self.assertNotIn("homeDir", updated.backend_metadata or {})

        # refresh_offering_usernames also leaves homeDir absent when POSIX is disabled.
        count = accounts_services.refresh_offering_usernames(offering=username_only)
        self.assertEqual(count, 1)
        ou.refresh_from_db()
        self.assertEqual(ou.username, self.user.username)
        self.assertNotIn("homeDir", ou.backend_metadata or {})

    def test_set_offering_user_restricted_noop_skips_audit_event(self):
        ou = accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            username="alice",
            is_restricted=False,
        )
        logging_models.Event.objects.all().delete()
        accounts_services.set_offering_user_restricted(
            offering_user=ou, is_restricted=False
        )
        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type=EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED.value
            ).exists()
        )

    def test_create_course_accounts_bulk_handles_null_description_and_deleted_project(
        self,
    ):
        self.fixture.project.kind = ProjectKind.COURSE
        self.fixture.project.end_date = datetime.date(2030, 1, 1)
        self.fixture.project.save(update_fields=["kind", "end_date"])

        with (
            mock.patch.object(accounts_tasks.create_course_account_task, "delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = accounts_services.create_course_accounts_bulk(
                project=self.fixture.project,
                course_accounts=[{"email": "student@example.com", "description": None}],
                owner_username=self.fixture.staff.username,
            )
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].description, "")

        # Soft-deleted project is rejected under lock.
        self.fixture.project.is_removed = True
        self.fixture.project.save(update_fields=["is_removed"])
        with self.assertRaises(rf_exceptions.ValidationError):
            accounts_services.create_course_accounts_bulk(
                project=self.fixture.project,
                course_accounts=[{"email": "other@example.com"}],
                owner_username=self.fixture.staff.username,
            )

    def test_set_provider_username_preserves_custom_homedir_on_existing_account(self):
        self.fixture.resource.state = ResourceStates.OK
        self.fixture.resource.save()
        admin = self.fixture.admin
        ou, _ = accounts_models.OfferingUser.objects.get_or_create(
            offering=self.offering,
            user=admin,
            defaults={"username": "old_name"},
        )
        ou.username = "old_name"
        ou.backend_metadata = {"homeDir": "/custom/admin"}
        ou.save()

        updated = accounts_services.set_provider_username(
            service_provider=self.provider,
            user_uuid=admin.uuid,
            username="new_name",
            actor=self.fixture.staff,
        )
        self.assertEqual(len(updated), 1)
        ou.refresh_from_db()
        self.assertEqual(ou.username, "new_name")
        self.assertEqual(ou.backend_metadata["homeDir"], "/custom/admin")

    def test_request_provider_account_deletion_prefilter_only_deletes_unreferenced_accounts(
        self,
    ):
        live_provider = factories.ServiceProviderFactory()
        live_offering = factories.OfferingFactory(customer=live_provider.customer)
        live_account = factories.ServiceProviderAccountFactory(
            service_provider=live_provider,
            user=self.user,
            state=OfferingUserStates.OK,
        )
        accounts_models.OfferingUser.objects.create(
            offering=live_offering,
            user=self.user,
            service_provider_account=live_account,
            state=OfferingUserStates.OK,
        )

        deletable_account = factories.ServiceProviderAccountFactory(
            service_provider=self.provider,
            user=self.user,
            state=OfferingUserStates.OK,
        )
        accounts_models.OfferingUser.objects.create(
            offering=self.offering,
            user=self.user,
            service_provider_account=deletable_account,
            state=OfferingUserStates.DELETED,
        )

        accounts_tasks.request_provider_account_deletion_for_user(self.user)

        live_account.refresh_from_db()
        deletable_account.refresh_from_db()
        self.assertEqual(live_account.state, OfferingUserStates.OK)
        self.assertEqual(deletable_account.state, OfferingUserStates.DELETED)
