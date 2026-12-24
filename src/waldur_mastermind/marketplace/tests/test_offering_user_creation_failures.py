"""One account that cannot be created must not stop the others."""

import datetime
import importlib
from typing import Any, cast
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps as django_apps
from django.core.cache import cache
from django.db import IntegrityError, OperationalError
from django.utils import timezone
from rest_framework.test import APITestCase

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    SCRIPT_OFFERING,
    SITE_AGENT_OFFERING,
    ResourceStates,
)
from waldur_mastermind.marketplace.posix.ids import PosixIdPoolExhausted
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace_site_agent import tasks as site_agent_tasks

PLUGIN_OPTIONS = {
    "service_provider_can_create_offering_user": True,
    "username_generation_policy": "waldur_username",
}
CREATE_OFFERING_USER = (
    "waldur_mastermind.marketplace.accounts.utils.create_offering_user"
)


class OfferingUserCreationFailureTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.offering.type = SITE_AGENT_OFFERING
        self.offering.plugin_options = dict(PLUGIN_OPTIONS)
        self.offering.save()
        self.project = self.fixture.project
        self.resource = factories.ResourceFactory(
            offering=self.offering, project=self.project, state=ResourceStates.OK
        )
        # Usernames sort the broken user first, so the daily set and the
        # project's member list both reach it before the healthy one.
        self.broken_user = structure_factories.UserFactory(username="aaa_broken")
        self.healthy_user = structure_factories.UserFactory(username="zzz_healthy")
        for user in (self.broken_user, self.healthy_user):
            self.project.add_user(user, ProjectRole.MEMBER)

    def _fail_for(self, user, exc):
        """A create_offering_user that raises ``exc`` for ``user`` only."""
        real = accounts_utils.create_offering_user

        def create(target_user, offering, *args, **kwargs):
            if target_user == user:
                raise exc
            return real(target_user, offering, *args, **kwargs)

        return mock.patch(CREATE_OFFERING_USER, side_effect=create)

    def _account(self, user, offering=None):
        return marketplace_models.OfferingUser.objects.filter(
            user=user, offering=offering or self.offering
        ).first()

    def _failure_events(self):
        return Event.objects.filter(
            event_type=EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED
        )

    # --- daily sync -------------------------------------------------------

    def test_daily_sync_creates_the_others_when_one_account_fails(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertRaises(accounts_utils.OfferingUserSyncError) as ctx:
                accounts_utils.user_offerings_mapping([self.offering])

        self.assertNotIsInstance(
            ctx.exception, accounts_utils.TransientOfferingUserSyncError
        )
        self.assertIsNone(self._account(self.broken_user))
        account = self._account(self.healthy_user)
        self.assertIsNotNone(account)
        self.assertEqual(account.username, "zzz_healthy")

    def test_a_database_error_on_one_account_does_not_break_the_next(self):
        # A real IntegrityError aborts the surrounding transaction; without a
        # transaction per account every later query would fail too.
        def duplicate_row(user, offering, *args, **kwargs):
            marketplace_models.OfferingUser.objects.create(user=user, offering=offering)
            marketplace_models.OfferingUser.objects.create(user=user, offering=offering)

        real = accounts_utils.create_offering_user

        def create(user, offering, *args, **kwargs):
            if user == self.broken_user:
                return duplicate_row(user, offering)
            return real(user, offering, *args, **kwargs)

        with mock.patch(CREATE_OFFERING_USER, side_effect=create):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_utils.user_offerings_mapping([self.offering])

        # The broken account's partial write was rolled back with its pair.
        self.assertIsNone(self._account(self.broken_user))
        self.assertIsNotNone(self._account(self.healthy_user))
        # Postgres's DETAIL (constraint name, primary keys) stays in the log.
        message = self._failure_events().get().message
        self.assertNotIn("DETAIL", message)
        self.assertNotIn("_uniq", message)
        self.assertIn("unexpected error", message)

    def test_daily_sync_logs_each_failure_with_user_and_offering(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertLogs(accounts_utils.logger, level="ERROR") as logs:
                with self.assertRaises(accounts_utils.OfferingUserSyncError):
                    accounts_utils.user_offerings_mapping([self.offering])

        output = "\n".join(logs.output)
        self.assertIn(self.broken_user.uuid.hex, output)
        self.assertIn(self.offering.uuid.hex, output)
        self.assertIn("PosixIdPoolExhausted", output)

    def test_daily_sync_without_failures_does_not_raise(self):
        accounts_utils.user_offerings_mapping([self.offering])
        self.assertIsNotNone(self._account(self.broken_user))
        self.assertIsNotNone(self._account(self.healthy_user))
        self.assertFalse(self._failure_events().exists())

    # --- reporting --------------------------------------------------------

    def test_a_failure_is_reported_to_the_provider_once_a_day(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            for _ in range(2):
                with self.assertRaises(accounts_utils.OfferingUserSyncError):
                    accounts_utils.user_offerings_mapping([self.offering])

        events = self._failure_events()
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertIn("aaa_broken", event.message)
        self.assertIn("UID/GID pool is exhausted", event.message)
        self.assertNotIn("pool is full", event.message)
        self.assertEqual(event.context["offering_uuid"], self.offering.uuid.hex)
        self.assertEqual(event.context["user_uuid"], self.broken_user.uuid.hex)

    def test_a_failed_report_is_retried_by_the_next_run(self):
        real_emit = accounts_utils.event_logger.emit
        calls = {"n": 0}

        def emit(*args, **kwargs):
            # Only the failure report; the healthy account's own events pass.
            if kwargs.get("event_type") == (
                EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED
            ):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("event store unavailable")
            return real_emit(*args, **kwargs)

        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with mock.patch.object(
                accounts_utils.event_logger, "emit", side_effect=emit
            ):
                for _ in range(2):
                    with self.assertRaises(accounts_utils.OfferingUserSyncError):
                        accounts_utils.user_offerings_mapping([self.offering])

        self.assertEqual(calls["n"], 2)
        self.assertEqual(self._failure_events().count(), 1)

    def test_soft_time_limit_stops_the_run_without_reporting(self):
        with self._fail_for(self.broken_user, SoftTimeLimitExceeded()):
            with self.assertRaises(SoftTimeLimitExceeded):
                accounts_utils.user_offerings_mapping([self.offering])

        self.assertFalse(self._failure_events().exists())

    def test_failure_reasons_do_not_carry_the_exception_text(self):
        reason = accounts_utils.account_failure_reason
        self.assertEqual(
            reason(PosixIdPoolExhausted("UID pool 1000-1999 is exhausted")),
            "the offering's UID/GID pool is exhausted",
        )
        clash = IntegrityError(
            'duplicate key value violates unique constraint "'
            f'{accounts_utils.USERNAME_UNIQUE_CONSTRAINT}"\n'
            "DETAIL:  Key (offering_id, username)=(3, alice) already exists."
        )
        self.assertEqual(
            reason(clash), "the username is already taken by another account"
        )
        unexpected = reason(RuntimeError("GET https://internal.example/api failed"))
        self.assertNotIn("internal.example", unexpected)
        self.assertNotIn("RuntimeError", unexpected)

    def test_a_transient_failure_is_retryable_and_not_reported(self):
        with self._fail_for(self.broken_user, OperationalError("connection lost")):
            with self.assertRaises(accounts_utils.TransientOfferingUserSyncError):
                accounts_utils.user_offerings_mapping([self.offering])

        self.assertFalse(self._failure_events().exists())
        self.assertIsNotNone(self._account(self.healthy_user))

    # --- event tasks ------------------------------------------------------

    def _second_offering(self):
        offering = factories.OfferingFactory(
            customer=self.offering.customer,
            type=SITE_AGENT_OFFERING,
            plugin_options=dict(PLUGIN_OPTIONS),
        )
        factories.ResourceFactory(
            offering=offering, project=self.project, state=ResourceStates.OK
        )
        return offering

    def test_role_granted_task_creates_the_other_offerings_when_one_fails(self):
        other_offering = self._second_offering()
        real = accounts_utils.create_offering_user

        def create(user, offering, *args, **kwargs):
            if offering == self.offering:
                raise PosixIdPoolExhausted("pool is full")
            return real(user, offering, *args, **kwargs)

        with mock.patch(CREATE_OFFERING_USER, side_effect=create):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_tasks.create_or_restore_offering_users_for_user(
                    self.healthy_user.uuid.hex, self.project.uuid.hex
                )

        self.assertIsNone(self._account(self.healthy_user))
        self.assertIsNotNone(self._account(self.healthy_user, other_offering))
        self.assertEqual(self._failure_events().count(), 1)

    def test_project_task_creates_the_other_members_when_one_fails(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_tasks.create_or_restore_offering_users_for_project(
                    self.project.uuid.hex
                )

        self.assertIsNone(self._account(self.broken_user))
        self.assertIsNotNone(self._account(self.healthy_user))

    def test_flag_enabled_task_creates_the_other_members_when_one_fails(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_tasks.create_offering_users_for_offering_in_project(
                    self.offering.uuid.hex, self.project.uuid.hex
                )

        self.assertIsNone(self._account(self.broken_user))
        self.assertIsNotNone(self._account(self.healthy_user))
        self.assertEqual(self._failure_events().count(), 1)

    def test_event_tasks_retry_transient_failures_only(self):
        for task in (
            accounts_tasks.create_or_restore_offering_users_for_user,
            accounts_tasks.create_or_restore_offering_users_for_project,
            accounts_tasks.create_offering_users_for_offering_in_project,
        ):
            self.assertEqual(
                tuple(cast(Any, task).autoretry_for),
                (accounts_utils.TransientOfferingUserSyncError,),
                task.name,
            )
            # Five retries span minutes, not the ~31 s of retry_backoff=True.
            self.assertEqual(cast(Any, task).retry_backoff, 30, task.name)
            self.assertEqual(
                cast(Any, task).retry_kwargs, {"max_retries": 5}, task.name
            )
            self.assertFalse(
                issubclass(
                    accounts_utils.OfferingUserSyncError,
                    accounts_utils.TransientOfferingUserSyncError,
                )
            )

    # --- periodic sync covers every offering type with offering users -----

    def test_periodic_sync_creates_accounts_for_every_eligible_type(self):
        for offering_type in (BASIC_OFFERING, SCRIPT_OFFERING, SITE_AGENT_OFFERING):
            with self.subTest(offering_type=offering_type):
                marketplace_models.OfferingUser.objects.filter(
                    offering=self.offering
                ).delete()
                self.offering.type = offering_type
                self.offering.save(update_fields=["type"])

                site_agent_tasks.sync_offering_users()

                self.assertIsNotNone(self._account(self.broken_user))
                self.assertIsNotNone(self._account(self.healthy_user))

    # --- periodic sync selects offerings by their resolved username policy -

    def _sync_creates_accounts(self, offering_policy, provider_policy):
        """Whether the periodic sync creates the members' accounts for the
        given offering and provider username policies (None: not set)."""
        marketplace_models.OfferingUser.objects.filter(offering=self.offering).delete()
        plugin_options = dict(PLUGIN_OPTIONS)
        plugin_options.pop("username_generation_policy")
        if offering_policy:
            plugin_options["username_generation_policy"] = offering_policy
        self.offering.plugin_options = plugin_options
        self.offering.save(update_fields=["plugin_options"])
        provider, _ = marketplace_models.ServiceProvider.objects.get_or_create(
            customer=self.offering.customer
        )
        provider.account_options = (
            {"username_generation_policy": provider_policy} if provider_policy else {}
        )
        provider.save(update_fields=["account_options"])

        site_agent_tasks.sync_offering_users()

        return self._account(self.healthy_user) is not None

    def test_periodic_sync_follows_the_resolved_username_policy(self):
        cases = (
            # (offering policy, provider policy, synced)
            ("service_provider", "waldur_username", False),
            ("waldur_username", "service_provider", True),
            # No policy anywhere: the default, service_provider, applies.
            (None, None, False),
            # Inherited from the provider: the key is absent on the offering.
            (None, "waldur_username", True),
            (None, "service_provider", False),
        )
        for offering_policy, provider_policy, synced in cases:
            with self.subTest(offering=offering_policy, provider=provider_policy):
                self.assertEqual(
                    self._sync_creates_accounts(offering_policy, provider_policy),
                    synced,
                )

    # --- a resource returning to OK catches up on missing accounts ---------

    def _resource(self):
        # The fixture holds a resource of the same offering too: every one of
        # them but this one is put out of the way, so only this one counts.
        marketplace_models.Resource.objects.filter(
            offering=self.offering, project=self.project
        ).exclude(pk=self.resource.pk).update(state=ResourceStates.TERMINATED)
        self.resource.refresh_from_db()
        return self.resource

    def _set_state(self, resource, state):
        resource.state = state
        resource.save(update_fields=["state"])

    def test_resource_back_to_ok_queues_the_missing_accounts(self):
        for previous in (ResourceStates.ERRED, ResourceStates.UPDATING):
            with self.subTest(previous=previous):
                resource = self._resource()
                self._set_state(resource, previous)
                with mock.patch.object(
                    accounts_tasks.create_or_restore_offering_users_for_project,
                    "delay",
                ) as delay:
                    with self.captureOnCommitCallbacks(execute=True):
                        self._set_state(resource, ResourceStates.OK)

                delay.assert_called_once_with(self.project.uuid.hex)

    def test_member_added_while_erred_gets_an_account_once_ok(self):
        resource = self._resource()
        self._set_state(resource, ResourceStates.ERRED)
        # The role-granted task finds no eligible offering while ERRED.
        accounts_tasks.create_or_restore_offering_users_for_user(
            self.healthy_user.uuid.hex, self.project.uuid.hex
        )
        self.assertIsNone(self._account(self.healthy_user))

        with mock.patch.object(
            accounts_tasks.create_or_restore_offering_users_for_project,
            "delay",
            side_effect=accounts_tasks.create_or_restore_offering_users_for_project,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self._set_state(resource, ResourceStates.OK)

        self.assertIsNotNone(self._account(self.healthy_user))

    def test_creating_to_ok_is_left_to_the_creation_signal(self):
        resource = self._resource()
        self._set_state(resource, ResourceStates.CREATING)
        with mock.patch.object(
            accounts_tasks.create_or_restore_offering_users_for_project, "delay"
        ) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                self._set_state(resource, ResourceStates.OK)

        delay.assert_not_called()

    def test_resource_back_to_ok_is_ignored_without_account_creation(self):
        self.offering.plugin_options = {
            **PLUGIN_OPTIONS,
            "service_provider_can_create_offering_user": False,
        }
        self.offering.save(update_fields=["plugin_options"])
        resource = self._resource()
        self._set_state(resource, ResourceStates.ERRED)
        with mock.patch.object(
            accounts_tasks.create_or_restore_offering_users_for_project, "delay"
        ) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                self._set_state(resource, ResourceStates.OK)

        delay.assert_not_called()

    # --- the recorded reason, for the offering's warnings ------------------

    def _failure(self):
        return marketplace_models.AccountCreationFailure.objects.filter(
            offering=self.offering, user=self.broken_user
        ).first()

    def test_every_failure_updates_the_record_though_the_event_is_daily(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_utils.user_offerings_mapping([self.offering])
        failure = self._failure()
        self.assertEqual(failure.reason, "the offering's UID/GID pool is exhausted")
        first_seen = failure.last_failed_at

        clash = IntegrityError(accounts_utils.USERNAME_UNIQUE_CONSTRAINT)
        with self._fail_for(self.broken_user, clash):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_utils.user_offerings_mapping([self.offering])
        failure.refresh_from_db()
        self.assertEqual(
            failure.reason, "the username is already taken by another account"
        )
        self.assertEqual(failure.first_failed_at, first_seen)
        self.assertGreaterEqual(failure.last_failed_at, first_seen)
        # The event stays throttled: one a day, however often the sync retries.
        self.assertEqual(self._failure_events().count(), 1)

    def test_the_record_is_dropped_once_the_account_exists(self):
        with self._fail_for(self.broken_user, PosixIdPoolExhausted("pool is full")):
            with self.assertRaises(accounts_utils.OfferingUserSyncError):
                accounts_utils.user_offerings_mapping([self.offering])
        self.assertIsNotNone(self._failure())

        accounts_utils.user_offerings_mapping([self.offering])
        self.assertIsNotNone(self._account(self.broken_user))
        self.assertIsNone(self._failure())

    def test_failing_to_record_still_reports(self):
        with mock.patch.object(
            marketplace_models.AccountCreationFailure.objects,
            "get_or_create",
            side_effect=OperationalError("table is locked"),
        ):
            accounts_utils.report_account_failure(
                self.broken_user, self.offering, PosixIdPoolExhausted("full")
            )
        self.assertEqual(self._failure_events().count(), 1)


class CopyFailuresFromEventsTest(APITestCase):
    """The migration carries failures already logged over to the new table."""

    def test_latest_event_per_member_still_without_an_account(self):
        fixture = fixtures.MarketplaceFixture()
        offering = fixture.offering
        missing = structure_factories.UserFactory()
        has_account = structure_factories.UserFactory()
        factories.OfferingUserFactory(offering=offering, user=has_account)
        now = timezone.now()
        for user, reason, hours_ago in (
            (missing, "older", 5),
            (missing, "newest", 1),
            (has_account, "no longer relevant", 1),
        ):
            event = Event.objects.create(
                event_type=EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED,
                message="Account could not be created",
                context={
                    "offering_uuid": offering.uuid.hex,
                    "user_uuid": user.uuid.hex,
                    "reason": reason,
                },
            )
            Event.objects.filter(pk=event.pk).update(
                created=now - datetime.timedelta(hours=hours_ago)
            )
        Event.objects.create(
            event_type=EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED,
            message="An offering that is gone",
            context={"offering_uuid": "0" * 32, "user_uuid": missing.uuid.hex},
        )

        migration = importlib.import_module(
            "waldur_mastermind.marketplace.migrations.0344_account_creation_failure"
        )
        migration.copy_failures_from_events(django_apps, None)

        [failure] = marketplace_models.AccountCreationFailure.objects.all()
        self.assertEqual((failure.offering, failure.user), (offering, missing))
        self.assertEqual(failure.reason, "newest")
        self.assertLess(failure.first_failed_at, failure.last_failed_at)
