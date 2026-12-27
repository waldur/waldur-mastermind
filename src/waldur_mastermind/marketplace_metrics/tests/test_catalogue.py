import datetime
import json
from unittest import mock

from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_metrics import (
    admin,
    enums,
    handlers,
    ingest,
    models,
    serializers,
)

from . import factories

DEFINITIONS = "/api/marketplace-metric-definitions/"
OFFERING_METRICS = "/api/marketplace-offering-metrics/"
GOALS = "/api/marketplace-metric-goals/"


class MetricDefinitionTest(test.APITestCase):
    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        self.fixture = structure_fixtures.ProjectFixture()
        self.payload = {
            "key": "support.tickets.resolved",
            "name": "Tickets resolved",
            "unit": "{tickets}",
            "kind": enums.MetricKinds.COUNTER,
            "good_direction": enums.GoodDirections.UP,
            "attribute_keys": ["queue"],
        }

    def create(self, user, **extra):
        self.client.force_authenticate(user)
        return self.client.post(DEFINITIONS, {**self.payload, **extra}, format="json")

    def test_staff_creates_a_global_definition(self):
        response = self.create(self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertIsNone(
            models.MetricDefinition.objects.get(key=self.payload["key"]).owner_customer
        )

    def test_service_provider_manager_creates_and_sees_a_private_definition(self):
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.CREATE_OFFERING)
        provider = marketplace_factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        manager = structure_factories.UserFactory()
        provider.add_user(manager, ServiceProviderRole.MANAGER)

        response = self.create(manager, owner_customer=self.fixture.customer.uuid.hex)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        listed = self.client.get(DEFINITIONS, {"key": self.payload["key"]}).data
        self.assertIn(response.data["uuid"], {item["uuid"] for item in listed})

    def test_provider_owner_creates_a_private_definition(self):
        response = self.create(
            self.fixture.owner, owner_customer=self.fixture.customer.uuid.hex
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_provider_owner_cannot_create_a_global_definition(self):
        response = self.create(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_resource_is_a_reserved_attribute_name(self):
        response = self.create(self.fixture.staff, attribute_keys=["resource"])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("attribute_keys", response.data)

    def test_outsider_cannot_create_a_private_definition_for_a_provider(self):
        response = self.create(
            structure_factories.UserFactory(),
            owner_customer=self.fixture.customer.uuid.hex,
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_key_is_unique_among_global_definitions(self):
        factories.MetricDefinitionFactory(key="support.tickets.resolved")

        response = self.create(self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_malformed_key_is_refused(self):
        response = self.create(self.fixture.staff, key="Tickets Resolved")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_key_cannot_change(self):
        definition = factories.MetricDefinitionFactory()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.patch(
            factories.MetricDefinitionFactory.get_url(definition), {"key": "other.key"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_kind_and_unit_are_locked_once_data_exists(self):
        definition = factories.MetricDefinitionFactory()
        factories.MetricSeriesFactory(
            offering_metric=factories.OfferingMetricFactory(definition=definition)
        )
        self.client.force_authenticate(self.fixture.staff)
        url = factories.MetricDefinitionFactory.get_url(definition)

        for change in ({"kind": enums.MetricKinds.GAUGE}, {"unit": "h"}):
            response = self.client.patch(url, change, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.patch(url, {"name": "Completed courses"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_staff_sets_a_late_data_window_on_a_global_definition(self):
        definition = factories.MetricDefinitionFactory()
        self.client.force_authenticate(self.fixture.staff)
        url = factories.MetricDefinitionFactory.get_url(definition)

        response = self.client.patch(url, {"late_data_days": 35}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["late_data_days"], 35)
        response = self.client.patch(url, {"late_data_days": None}, format="json")
        self.assertIsNone(response.data["late_data_days"])

    def test_an_owner_sets_the_window_on_a_private_definition_only(self):
        private = factories.MetricDefinitionFactory(
            owner_customer=self.fixture.customer
        )
        shared = factories.MetricDefinitionFactory()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            factories.MetricDefinitionFactory.get_url(private),
            {"late_data_days": 35},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(
            factories.MetricDefinitionFactory.get_url(shared),
            {"late_data_days": 35},
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_a_window_must_be_shorter_than_raw_retention(self):
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=30, hourly_days=60
        )

        # The default policy keeps raw points 90 days.
        response = self.create(self.fixture.staff, late_data_days=90)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("late_data_days", response.data)
        response = self.create(
            self.fixture.staff, late_data_days=35, retention_policy=short.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.create(
            self.fixture.staff, late_data_days=29, retention_policy=short.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_moving_a_definition_to_a_shorter_policy_checks_its_window(self):
        definition = factories.MetricDefinitionFactory(late_data_days=35)
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=30, hourly_days=60
        )
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.patch(
            factories.MetricDefinitionFactory.get_url(definition),
            {"retention_policy": short.uuid.hex},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("late_data_days", response.data)

    def test_a_policy_cannot_keep_raw_points_shorter_than_a_window_it_serves(self):
        policy = models.RetentionPolicy.objects.create(
            name="short", raw_days=60, hourly_days=60
        )
        factories.MetricDefinitionFactory(late_data_days=35, retention_policy=policy)
        self.client.force_authenticate(self.fixture.staff)
        url = f"/api/marketplace-metric-retention-policies/{policy.uuid.hex}/"

        response = self.client.patch(url, {"raw_days": 35}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(url, {"raw_days": 36}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_admin_refuses_a_window_as_long_as_raw_retention(self):
        def form(late_data_days):
            return admin.MetricDefinitionForm(
                data={
                    "key": "support.tickets.resolved",
                    "name": "Tickets resolved",
                    "kind": enums.MetricKinds.COUNTER,
                    "good_direction": enums.GoodDirections.UP,
                    "attribute_keys": "[]",
                    "max_attribute_values": 100,
                    "state": enums.DefinitionStates.ACTIVE,
                    "late_data_days": late_data_days,
                }
            )

        # The default policy keeps raw points 90 days.
        refused = form(90)
        self.assertFalse(refused.is_valid())
        self.assertIn("late_data_days", refused.errors)
        accepted = form(35)
        self.assertTrue(accepted.is_valid(), accepted.errors)

    def test_the_admin_refuses_a_policy_shorter_than_a_window_it_serves(self):
        policy = models.RetentionPolicy.objects.create(
            name="short", raw_days=60, hourly_days=60
        )
        factories.MetricDefinitionFactory(late_data_days=35, retention_policy=policy)

        def form(raw_days):
            return admin.RetentionPolicyForm(
                instance=policy,
                data={"name": "short", "raw_days": raw_days, "hourly_days": 60},
            )

        refused = form(35)
        self.assertFalse(refused.is_valid())
        self.assertIn("raw_days", refused.errors)
        accepted = form(36)
        self.assertTrue(accepted.is_valid(), accepted.errors)

    def swap_default_policy_under_a_window(self):
        """A 35-day definition on a default the setting points at a 20-day policy.

        The setting is not validated, so this is reachable without either
        check running.
        """
        policy = models.RetentionPolicy.objects.create(
            name="probe-20d", raw_days=20, hourly_days=60
        )
        definition = factories.MetricDefinitionFactory(late_data_days=35)
        return policy, definition

    @override_config(METRICS_DEFAULT_RETENTION_POLICY="probe-20d")
    def test_a_swapped_default_policy_leaves_unrelated_edits_working(self):
        policy, definition = self.swap_default_policy_under_a_window()
        self.client.force_authenticate(self.fixture.staff)
        url = factories.MetricDefinitionFactory.get_url(definition)

        response = self.client.patch(url, {"name": "Renamed"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(
            f"/api/marketplace-metric-retention-policies/{policy.uuid.hex}/",
            {"raw_days": 20},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Changing the window itself is still checked.
        response = self.client.patch(url, {"late_data_days": 34}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("late_data_days", response.data)

    @override_config(METRICS_DEFAULT_RETENTION_POLICY="probe-20d")
    def test_a_swapped_default_policy_leaves_unrelated_admin_edits_working(self):
        policy, definition = self.swap_default_policy_under_a_window()

        def definition_form(late_data_days):
            return admin.MetricDefinitionForm(
                instance=definition,
                data={
                    "key": definition.key,
                    "name": "Renamed",
                    "kind": definition.kind,
                    "good_direction": definition.good_direction,
                    "attribute_keys": "[]",
                    "max_attribute_values": definition.max_attribute_values,
                    "state": definition.state,
                    "late_data_days": late_data_days,
                },
            )

        renamed = definition_form(35)
        self.assertTrue(renamed.is_valid(), renamed.errors)
        refused = definition_form(34)
        self.assertFalse(refused.is_valid())
        self.assertIn("late_data_days", refused.errors)
        unchanged = admin.RetentionPolicyForm(
            instance=policy,
            data={"name": "probe-20d", "raw_days": 20, "hourly_days": 90},
        )
        self.assertTrue(unchanged.is_valid(), unchanged.errors)

    def test_an_adopted_definition_cannot_be_removed(self):
        definition = factories.OfferingMetricFactory().definition
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.delete(
            factories.MetricDefinitionFactory.get_url(definition)
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_global_definitions_are_visible_and_private_ones_are_not(self):
        factories.MetricDefinitionFactory()
        factories.MetricDefinitionFactory(
            owner_customer=structure_factories.CustomerFactory()
        )
        self.client.force_authenticate(structure_factories.UserFactory())

        # Narrowed to the factory's keys: the seeded packs' definitions are global too.
        response = self.client.get(DEFINITIONS, {"key": "education."})

        self.assertEqual(len(response.data), 1)


class OfferingMetricTest(test.APITestCase):
    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.fixture.customer
        )
        self.definition = factories.MetricDefinitionFactory()

    def adopt(self, user, **extra):
        self.client.force_authenticate(user)
        payload = {
            "offering": self.offering.uuid.hex,
            "definition": self.definition.uuid.hex,
            **extra,
        }
        return self.client.post(OFFERING_METRICS, payload, format="json")

    def test_owner_adopts_a_definition(self):
        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["key"], self.definition.key)

    def test_service_provider_manager_adopts_lists_and_pauses(self):
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        # As the role ships: reporting usage puts its holder on the provider side.
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.SET_RESOURCE_USAGE)
        provider = marketplace_factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        manager = structure_factories.UserFactory()
        provider.add_user(manager, ServiceProviderRole.MANAGER)

        response = self.adopt(manager)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        uuid = response.data["uuid"]
        listed = self.client.get(OFFERING_METRICS).data
        self.assertIn(uuid, {item["uuid"] for item in listed})
        response = self.client.post(f"{OFFERING_METRICS}{uuid}/pause/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_manager_of_another_provider_cannot_adopt(self):
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        manager = structure_factories.UserFactory()
        marketplace_factories.ServiceProviderFactory().add_user(
            manager, ServiceProviderRole.MANAGER
        )

        response = self.adopt(manager)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_offering_manager_adopts_a_definition(self):
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)

        response = self.adopt(manager)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_outsider_cannot_adopt(self):
        response = self.adopt(structure_factories.UserFactory())

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_providers_private_definition_cannot_be_adopted(self):
        self.definition = factories.MetricDefinitionFactory(
            owner_customer=structure_factories.CustomerFactory()
        )

        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_deprecated_definition_cannot_be_adopted(self):
        self.definition.state = enums.DefinitionStates.DEPRECATED
        self.definition.save()

        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_counter_cannot_be_averaged_across_resources(self):
        response = self.adopt(
            self.fixture.owner, project_aggregation=enums.ProjectAggregations.MEAN
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_lifecycle(self):
        offering_metric = factories.OfferingMetricFactory(
            offering=self.offering, definition=self.definition
        )
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingMetricFactory.get_url

        steps = (
            ("pause", status.HTTP_200_OK, enums.OfferingMetricStates.PAUSED),
            ("pause", status.HTTP_409_CONFLICT, enums.OfferingMetricStates.PAUSED),
            ("archive", status.HTTP_200_OK, enums.OfferingMetricStates.ARCHIVED),
            ("resume", status.HTTP_200_OK, enums.OfferingMetricStates.ACTIVE),
        )
        for action, code, state in steps:
            response = self.client.post(url(offering_metric, action))
            self.assertEqual(response.status_code, code, action)
            offering_metric.refresh_from_db()
            self.assertEqual(offering_metric.state, state)

    def test_a_metric_with_data_cannot_be_removed(self):
        offering_metric = factories.OfferingMetricFactory(offering=self.offering)
        factories.MetricSeriesFactory(offering_metric=offering_metric)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.delete(
            factories.OfferingMetricFactory.get_url(offering_metric)
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_a_consuming_project_member_sees_the_metric_unless_archived(self):
        provider_offering = marketplace_factories.OfferingFactory()
        offering_metric = factories.OfferingMetricFactory(offering=provider_offering)
        factories.OfferingMetricFactory()
        marketplace_factories.ResourceFactory(
            offering=provider_offering,
            project=self.fixture.project,
            state=ResourceStates.OK,
        )
        self.client.force_authenticate(self.fixture.member)

        self.assertEqual(len(self.client.get(OFFERING_METRICS).data), 1)

        offering_metric.state = enums.OfferingMetricStates.ARCHIVED
        offering_metric.save()
        self.assertEqual(len(self.client.get(OFFERING_METRICS).data), 0)

    def test_who_sees_the_metric_sees_when_it_last_took_data(self):
        reported_at = timezone.now() - datetime.timedelta(hours=3)
        provider_offering = marketplace_factories.OfferingFactory()
        factories.OfferingMetricFactory(
            offering=provider_offering, last_reported_at=reported_at
        )
        marketplace_factories.ResourceFactory(
            offering=provider_offering,
            project=self.fixture.project,
            state=ResourceStates.OK,
        )
        self.client.force_authenticate(self.fixture.member)

        [item] = self.client.get(OFFERING_METRICS).data

        self.assertEqual(item["last_reported_at"], reported_at)

    def test_last_reported_at_cannot_be_written(self):
        offering_metric = factories.OfferingMetricFactory(offering=self.offering)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            factories.OfferingMetricFactory.get_url(offering_metric),
            {"last_reported_at": timezone.now().isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["last_reported_at"])
        offering_metric.refresh_from_db()
        self.assertIsNone(offering_metric.last_reported_at)

    def test_an_edit_does_not_undo_a_stamp_made_while_it_was_in_flight(self):
        offering_metric = factories.OfferingMetricFactory(offering=self.offering)
        stamped = timezone.now()
        validate = serializers.OfferingMetricSerializer.validate

        def stamp_then_validate(serializer, attrs):
            # Another request commits points after the edit read the row.
            ingest._mark_reported({offering_metric.pk}, stamped)
            return validate(serializer, attrs)

        self.client.force_authenticate(self.fixture.owner)
        with mock.patch.object(
            serializers.OfferingMetricSerializer, "validate", stamp_then_validate
        ):
            response = self.client.patch(
                factories.OfferingMetricFactory.get_url(offering_metric),
                {"display_name": "Completions"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        offering_metric.refresh_from_db()
        self.assertEqual(offering_metric.display_name, "Completions")
        self.assertEqual(offering_metric.last_reported_at, stamped)


class CatalogueIntegrityTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.client.force_authenticate(self.fixture.staff)

    def test_a_second_policy_with_the_same_name_is_refused(self):
        response = self.client.post(
            "/api/marketplace-metric-retention-policies/",
            {"name": "standard", "raw_days": 30, "hourly_days": 60},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_seeding_after_migrate_is_idempotent(self):
        handlers.create_default_retention_policy(sender=None)
        handlers.create_default_retention_policy(sender=None)

        self.assertEqual(
            models.RetentionPolicy.objects.filter(name="standard").count(), 1
        )

    def test_a_definition_averaged_by_an_offering_cannot_become_a_counter(self):
        definition = factories.MetricDefinitionFactory(kind=enums.MetricKinds.GAUGE)
        factories.OfferingMetricFactory(
            definition=definition,
            project_aggregation=enums.ProjectAggregations.MEAN,
        )

        response = self.client.patch(
            factories.MetricDefinitionFactory.get_url(definition),
            {"kind": enums.MetricKinds.COUNTER},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("kind", response.data)

    def test_attribute_keys_are_a_list_in_the_api(self):
        offering_metric = factories.OfferingMetricFactory()

        response = self.client.get(
            factories.OfferingMetricFactory.get_url(offering_metric)
        )

        self.assertEqual(response.data["attribute_keys"], ["course"])


class UnexpectedBodyTest(test.APITestCase):
    """The permission checks read the body before the serializer validates it."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.fixture.customer
        )
        self.definition = factories.MetricDefinitionFactory()
        self.offering_metric = factories.OfferingMetricFactory(offering=self.offering)
        # The seeded packs put global definitions in every test database.
        self.definitions = set(models.MetricDefinition.objects.all())
        # Each is complete but for the field that names what the permission is
        # checked on, so that only this field can get it refused.
        self.payloads = {
            DEFINITIONS: (
                "owner_customer",
                {
                    "key": "support.tickets.resolved",
                    "name": "Tickets resolved",
                    "unit": "{tickets}",
                    "kind": enums.MetricKinds.COUNTER,
                },
            ),
            OFFERING_METRICS: ("offering", {"definition": self.definition.uuid.hex}),
            GOALS: ("offering_metric", {"value": "10"}),
        }

    def post(self, user, url, body):
        self.client.force_authenticate(user)
        # Encoded here: the test client sends no body at all for None.
        return self.client.post(url, json.dumps(body), content_type="application/json")

    def assert_nothing_created(self):
        self.assertEqual(set(models.MetricDefinition.objects.all()), self.definitions)
        self.assertEqual(
            list(models.OfferingMetric.objects.all()), [self.offering_metric]
        )
        self.assertFalse(models.MetricGoal.objects.exists())

    def test_a_body_that_is_not_an_object_is_refused(self):
        users = {
            "outsider": structure_factories.UserFactory(),
            "owner": self.fixture.owner,
            "staff": self.fixture.staff,
        }
        for url, (field, payload) in self.payloads.items():
            bodies = ([], [{**payload, field: None}], "text", "", 1, 0, True, None)
            for name, user in users.items():
                for body in bodies:
                    with self.subTest(url=url, user=name, body=body):
                        response = self.post(user, url, body)

                        self.assertEqual(
                            response.status_code,
                            status.HTTP_400_BAD_REQUEST,
                            response.data,
                        )
        self.assert_nothing_created()

    def test_a_malformed_reference_does_not_pass_the_permission_check(self):
        for url, (field, payload) in self.payloads.items():
            for value in ([], ["x"], {}, {"uuid": "x"}, "x", 0, 1, False, True):
                for user in (structure_factories.UserFactory(), self.fixture.owner):
                    with self.subTest(url=url, value=value):
                        response = self.post(user, url, {**payload, field: value})

                        self.assertEqual(
                            response.status_code,
                            status.HTTP_403_FORBIDDEN,
                            response.data,
                        )
        self.assert_nothing_created()

    def test_a_malformed_reference_from_staff_is_refused(self):
        for url, (field, payload) in self.payloads.items():
            for value in ([], ["x"], {}, {"uuid": "x"}, "x", 0, 1, False, True):
                with self.subTest(url=url, value=value):
                    response = self.post(
                        self.fixture.staff, url, {**payload, field: value}
                    )

                    # A reference that resolves to nothing is a 403 where the
                    # check looks it up for staff as well.
                    self.assertIn(
                        response.status_code,
                        (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN),
                        response.data,
                    )
        self.assert_nothing_created()

    def test_a_malformed_project_does_not_set_the_offerings_default_goal(self):
        # The owner may set the default goal, so an empty value that is not null
        # gets past the check and is left to the serializer.
        for value, code in (
            ([], status.HTTP_400_BAD_REQUEST),
            ({}, status.HTTP_400_BAD_REQUEST),
            (0, status.HTTP_400_BAD_REQUEST),
            (False, status.HTTP_400_BAD_REQUEST),
            (["x"], status.HTTP_403_FORBIDDEN),
            ({"uuid": "x"}, status.HTTP_403_FORBIDDEN),
        ):
            with self.subTest(value=value):
                response = self.post(
                    self.fixture.owner,
                    GOALS,
                    {
                        "offering_metric": self.offering_metric.uuid.hex,
                        "value": "10",
                        "project": value,
                    },
                )

                self.assertEqual(response.status_code, code, response.data)
        self.assert_nothing_created()
