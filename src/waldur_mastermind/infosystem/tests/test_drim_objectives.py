from datetime import timedelta

from ddt import data, ddt, unpack
from django.test import SimpleTestCase
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status

from waldur_core.core.models import Feature
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_mastermind.infosystem import enums, models, tasks
from waldur_mastermind.infosystem.drim import durations, preflight

from .test_drim_protocol import DrimApiBase


@ddt
class DurationTest(SimpleTestCase):
    @data(
        ("30m", 1800),
        ("4h", 14400),
        ("2d", 172800),
        (" 4 H ", 14400),
        (900, 900),
        ("900", 900),
        ("3650d", 3650 * 86400),
    )
    @unpack
    def test_parse(self, value, seconds):
        self.assertEqual(durations.parse(value), seconds)

    @data(
        "",
        "4 hours",
        "PT4H",
        "-1h",
        "0",
        0,
        "1.5h",
        True,
        "4w",
        "3651d",
        "99999999999d",
        10**12,
    )
    def test_refuse(self, value):
        with self.assertRaises(ValueError):
            durations.parse(value)

    @data((14400, "4h"), (5400, "90m"), (86400, "1d"), (45, "45s"), (None, ""))
    @unpack
    def test_normalize(self, seconds, text):
        self.assertEqual(durations.normalize(seconds), text)


class PolicyObjectivesTest(DrimApiBase):
    def put(self, **body):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.put(self.environment_url("dr_policy"), body, format="json")

    def test_durations_are_stored_as_seconds_and_read_normalized(self):
        response = self.put(rpo="240m", rto=7200)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (response.data["rpo"], response.data["rpo_seconds"]), ("4h", 14400)
        )
        self.assertEqual(
            (response.data["rto"], response.data["rto_seconds"]), ("2h", 7200)
        )
        self.policy.refresh_from_db()
        self.assertEqual(
            (self.policy.rpo_seconds, self.policy.rto_seconds), (14400, 7200)
        )
        manifest = self.client.get(self.environment_url("dr_manifest")).data
        self.assertEqual(
            manifest["manifest"]["metadata"]["labels"], {"rpo": "4h", "rto": "2h"}
        )

    def test_a_value_that_is_not_a_duration_is_refused(self):
        for value in ("four hours", "-1h", "1.5h", "99999999d", 10**12):
            response = self.put(rpo=value)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, value)
            self.assertIn("rpo", response.data)

    def test_a_duration_is_cleared_with_null(self):
        self.put(rpo="4h")
        response = self.put(rpo=None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (response.data["rpo"], response.data["rpo_seconds"]), (None, None)
        )

    def test_preflight_measures_the_transfer_against_the_rto(self):
        built = self.build()
        descriptor = preflight.known_descriptors()["rhosp17"]
        result = preflight.run(built, descriptor, rto_seconds=60)
        row = next(r for r in result["rows"] if r["area"] == "rto")
        self.assertEqual(row["support"], "unsupported")
        self.assertIn("declared 1m", row["why"])


class ProtectionStatusTest(DrimApiBase):
    def setUp(self):
        super().setUp()
        self.policy.rpo_seconds = 4 * 3600
        self.policy.save()

    def store_package(self, revision="r1"):
        operation = models.DROperation.objects.create(
            environment=self.environment,
            operation=enums.DROperations.BACKUP,
            state=enums.DRStates.COMPLETED,
        )
        return models.DRPackage.objects.create(
            environment=self.environment, operation=operation, revision=revision
        )

    def status(self):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.get(self.environment_url("dr_policy")).data[
            "protection_status"
        ]

    def events(self, event_type):
        return Event.objects.filter(event_type=event_type).count()

    def test_fresh_package_is_ok(self):
        package = self.store_package()
        state = self.status()
        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["last_backup_at"], package.created)
        self.assertIsNone(state["rpo_breached_since"])

    def test_an_old_package_is_stale_since_the_rpo_ran_out(self):
        package = self.store_package()
        with freeze_time(package.created + timedelta(hours=5)):
            state = self.status()
        self.assertEqual(state["status"], "stale")
        self.assertEqual(
            state["rpo_breached_since"], package.created + timedelta(hours=4)
        )

    def test_without_an_rpo_there_is_nothing_to_keep(self):
        self.policy.rpo_seconds = None
        self.policy.save()
        self.assertEqual(self.status()["status"], "none")

    def test_a_failed_backup_does_not_count(self):
        package = self.store_package()
        package.operation.state = enums.DRStates.FAILED
        package.operation.save()
        self.assertIsNone(self.status()["last_backup_at"])

    def test_a_breach_is_reported_once_and_its_end_too(self):
        package = self.store_package()
        later = package.created + timedelta(hours=5)
        with freeze_time(later):
            tasks.check_dr_rpo()
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 1)
        self.assertEqual(self.events(EventType.DR_RPO_RESTORED), 0)

        with freeze_time(later + timedelta(minutes=5)):
            self.store_package("r2")
        with freeze_time(later + timedelta(minutes=10)):
            tasks.check_dr_rpo()
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_RESTORED), 1)
        self.policy.refresh_from_db()
        self.assertIsNone(self.policy.rpo_breach_reported_since)

        with freeze_time(later + timedelta(hours=5)):
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 2)

    def test_a_changed_rpo_does_not_report_the_same_breach_again(self):
        package = self.store_package()
        with freeze_time(package.created + timedelta(hours=5)):
            tasks.check_dr_rpo()
            models.DRPolicy.objects.filter(pk=self.policy.pk).update(
                rpo_seconds=3 * 3600
            )
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 1)
        self.assertEqual(self.events(EventType.DR_RPO_RESTORED), 0)

    def test_removing_the_rpo_during_a_breach_does_not_report_it_met(self):
        package = self.store_package()
        with freeze_time(package.created + timedelta(hours=5)):
            tasks.check_dr_rpo()
            models.DRPolicy.objects.filter(pk=self.policy.pk).update(rpo_seconds=None)
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 1)
        self.assertEqual(self.events(EventType.DR_RPO_RESTORED), 0)
        self.policy.refresh_from_db()
        self.assertIsNone(self.policy.rpo_breach_reported_since)

    def test_a_retired_environment_is_not_checked(self):
        package = self.store_package()
        self.environment.state = enums.InfosystemStates.RETIRED
        self.environment.save()
        with freeze_time(package.created + timedelta(hours=5)):
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 0)

    def test_the_check_does_nothing_while_the_module_is_off(self):
        self.store_package()
        Feature.objects.filter(key=enums.DISASTER_RECOVERY).update(value=False)
        with freeze_time(timezone.now() + timedelta(hours=5)):
            tasks.check_dr_rpo()
        self.assertEqual(self.events(EventType.DR_RPO_BREACHED), 0)
