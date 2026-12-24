import importlib
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core import serializers as core_serializers
from django.db import connection
from django.utils import timezone
from rest_framework.test import APITestCase
from reversion.models import Revision, Version

from waldur_core.core.models import User
from waldur_core.core.tests.helpers import present, versions_of
from waldur_core.structure.tests import factories

migration: Any = importlib.import_module(
    "waldur_core.core.migrations.0066_backfill_email_changed_at"
)


class FakeSchemaEditor:
    connection = connection


def ago(days):
    return timezone.now() - timedelta(days=days)


class BackfillMixin:
    def run_migration(self):
        User.all_objects.update(email_changed_at=None)
        migration.backfill_email_changed_at(apps, FakeSchemaEditor())

    def make_user(self, **kwargs):
        # Created 30 days ago, with the snapshot taken at creation.
        user = factories.UserFactory(**kwargs)
        for version in versions_of(user):
            version.revision.date_created = ago(30)
            version.revision.save()
        return user

    def change_email(self, user, email, days_ago):
        user.email = email
        user.save()
        version = versions_of(user).first()
        assert version is not None
        version.revision.date_created = ago(days_ago)
        version.revision.save()
        return version.revision.date_created

    def add_baseline(self, user, days_ago):
        """A version as core 0041 took of every account it found."""
        revision = Revision.objects.create(
            date_created=ago(days_ago), comment="Initial version (backfill)"
        )
        Version.objects.create(
            revision=revision,
            content_type=ContentType.objects.get_for_model(User),
            object_id=str(user.pk),
            db="default",
            format="json",
            serialized_data=core_serializers.serialize("json", [user]),
            object_repr=user.username,
        )
        return revision.date_created

    def changed_at(self, user):
        return User.all_objects.get(pk=user.pk).email_changed_at

    @contextmanager
    def small_batches(self):
        originals = migration.BATCH_SIZE, migration.VERSION_BATCH_SIZE
        migration.BATCH_SIZE, migration.VERSION_BATCH_SIZE = 2, 2
        try:
            yield
        finally:
            migration.BATCH_SIZE, migration.VERSION_BATCH_SIZE = originals


class BackfillEmailChangedAtTest(BackfillMixin, APITestCase):
    """The backfill dates when each user took their address from the user's
    django-reversion history, and dates them now where it cannot tell."""

    def test_an_account_with_its_address_since_creation_stays_undated(self):
        user = self.make_user(email="a@example.com")
        user.first_name = "Renamed"
        user.save()

        self.run_migration()

        self.assertIsNone(self.changed_at(user))

    def test_the_last_change_is_dated_by_its_revision(self):
        user = self.make_user(email="a@example.com")
        self.change_email(user, "b@example.com", days_ago=10)
        last = self.change_email(user, "c@example.com", days_ago=5)
        user.first_name = "Renamed"
        user.save()

        self.run_migration()

        self.assertEqual(self.changed_at(user), last)

    def test_returning_to_an_earlier_address_is_dated_by_the_return(self):
        user = self.make_user(email="a@example.com")
        self.change_email(user, "b@example.com", days_ago=10)
        back = self.change_email(user, "a@example.com", days_ago=5)

        self.run_migration()

        self.assertEqual(self.changed_at(user), back)

    def test_a_change_of_case_alone_is_no_change(self):
        user = self.make_user(email="a@example.com")
        self.change_email(user, "A@example.com", days_ago=5)

        self.run_migration()

        self.assertIsNone(self.changed_at(user))

    def test_a_baseline_without_earlier_history_dates_the_address(self):
        # Joined long ago, took the address unrecorded, then got the 0041
        # baseline: the baseline is the earliest that can be vouched for.
        user = factories.UserFactory(email="role@lab.org")
        User.all_objects.filter(pk=user.pk).update(date_joined=ago(900))
        versions_of(user).delete()
        baseline = self.add_baseline(user, days_ago=120)
        user.first_name = "Renamed"
        user.save()

        self.run_migration()

        self.assertEqual(self.changed_at(user), baseline)

    def test_an_account_without_history_is_dated_now(self):
        user = factories.UserFactory(email="a@example.com")
        versions_of(user).delete()
        before = timezone.now()

        self.run_migration()

        self.assertGreaterEqual(self.changed_at(user), before)

    def test_an_address_changed_without_a_version_is_dated_now(self):
        user = self.make_user(email="a@example.com")
        User.all_objects.filter(pk=user.pk).update(email="unrecorded@example.com")
        before = timezone.now()

        self.run_migration()

        self.assertGreaterEqual(self.changed_at(user), before)

    def test_inactive_users_are_backfilled_too(self):
        user = self.make_user(email="a@example.com", is_active=False)
        last = self.change_email(user, "b@example.com", days_ago=3)

        self.run_migration()

        self.assertEqual(self.changed_at(user), last)

    def test_an_unreadable_version_breaks_the_run(self):
        user = self.make_user(email="a@example.com")
        user.first_name = "Renamed"
        user.save()
        later = present(versions_of(user).first()).revision.date_created
        versions_of(user).filter(revision__date_created__lt=later).update(
            serialized_data="not json"
        )

        self.run_migration()

        # The creation snapshot cannot be read: the history is dated from
        # the first readable version.
        self.assertEqual(self.changed_at(user), later)

    def test_users_are_read_in_batches(self):
        users = [self.make_user(email=f"u{i}@example.com") for i in range(3)]
        for user in users:
            versions_of(user).delete()
        with self.small_batches():
            self.run_migration()

        for user in users:
            self.assertIsNotNone(self.changed_at(user))


class BackfillAddressOfAnotherAccountTest(BackfillMixin, APITestCase):
    """A user whose current address another account has, or had in its
    recorded history, is dated at the migration: the mail that account was
    sent there is not the user's."""

    def setUp(self):
        self.holder = self.make_user(email="role@lab.org")

    def assert_dated_at_migration(self, user, before):
        self.assertIsNotNone(self.changed_at(user))
        self.assertGreaterEqual(self.changed_at(user), before)

    def test_another_account_with_the_address_now(self):
        twin = self.make_user(email="twin@lab.org")
        User.all_objects.filter(pk=twin.pk).update(email="ROLE@lab.org")
        twin.refresh_from_db()
        twin.first_name = "Recorded"
        twin.save()
        before = timezone.now()

        self.run_migration()

        self.assert_dated_at_migration(self.holder, before)
        self.assert_dated_at_migration(twin, before)

    def test_another_account_that_had_the_address(self):
        other = self.make_user(email="bob@lab.org")
        self.change_email(other, "Role@Lab.org", days_ago=20)
        self.change_email(other, "bob@lab.org", days_ago=10)
        before = timezone.now()

        self.run_migration()

        self.assert_dated_at_migration(self.holder, before)
        # bob@ was never anyone else's: dated by its own history alone.
        self.assertLess(self.changed_at(other), before)

    def test_a_deleted_account_that_had_the_address(self):
        other = self.make_user(email="bob@lab.org")
        self.change_email(other, "role@lab.org", days_ago=20)
        object_id = str(other.pk)
        other.delete()
        # A deleted account's versions outlive it.
        self.assertTrue(
            Version.objects.all()
            .get_for_model(User)
            .filter(object_id=object_id)
            .exists()
        )
        before = timezone.now()

        with self.small_batches():
            self.run_migration()

        self.assert_dated_at_migration(self.holder, before)

    def test_an_account_in_a_later_batch_counts(self):
        others = [self.make_user(email=f"u{i}@lab.org") for i in range(3)]
        self.change_email(others[-1], "role@lab.org", days_ago=20)
        self.change_email(others[-1], "u2@lab.org", days_ago=10)
        before = timezone.now()

        with self.small_batches():
            self.run_migration()

        self.assert_dated_at_migration(self.holder, before)
        self.assertIsNone(self.changed_at(others[0]))

    def test_the_users_own_history_does_not_count(self):
        self.change_email(self.holder, "old@lab.org", days_ago=20)
        back = self.change_email(self.holder, "role@lab.org", days_ago=10)

        self.run_migration()

        self.assertEqual(self.changed_at(self.holder), back)

    def test_an_address_nobody_else_had_leaves_the_user_undated(self):
        other = self.make_user(email="bob@lab.org")
        self.change_email(other, "carol@lab.org", days_ago=5)

        self.run_migration()

        self.assertIsNone(self.changed_at(self.holder))


class BackfillCentralRecordingTest(BackfillMixin, APITestCase):
    """Changes of the email were recorded on every path only from the core
    0041 baseline on, so no earlier date is trusted once the database has
    one."""

    def make_user_at(self, email, days_ago):
        user = factories.UserFactory(email=email)
        User.all_objects.filter(pk=user.pk).update(date_joined=ago(days_ago))
        for version in versions_of(user):
            version.revision.date_created = ago(days_ago)
            version.revision.save()
        user.refresh_from_db()
        return user

    def test_a_creation_snapshot_before_the_baseline_is_dated_by_it(self):
        # Another account had the address unrecorded and left it before the
        # baseline: no version shows it.
        user = self.make_user_at("role@lab.org", days_ago=240)
        other = self.make_user_at("placeholder@lab.org", days_ago=400)
        versions_of(other).delete()
        User.all_objects.filter(pk=other.pk).update(email="now@lab.org")
        other.refresh_from_db()
        baseline = self.add_baseline(other, days_ago=130)

        self.run_migration()

        self.assertEqual(self.changed_at(user), baseline)

    def test_a_change_before_the_baseline_is_dated_by_it(self):
        user = self.make_user_at("a@lab.org", days_ago=400)
        self.change_email(user, "b@lab.org", days_ago=300)
        baseline = self.add_baseline(user, days_ago=130)

        self.run_migration()

        self.assertEqual(self.changed_at(user), baseline)

    def test_an_account_created_after_the_baseline_stays_undated(self):
        other = self.make_user_at("x@lab.org", days_ago=400)
        self.add_baseline(other, days_ago=130)
        user = self.make_user_at("new@lab.org", days_ago=20)

        self.run_migration()

        self.assertIsNone(self.changed_at(user))

    def test_every_user_gets_the_address_its_date_is_for(self):
        user = self.make_user_at("Mixed@Lab.ORG", days_ago=20)
        User.all_objects.update(email_changed_for="")

        self.run_migration()

        self.assertEqual(
            User.all_objects.get(pk=user.pk).email_changed_for, "mixed@lab.org"
        )
