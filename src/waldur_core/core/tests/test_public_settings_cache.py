from unittest import mock

from django.core.cache import cache
from django.db import connection, transaction
from rest_framework import test

from waldur_core.configuration import registry
from waldur_core.configuration.models import Setting, Source
from waldur_core.core import public_settings_cache, views
from waldur_core.core.models import Feature

FEATURE = "user.ssh_keys"


def write_name(value):
    Setting.objects.set("SITE_NAME", value, source=Source.API)


def write_feature(value):
    Feature.objects.update_or_create(key=FEATURE, defaults={"value": value})


class PublicSettingsCacheTest(test.APITestCase):
    def setUp(self):
        public_settings_cache.drop()
        write_name("Old")
        write_feature(False)

    def get_configuration(self):
        return self.client.get("/api/configuration/").data

    def site_name(self):
        return self.get_configuration()["WALDUR_CORE"]["SITE_NAME"]

    def feature(self):
        return self.get_configuration()["FEATURES"]["user"]["ssh_keys"]

    def hold_commit(self):
        """Hold on_commit callbacks until the block ends, as a transaction does.

        The test settings run them at once.
        """
        self.enterContext(
            mock.patch.object(
                transaction,
                "on_commit",
                lambda func, using=None, robust=False: connection.on_commit(
                    func, robust=robust
                ),
            )
        )
        return self.captureOnCommitCallbacks(execute=True)

    def reads_before_the_commit(self):
        """What a request on another connection reads until the commit."""
        settings = Setting.objects.values_with_defaults()
        features = views.get_feature_values()
        return (
            mock.patch.object(
                type(Setting.objects), "values_with_defaults", lambda _: settings
            ),
            mock.patch.object(views, "get_feature_values", lambda: features),
        )

    def test_the_copy_is_served_until_a_change(self):
        self.assertEqual(self.site_name(), "Old")

        with mock.patch.object(
            type(Setting.objects), "values_with_defaults"
        ) as read_settings:
            self.assertEqual(self.site_name(), "Old")

        read_settings.assert_not_called()

    def test_a_request_between_the_write_and_the_commit_leaves_no_old_values(self):
        old_settings, old_features = self.reads_before_the_commit()
        with self.hold_commit():
            write_name("New")
            write_feature(True)
            with old_settings, old_features:
                self.assertEqual(self.site_name(), "Old")
                self.assertFalse(self.feature())

        self.assertEqual(self.site_name(), "New")
        self.assertTrue(self.feature())

    def test_a_setting_changed_while_a_request_reads_leaves_no_old_values(self):
        read = Setting.objects.values_with_defaults

        def read_then_change(manager):
            values = read()
            write_name("New")
            return values

        with mock.patch.object(
            type(Setting.objects), "values_with_defaults", read_then_change
        ):
            self.assertEqual(self.site_name(), "Old")

        self.assertEqual(self.site_name(), "New")

    def test_a_feature_changed_while_a_request_reads_leaves_no_old_values(self):
        read = views.get_feature_values

        def read_then_change():
            values = read()
            write_feature(True)
            return values

        with mock.patch.object(views, "get_feature_values", read_then_change):
            self.assertFalse(self.feature())

        self.assertTrue(self.feature())

    def test_a_change_outside_a_transaction_is_served_at_once(self):
        self.assertEqual(self.site_name(), "Old")
        self.assertFalse(self.feature())

        write_name("New")
        self.assertEqual(self.site_name(), "New")

        write_feature(True)
        self.assertTrue(self.feature())

    def test_a_deleted_feature_is_served_at_once(self):
        write_feature(True)
        self.assertTrue(self.feature())

        Feature.objects.filter(key=FEATURE).delete()

        self.assertFalse(self.feature())

    def test_a_deleted_setting_is_served_at_once(self):
        self.assertEqual(self.site_name(), "Old")

        Setting.objects.filter(key="SITE_NAME").delete()

        self.assertEqual(self.site_name(), registry.default("SITE_NAME"))

    def test_a_rolled_back_change_leaves_the_served_values(self):
        self.assertEqual(self.site_name(), "Old")
        self.assertFalse(self.feature())

        with mock.patch.object(
            cache, "delete_many", wraps=cache.delete_many
        ) as delete_many:
            with self.hold_commit():
                with self.assertRaises(ZeroDivisionError), transaction.atomic():
                    write_name("New")
                    write_feature(True)
                    raise ZeroDivisionError

        delete_many.assert_not_called()
        self.assertEqual(self.site_name(), "Old")
        self.assertFalse(self.feature())

    def test_multiple_writes_in_a_transaction_drop_once_on_commit(self):
        self.assertEqual(self.site_name(), "Old")

        with mock.patch.object(
            cache, "delete_many", wraps=cache.delete_many
        ) as delete_many:
            with self.hold_commit():
                write_name("First")
                write_name("Second")
                write_feature(True)
                delete_many.assert_not_called()

        delete_many.assert_called_once_with(
            [public_settings_cache.COPY_KEY, public_settings_cache.TOKEN_KEY]
        )
        self.assertEqual(self.site_name(), "Second")
        self.assertTrue(self.feature())

    def test_a_write_after_a_rolled_back_savepoint_still_drops_on_commit(self):
        self.assertEqual(self.site_name(), "Old")

        with self.hold_commit():
            with self.assertRaises(ZeroDivisionError), transaction.atomic():
                write_name("RolledBack")
                raise ZeroDivisionError
            write_name("Committed")

        self.assertEqual(self.site_name(), "Committed")

    def test_a_drop_outside_a_transaction_deletes_at_once(self):
        self.assertEqual(self.site_name(), "Old")

        with (
            mock.patch.object(connection, "in_atomic_block", False),
            mock.patch.object(transaction, "on_commit") as on_commit,
        ):
            public_settings_cache.drop()

        on_commit.assert_not_called()
        self.assertIsNone(cache.get(public_settings_cache.COPY_KEY))
        self.assertIsNone(cache.get(public_settings_cache.TOKEN_KEY))

    def test_entries_carry_a_safety_net_timeout(self):
        with (
            mock.patch.object(cache, "add", wraps=cache.add) as cache_add,
            mock.patch.object(cache, "set", wraps=cache.set) as cache_set,
        ):
            self.assertEqual(self.site_name(), "Old")

        cache_add.assert_called_once_with(
            public_settings_cache.TOKEN_KEY,
            mock.ANY,
            public_settings_cache.CACHE_TIMEOUT,
        )
        cache_set.assert_called_once_with(
            public_settings_cache.COPY_KEY,
            mock.ANY,
            public_settings_cache.CACHE_TIMEOUT,
        )

    def test_a_lost_token_race_does_not_store_an_unmarked_copy(self):
        with (
            mock.patch.object(cache, "add", return_value=False),
            mock.patch.object(cache, "get", return_value=None),
        ):
            self.assertEqual(self.site_name(), "Old")

        self.assertIsNone(cache.get(public_settings_cache.COPY_KEY))

    def test_what_marks_the_copy_is_not_served(self):
        computed = self.get_configuration()

        self.assertEqual(self.get_configuration(), computed)
        self.assertNotIn("CACHE_TOKEN", computed)

    def test_a_copy_stored_by_the_previous_release_is_not_served(self):
        # Pods of both releases share the cache during a rolling upgrade.
        # Prime a current token first so the missing CACHE_TOKEN check is exercised.
        self.assertEqual(self.site_name(), "Old")
        cache.set(
            public_settings_cache.COPY_KEY,
            {"WALDUR_CORE": {"SITE_NAME": "Older"}},
            None,
        )

        self.assertEqual(self.site_name(), "Old")
