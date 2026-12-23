"""Migration 0022 stops a remote Waldur's flag records from passing for ours."""

import importlib
from unittest import mock

from django.apps import apps as django_apps
from django.core.cache import cache
from django.db.migrations.state import ProjectState
from django.db.models import QuerySet
from django.test import TestCase

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import REMOTE_OFFERING, ResourceStates
from waldur_mastermind.marketplace.models import Resource
from waldur_mastermind.marketplace.resources.flag_attribution import (
    get_entry,
    records_lift,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import policy_actions
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy
from waldur_mastermind.policy.tests import factories

migration = importlib.import_module(
    "waldur_mastermind.policy.migrations.0022_correct_remote_flag_records"
)

KEY = "_policy_attribution"
FOREIGN = {
    "policy_class": "ProjectEstimatedCostPolicy",
    "policy_uuid": "1" * 32,
    "action": "request_pausing",
}
FOREIGN_STAFF = {"source": "staff", "user_uuid": "2" * 32}


class CorrectRemoteFlagRecordsTest(TestCase):
    def setUp(self):
        cache.clear()
        self.offering = marketplace_factories.OfferingFactory(
            type=REMOTE_OFFERING, plugin_options={"supports_pausing": True}
        )
        self.policy = factories.ProjectEstimatedCostPolicyFactory(
            actions="request_pausing"
        )

    def resource(self, entry, field="paused", offering=None, **values):
        resource = marketplace_factories.ResourceFactory(
            offering=offering or self.offering,
            project=self.policy.scope,
            state=ResourceStates.OK,
        )
        values = {field: True, "attributes": {"size": 1, KEY: {field: entry}}} | values
        Resource.objects.filter(pk=resource.pk).update(**values)
        resource.refresh_from_db()
        return resource

    def migrate(self, resource):
        flags = [getattr(resource, field) for field in migration.LIFT_ACTIONS]
        migration.correct_remote_records(django_apps, None)
        resource.refresh_from_db()
        self.assertEqual(
            [getattr(resource, field) for field in migration.LIFT_ACTIONS], flags
        )
        self.assertEqual(resource.attributes["size"], 1)
        return resource.attributes[KEY]

    def test_a_foreign_request_becomes_a_lift(self):
        for field, action in migration.LIFT_ACTIONS.items():
            with self.subTest(field=field):
                self.assertEqual(
                    self.migrate(self.resource(FOREIGN, field)),
                    {field: {**FOREIGN, "action": action}},
                )

    def test_a_policy_class_that_does_not_exist_is_foreign(self):
        entry = {
            **FOREIGN,
            "policy_class": "NoSuchPolicy",
            "policy_uuid": self.policy.uuid.hex,
        }
        self.assertEqual(
            self.migrate(self.resource(entry)),
            {"paused": {**entry, "action": "reset_pausing"}},
        )

    def test_an_entry_readers_would_ignore_is_replaced_by_one_they_accept(self):
        for changes in (
            {"policy_uuid": "not a uuid"},
            {"policy_uuid": None},
            {"policy_uuid": ["a"]},
            {"policy_class": ["a"]},
            {"timestamp": 5},
        ):
            with self.subTest(changes=changes):
                resource = self.resource({**FOREIGN, **changes})
                self.migrate(resource)
                entry = get_entry(resource, "paused")
                self.assertEqual(entry, {"action": "reset_pausing"})
                self.assertTrue(records_lift(entry))

    def test_a_policy_created_while_it_runs_is_not_foreign(self):
        resource = self.resource(FOREIGN)
        own = dict(FOREIGN)
        lock = QuerySet.select_for_update

        def created_meanwhile(queryset, *args, **kwargs):
            policy = factories.ProjectEstimatedCostPolicyFactory()
            own["policy_uuid"] = policy.uuid.hex
            Resource.objects.filter(pk=resource.pk).update(
                attributes={"size": 1, KEY: {"paused": own}}
            )
            return lock(queryset, *args, **kwargs)

        with mock.patch.object(QuerySet, "select_for_update", created_meanwhile):
            record = self.migrate(resource)
        self.assertNotEqual(own, FOREIGN)
        self.assertEqual(record, {"paused": own})

    def test_a_known_holder_is_recorded(self):
        for entry in (FOREIGN, {**FOREIGN, "action": "reset_pausing"}, FOREIGN_STAFF):
            with self.subTest(entry=entry):
                self.assertEqual(
                    self.migrate(self.resource(entry, paused_by_grace_period=True)),
                    {"paused": {"source": "grace_period"}},
                )
                self.assertEqual(
                    self.migrate(
                        self.resource(entry, usage_limit_restriction="paused")
                    ),
                    {"paused": {"source": "usage_limit"}},
                )

    def test_a_record_for_a_flag_that_is_not_set_is_dropped(self):
        for entry in (FOREIGN, FOREIGN_STAFF):
            with self.subTest(entry=entry):
                self.assertEqual(self.migrate(self.resource(entry, paused=False)), {})

    def test_other_records_are_left(self):
        own = {**FOREIGN, "policy_uuid": self.policy.uuid.hex}
        user = structure_factories.UserFactory()
        for entry in (
            own,
            {**own, "policy_uuid": str(self.policy.uuid)},
            {"source": "staff", "user_uuid": user.uuid.hex},
            {"source": "staff"},
            {"source": "grace_period"},
            FOREIGN_STAFF,
            "not an object",
        ):
            with self.subTest(entry=entry):
                self.assertEqual(self.migrate(self.resource(entry)), {"paused": entry})

    def test_deactivated_staff_are_not_foreign(self):
        user = structure_factories.UserFactory(is_active=False)
        entry = {"source": "staff", "user_uuid": user.uuid.hex}
        historical = ProjectState.from_apps(django_apps).apps
        for apps in (django_apps, historical):
            resource = self.resource(entry, usage_limit_restriction="paused")
            migration.correct_remote_records(apps, None)
            resource.refresh_from_db()
            self.assertEqual(resource.attributes[KEY], {"paused": entry})

    def test_malformed_attributes_are_left(self):
        for attributes in (["x"], [KEY], {KEY: "x"}, {KEY: None}, {KEY: ["paused"]}):
            with self.subTest(attributes=attributes):
                resource = self.resource(FOREIGN, attributes=attributes)
                migration.correct_remote_records(django_apps, None)
                resource.refresh_from_db()
                self.assertEqual(resource.attributes, attributes)

    def test_other_offerings_are_left(self):
        resource = self.resource(
            FOREIGN, offering=marketplace_factories.OfferingFactory()
        )
        self.assertEqual(self.migrate(resource), {"paused": FOREIGN})

    def test_no_policy_lifts_a_pause_with_a_foreign_record(self):
        type(self.policy).objects.filter(pk=self.policy.pk).update(has_fired=True)
        self.policy.refresh_from_db()
        slurm = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=False,
            actions="request_slurm_resource_pausing",
            grace_ratio=0.2,
        )
        resource = self.resource(FOREIGN)
        self.migrate(resource)

        with mock.patch.object(
            SlurmPeriodicUsagePolicy, "get_resource_usage_percentage", return_value=10
        ):
            policy_actions.request_slurm_resource_pausing(slurm)
        self.policy.delete()

        resource.refresh_from_db()
        self.assertTrue(resource.paused)
