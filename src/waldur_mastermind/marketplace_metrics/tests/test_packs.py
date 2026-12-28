from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_metrics import enums, models, packs

from . import factories

PACKS = "/api/marketplace-metric-packs/"
ADOPT_PACK = "/api/marketplace-offering-metrics/adopt_pack/"


class MetricPackCatalogueTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.definitions = factories.MetricDefinitionFactory.create_batch(2)
        self.payload = {
            "key": "lms-engagement",
            "name": "LMS engagement",
            "definitions": [d.uuid.hex for d in self.definitions],
        }

    def test_staff_creates_and_edits_a_pack(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(PACKS, self.payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        pack = models.MetricPack.objects.get(key="lms-engagement")
        self.assertEqual(set(pack.definitions.all()), set(self.definitions))

        response = self.client.patch(
            f"{PACKS}{pack.uuid.hex}/",
            {"name": "Engagement", "definitions": [self.definitions[0].uuid.hex]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        pack.refresh_from_db()
        self.assertEqual(pack.name, "Engagement")
        self.assertEqual(list(pack.definitions.all()), [self.definitions[0]])

    def test_provider_owner_cannot_create_a_pack(self):
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(PACKS, self.payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_any_user_lists_packs_with_their_definitions(self):
        pack = models.MetricPack.objects.create(key="lms-engagement", name="LMS")
        pack.definitions.set(self.definitions)
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.get(PACKS, {"key": "lms-engagement"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            {item["key"] for item in response.data[0]["definition_details"]},
            {d.key for d in self.definitions},
        )

    def test_provider_owner_cannot_edit_or_remove_a_pack(self):
        pack = models.MetricPack.objects.create(key="lms-engagement", name="LMS")
        self.client.force_authenticate(self.fixture.owner)
        url = f"{PACKS}{pack.uuid.hex}/"

        self.assertEqual(
            self.client.patch(url, {"name": "Mine"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(models.MetricPack.objects.filter(pk=pack.pk).exists())

    def test_a_pack_holds_global_definitions_only(self):
        private = factories.MetricDefinitionFactory(
            owner_customer=self.fixture.customer
        )
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            PACKS, {**self.payload, "definitions": [private.uuid.hex]}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("definitions", response.data)

    def test_the_key_cannot_change(self):
        pack = models.MetricPack.objects.create(key="lms-engagement", name="LMS")
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.patch(
            f"{PACKS}{pack.uuid.hex}/", {"key": "other"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AdoptPackTest(test.APITestCase):
    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.fixture.customer
        )
        self.definitions = factories.MetricDefinitionFactory.create_batch(3)
        self.pack = models.MetricPack.objects.create(key="lms", name="LMS")
        self.pack.definitions.set(self.definitions)

    def adopt(self, user):
        self.client.force_authenticate(user)
        return self.client.post(
            ADOPT_PACK,
            {"offering": self.offering.uuid.hex, "pack": self.pack.uuid.hex},
            format="json",
        )

    def adopted_keys(self):
        return set(
            models.OfferingMetric.objects.filter(offering=self.offering).values_list(
                "definition__key", flat=True
            )
        )

    def test_owner_adopts_every_definition_of_the_pack(self):
        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {item["key"] for item in response.data},
            {d.key for d in self.definitions},
        )
        self.assertEqual(self.adopted_keys(), {d.key for d in self.definitions})

    def test_adopting_again_changes_nothing(self):
        self.adopt(self.fixture.owner)

        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])
        self.assertEqual(
            models.OfferingMetric.objects.filter(offering=self.offering).count(), 3
        )

    def test_a_metric_already_reported_is_left_as_it_is(self):
        archived = factories.OfferingMetricFactory(
            offering=self.offering,
            definition=self.definitions[0],
            display_name="Kept",
            state=enums.OfferingMetricStates.ARCHIVED,
        )

        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["key"] for item in response.data},
            {d.key for d in self.definitions[1:]},
        )
        archived.refresh_from_db()
        self.assertEqual(archived.state, enums.OfferingMetricStates.ARCHIVED)
        self.assertEqual(archived.display_name, "Kept")

    def test_medians_are_averaged_across_a_project_and_the_rest_added_up(self):
        self.pack = models.MetricPack.objects.get(key="slurm-job-outcomes")

        response = self.adopt(self.fixture.owner)

        Aggregations = enums.ProjectAggregations
        self.assertEqual(
            {item["key"]: item["project_aggregation"] for item in response.data},
            {
                "slurm.jobs.finished": Aggregations.SUM,
                "slurm.jobs.queued": Aggregations.SUM,
                "slurm.jobs.running": Aggregations.SUM,
                "slurm.job.wait_time.median": Aggregations.MEAN,
            },
        )

    def test_a_counter_under_the_median_key_is_added_up(self):
        # Seeding reuses a definition staff made with the key, whatever its kind.
        models.MetricDefinition.objects.filter(key="slurm.job.wait_time.median").update(
            kind=enums.MetricKinds.COUNTER
        )
        self.pack = models.MetricPack.objects.get(key="slurm-job-outcomes")

        self.adopt(self.fixture.owner)

        adopted = models.OfferingMetric.objects.get(
            offering=self.offering, definition__key="slurm.job.wait_time.median"
        )
        self.assertEqual(adopted.project_aggregation, enums.ProjectAggregations.SUM)

    def test_a_private_definition_with_a_pack_key_counts_as_reported(self):
        private = factories.MetricDefinitionFactory(
            key=self.definitions[0].key, owner_customer=self.fixture.customer
        )
        factories.OfferingMetricFactory(offering=self.offering, definition=private)

        self.adopt(self.fixture.owner)

        self.assertFalse(
            models.OfferingMetric.objects.filter(
                offering=self.offering, definition=self.definitions[0]
            ).exists()
        )

    def test_a_deprecated_definition_is_skipped(self):
        self.definitions[0].state = enums.DefinitionStates.DEPRECATED
        self.definitions[0].save()

        response = self.adopt(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.adopted_keys(), {d.key for d in self.definitions[1:]})

    def test_an_unknown_pack_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            ADOPT_PACK,
            {"offering": self.offering.uuid.hex, "pack": "0" * 32},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pack", response.data)

    def test_service_provider_manager_adopts(self):
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        provider = marketplace_factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        manager = structure_factories.UserFactory()
        provider.add_user(manager, ServiceProviderRole.MANAGER)

        response = self.adopt(manager)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_offering_manager_adopts(self):
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)

        response = self.adopt(manager)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_project_member_cannot_adopt(self):
        response = self.adopt(self.fixture.admin)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.adopted_keys(), set())

    def test_owner_of_another_organization_cannot_adopt(self):
        other = structure_fixtures.CustomerFixture()

        response = self.adopt(other.owner)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.adopted_keys(), set())


class SeededPacksTest(test.APITestCase):
    def seeded_keys(self):
        return {
            pack.key: set(pack.definitions.values_list("key", flat=True))
            for pack in models.MetricPack.objects.all()
        }

    def test_the_slurm_packs_exist_after_migrate(self):
        # The test database is built by migrate, which runs the seeding.
        self.assertEqual(
            self.seeded_keys(),
            {seed.key: {d.key for d in seed.definitions} for seed in packs.SEED_PACKS},
        )
        finished = models.MetricDefinition.objects.get(key="slurm.jobs.finished")
        self.assertEqual(finished.kind, enums.MetricKinds.COUNTER)
        self.assertEqual(finished.attribute_keys, ["state", "partition"])
        self.assertIsNone(finished.owner_customer)

    def test_daily_counters_stay_correctable_for_a_month(self):
        windows = dict(
            models.MetricDefinition.objects.filter(
                packs__key__in=[
                    "slurm-software-usage",
                    "slurm-software-usage-per-user",
                    "slurm-job-outcomes",
                ]
            ).values_list("key", "late_data_days")
        )

        self.assertEqual(windows["software.cpu_hours"], 35)
        self.assertEqual(windows["software.user_jobs"], 35)
        self.assertEqual(windows["slurm.jobs.finished"], 35)
        self.assertIsNone(windows["slurm.jobs.queued"])

    def test_per_user_metrics_take_more_users_than_the_default_limit(self):
        limits = dict(
            models.MetricDefinition.objects.filter(packs__isnull=False).values_list(
                "key", "max_attribute_values"
            )
        )

        self.assertEqual(
            {key for key, limit in limits.items() if limit == 500},
            {
                "software.user_jobs",
                "software.user_cpu_hours",
                "software.user_gpu_hours",
                "software.user_energy_kwh",
            },
        )
        self.assertEqual(limits["software.jobs"], 100)

    def test_a_default_policy_trimming_sooner_seeds_the_global_window(self):
        models.MetricPack.objects.all().delete()
        models.MetricDefinition.objects.filter(key__startswith="software.").delete()
        models.RetentionPolicy.objects.filter(name="standard").update(raw_days=30)

        packs.seed_packs()

        self.assertIsNone(
            models.MetricDefinition.objects.get(key="software.cpu_hours").late_data_days
        )

    def test_seeding_again_duplicates_nothing(self):
        before = (
            models.MetricPack.objects.count(),
            models.MetricDefinition.objects.count(),
        )

        packs.seed_packs()
        packs.seed_packs()

        self.assertEqual(
            (
                models.MetricPack.objects.count(),
                models.MetricDefinition.objects.count(),
            ),
            before,
        )

    def test_seeding_keeps_what_staff_changed_in_a_pack(self):
        pack = models.MetricPack.objects.get(key="slurm-job-outcomes")
        pack.definitions.remove(
            models.MetricDefinition.objects.get(key="slurm.jobs.queued")
        )

        packs.seed_packs()

        self.assertNotIn(
            "slurm.jobs.queued", pack.definitions.values_list("key", flat=True)
        )

    def test_seeding_reuses_an_existing_definition(self):
        models.MetricPack.objects.all().delete()
        definition = models.MetricDefinition.objects.get(key="software.jobs")
        definition.name = "Renamed by staff"
        definition.save()

        packs.seed_packs()

        definition.refresh_from_db()
        self.assertEqual(definition.name, "Renamed by staff")
        self.assertEqual(
            models.MetricDefinition.objects.filter(key="software.jobs").count(), 1
        )
        self.assertIn(
            definition,
            models.MetricPack.objects.get(key="slurm-software-usage").definitions.all(),
        )
