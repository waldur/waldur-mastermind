import csv
import io
from datetime import timedelta
from unittest import mock

from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, WebHook
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models, tasks
from waldur_mastermind.infosystem.drim import manifest as manifest_module

from .test_drim_protocol import OPERATIONS, DrimApiBase, url

VALIDATIONS = "infosystem-dr-validation"
LINKS = "infosystem-dr-status-link"
SHA = "ab" * 32


class ValidationBase(DrimApiBase):
    def setUp(self):
        super().setUp()
        InfosystemRole.VIEWER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        InfosystemRole.MANAGER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        InfosystemRole.MANAGER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        InfosystemRole.MANAGER.add_permission(PermissionEnum.REQUEST_DR_OPERATION)
        self.viewer = structure_factories.UserFactory()
        self.infosystem.add_user(self.viewer, InfosystemRole.VIEWER)
        self.manager = structure_factories.UserFactory()
        self.infosystem.add_user(self.manager, InfosystemRole.MANAGER)
        self.use_agent()
        self.manifest = manifest_module.build(self.infosystem)
        self.names = [c["name"] for c in self.manifest["spec"]["components"]]

    def store_package(self, revision="r1", state=enums.DRStates.COMPLETED):
        backup = models.DROperation.objects.create(
            infosystem=self.infosystem,
            operation=enums.DROperations.BACKUP,
            executor=enums.DRExecutors.AGENT,
            state=state,
            manifest=self.manifest,
        )
        return models.DRPackage.objects.create(
            infosystem=self.infosystem,
            operation=backup,
            revision=revision,
            manifest=self.manifest,
            index_checksum=SHA,
        )

    def request_validation(self, user=None, **body):
        self.client.force_authenticate(user or self.fixture.owner)
        return self.client.post(
            self.infosystem_url("dr_operation"),
            {"operation": "validate", **body},
            format="json",
        )

    def claim(self, operation):
        self.client.force_authenticate(self.agent)
        self.client.get(url(OPERATIONS, operation, "command"))
        operation.refresh_from_db()
        self.assertEqual(operation.claimed_by, self.agent)

    def summary(self, verdict="passed", **extra):
        first, second = self.names[0], self.names[1]
        return {
            "revision": "r1",
            "verdict": verdict,
            "executed": 4,
            "checks": [
                {"level": "package", "name": "checksum", "verdict": "passed"},
                {
                    "level": "infrastructure",
                    "name": f"vm-running {first}",
                    "verdict": "passed",
                    "modeAchieved": "preserve",
                },
                {
                    "level": "connectivity",
                    "name": f"tcp {first} -> {second}:5432",
                    "verdict": "passed",
                },
                {
                    "level": "connectivity",
                    "name": f"tcp {second} -/-> {first}:22",
                    "verdict": "inconclusive",
                },
            ],
            "levels": [
                {"level": "package", "verdict": "passed", "durationSeconds": 212.4},
                {"level": "infrastructure", "verdict": "passed", "durationSeconds": 95},
                {
                    "level": "connectivity",
                    "verdict": "inconclusive",
                    "durationSeconds": 71.2,
                },
                {"level": "application", "verdict": "skipped", "durationSeconds": 0.0},
            ],
            "cloneSeconds": 402.7,
            "tornDown": True,
            "report": {
                "path": "validations/op/report.json",
                "sha256": SHA,
                "signatureAlgorithm": "ed25519",
                "publicKeyFingerprint": "SHA256:abcDEF+/0=",
            },
            **extra,
        }

    def validate(self, verdict="passed", **extra):
        """A validation of r1, run to completion by the agent."""
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        self.event(operation, 1, "started", stage="restore")
        reply = self.event(
            operation, 2, "validation-summary", **self.summary(verdict, **extra)
        )
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)
        self.event(operation, 3, "completed")
        return models.DRValidationRun.objects.get(operation=operation)


class RequestValidationTest(ValidationBase):
    def test_validate_names_the_newest_package_of_a_completed_backup(self):
        self.store_package("r1")
        # A backup that stored its package and then failed.
        self.store_package("r2", state=enums.DRStates.FAILED)
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(operation.parameters, {"revision": "r1", "indexChecksum": SHA})
        self.claim(operation)
        command = self.client.get(url(OPERATIONS, operation, "command")).data
        self.assertEqual(command["operation"], "validate")
        self.assertEqual(command["parameters"]["indexChecksum"], SHA)
        self.assertEqual(command["manifest"], self.manifest)

    def test_a_named_revision_is_validated(self):
        self.store_package("r1")
        self.store_package("r2")
        response = self.request_validation(revision="r1")
        self.assertEqual(response.data["parameters"]["revision"], "r1")

    def test_an_unknown_revision_or_no_package_is_refused(self):
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.store_package("r1")
        response = self.request_validation(revision="nope")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("revision", response.data)

    def test_the_builtin_service_cannot_validate_yet(self):
        self.store_package("r1")
        self.policy.executor = enums.DRExecutors.BUILTIN
        self.policy.save()
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("built-in", str(response.data["operation"]))

    def test_one_operation_at_a_time(self):
        self.store_package("r1")
        self.request_validation()
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_manager_may_and_a_viewer_may_not(self):
        self.store_package("r1")
        response = self.request_validation(user=self.viewer)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.request_validation(user=self.manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class ValidationSummaryTest(ValidationBase):
    def setUp(self):
        super().setUp()
        self.package = self.store_package("r1")

    def test_the_summary_becomes_a_run_with_its_levels(self):
        run = self.validate("inconclusive")
        self.assertEqual(run.number, 1)
        self.assertEqual(run.package, self.package)
        self.assertEqual(run.revision, "r1")
        self.assertEqual(run.verdict, "inconclusive")
        self.assertEqual((run.clone_seconds, run.torn_down), (403, True))
        self.assertEqual(run.executed, 4)
        self.assertEqual(
            (
                run.report_path,
                run.report_sha256,
                run.signature_algorithm,
                run.public_key_fingerprint,
            ),
            ("validations/op/report.json", SHA, "ed25519", "SHA256:abcDEF+/0="),
        )
        self.assertIsNotNone(run.started_at)
        self.assertGreaterEqual(run.finished_at, run.started_at)
        levels = list(run.levels.all())
        self.assertEqual(
            [(lv.level, lv.verdict, lv.seconds) for lv in levels],
            [
                ("package", "passed", 212),
                ("infrastructure", "passed", 95),
                ("connectivity", "inconclusive", 71),
                ("application", "skipped", 0),
            ],
        )
        self.assertEqual(
            levels[1].checks,
            [
                {
                    "name": f"vm-running {self.names[0]}",
                    "verdict": "passed",
                    "modeAchieved": "preserve",
                }
            ],
        )
        self.package.refresh_from_db()
        self.assertEqual(self.package.validation_summary["verdict"], "inconclusive")
        self.assertIsNotNone(self.package.last_validated)

    def test_fields_outside_the_vocabulary_are_dropped(self):
        name = self.names[0]
        junk_checks = [
            {
                "level": "connectivity",
                "name": "tcp 10.0.0.5 -> db:22",
                "verdict": "passed",
            },
            {
                "level": "connectivity",
                "name": f"tcp {name} -> db.example.com:5432",
                "verdict": "passed",
            },
            {"level": "connectivity", "name": "tcp fe80::1 -> x", "verdict": "passed"},
            {"level": "bogus", "name": "checksum", "verdict": "passed"},
            {"level": "package", "name": "checksum", "verdict": "maybe"},
            {"level": "package", "name": "x" * 200, "verdict": "passed"},
            {
                "level": "package",
                "name": "manifest-schema",
                "verdict": "passed",
                "stderr": "Traceback … /etc/drim/key",
                "modeAchieved": "rbd export of volume-123",
            },
        ]
        summary = self.summary()
        summary["checks"] = junk_checks
        summary["levels"].append(
            {"level": "hypervisor", "verdict": "passed", "durationSeconds": 1}
        )
        summary["levels"][0]["host"] = "compute-7.lab"
        summary["report"]["privateKey"] = "-----BEGIN"
        summary["report"]["path"] = "../../etc/passwd"
        summary["cloneSeconds"] = -5
        summary["hosts"] = ["10.0.0.5"]

        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        reply = self.event(operation, 1, "validation-summary", **summary)
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)

        stored = models.DREvent.objects.get(operation=operation).payload
        self.assertNotIn("hosts", stored)
        self.assertNotIn("cloneSeconds", stored)
        self.assertEqual(
            stored["checks"],
            [{"level": "package", "name": "manifest-schema", "verdict": "passed"}],
        )
        self.assertEqual(
            [lv["level"] for lv in stored["levels"]],
            ["package", "infrastructure", "connectivity", "application"],
        )
        self.assertNotIn("host", stored["levels"][0])
        self.assertEqual(
            stored["report"],
            {
                "sha256": SHA,
                "signatureAlgorithm": "ed25519",
                "publicKeyFingerprint": "SHA256:abcDEF+/0=",
            },
        )
        run = operation.validation_run
        self.assertEqual(run.report_path, "")
        self.assertIsNone(run.clone_seconds)
        self.assertEqual(
            run.levels.get(level="package").checks,
            [{"name": "manifest-schema", "verdict": "passed"}],
        )

    def test_a_summary_of_a_recovery_is_not_kept_on_the_package(self):
        package = self.package
        operation = models.DROperation.objects.create(
            infosystem=self.infosystem,
            operation=enums.DROperations.RECOVER,
            executor=enums.DRExecutors.AGENT,
            state=enums.DRStates.RUNNING,
            manifest=self.manifest,
            parameters={"revision": "r1"},
            claimed_by=self.agent,
        )
        reply = self.event(operation, 1, "validation-summary", **self.summary("failed"))
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)
        package.refresh_from_db()
        self.assertEqual(package.validation_summary, {})
        self.assertIsNone(package.last_validated)
        self.assertFalse(models.DRValidationRun.objects.exists())

    def test_a_check_name_carries_no_prose(self):
        first, second = self.names[0], self.names[1]
        kept = [
            "checksum",
            f"vm-running {first}",
            f"http {first}:8080/health",
            "script #2",
            f"tcp {first} -> {second}:5432",
            # A check with no source is probed by the DR service itself.
            f"http dr-service -> {first}:80",
        ]
        dropped = [
            "the database password is hunter2",
            f"vm-running {first} failed because backup-host refused",
            f"tcp backup -> {second}:5432",
            f"tcp {first} -> db:22",
            "sleep 30",
            f"vm-running {first} {second}",
        ]
        summary = self.summary()
        summary["checks"] = [
            {"level": "connectivity", "name": name, "verdict": "passed"}
            for name in kept + dropped
        ]
        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        reply = self.event(operation, 1, "validation-summary", **summary)
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)
        stored = models.DREvent.objects.get(operation=operation).payload
        self.assertEqual([check["name"] for check in stored["checks"]], kept)

    def test_a_verdict_outside_the_list_is_refused(self):
        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        reply = self.event(
            operation, 1, "validation-summary", **self.summary("looks fine")
        )
        self.assertEqual(reply.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.DRValidationRun.objects.exists())

    def test_only_the_claiming_dr_service_posts_the_summary(self):
        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        reply = self.event(
            operation, 1, "validation-summary", user=self.manager, **self.summary()
        )
        self.assertEqual(reply.status_code, status.HTTP_403_FORBIDDEN)

    def test_runs_are_numbered_per_infosystem(self):
        self.assertEqual(self.validate().number, 1)
        self.assertEqual(self.validate("failed").number, 2)

    def test_events_say_how_the_run_ended(self):
        passed = self.validate()
        event = Event.objects.get(event_type=EventType.DR_VALIDATION_COMPLETED)
        self.assertEqual(event.context["validation_uuid"], passed.uuid.hex)
        self.assertEqual(event.context["revision"], "r1")
        self.assertEqual(event.context["verdict"], "passed")
        self.assertEqual(event.context["infosystem_uuid"], self.infosystem.uuid.hex)
        self.assertEqual(
            event.context["levels"],
            {
                "package": "passed",
                "infrastructure": "passed",
                "connectivity": "inconclusive",
                "application": "skipped",
            },
        )
        self.assertEqual(event.context["report_path"], "validations/op/report.json")

        self.validate("inconclusive")
        failed = Event.objects.get(event_type=EventType.DR_VALIDATION_FAILED)
        self.assertEqual(failed.context["verdict"], "inconclusive")

    def test_a_webhook_subscribed_to_failures_is_called(self):
        failures = WebHook.objects.create(
            user=self.fixture.owner,
            event_types=[EventType.DR_VALIDATION_FAILED],
            destination_url="https://hooks.example.com/dr",
        )
        WebHook.objects.create(
            user=self.fixture.owner,
            event_types=[EventType.DR_VALIDATION_COMPLETED],
            destination_url="https://hooks.example.com/ok",
        )
        stranger_hook = WebHook.objects.create(
            user=structure_factories.UserFactory(),
            event_types=[EventType.DR_VALIDATION_FAILED],
            destination_url="https://hooks.example.com/other",
        )
        self.validate("failed")
        event = Event.objects.get(event_type=EventType.DR_VALIDATION_FAILED)
        with (
            mock.patch("waldur_core.logging.models.validate_outbound_url"),
            mock.patch("waldur_core.logging.models.requests.post") as post,
        ):
            logging_tasks.process_event(event.id)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], failures.destination_url)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["event_type"], EventType.DR_VALIDATION_FAILED)
        self.assertEqual(payload["context"]["verdict"], "failed")
        self.assertEqual(payload["context"]["revision"], "r1")
        self.assertNotEqual(post.call_args.args[0], stranger_hook.destination_url)


class PolicyValidationTest(ValidationBase):
    def test_validate_every_is_a_duration(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.put(
            self.infosystem_url("dr_policy"), {"validate_every": "168h"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (response.data["validate_every"], response.data["validate_every_seconds"]),
            ("7d", 7 * 86400),
        )
        manifest = self.client.get(self.infosystem_url("dr_manifest")).data
        self.assertEqual(
            manifest["manifest"]["spec"]["backupPolicy"]["validateEvery"], "7d"
        )
        response = self.client.put(
            self.infosystem_url("dr_policy"),
            {"validate_every": "weekly"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_policy_shows_the_last_validation(self):
        self.client.force_authenticate(self.fixture.owner)
        policy = self.client.get(self.infosystem_url("dr_policy")).data
        self.assertIsNone(policy["last_validation"])
        self.store_package("r1")
        run = self.validate("failed")
        self.client.force_authenticate(self.viewer)
        policy = self.client.get(self.infosystem_url("dr_policy")).data
        self.assertEqual(
            policy["last_validation"],
            {
                "run_uuid": run.uuid.hex,
                "number": 1,
                "verdict": "failed",
                "finished_at": run.finished_at,
            },
        )


class UnreportedRunTest(ValidationBase):
    """A validation that ends without a summary still leaves a run, so a
    broken DR service shows as a failing validation, not as none."""

    def setUp(self):
        super().setUp()
        self.store_package("r1")
        response = self.request_validation()
        self.operation = models.DROperation.objects.get(uuid=response.data["uuid"])

    def test_a_failed_validation_records_a_failed_run(self):
        self.claim(self.operation)
        self.event(self.operation, 1, "started", stage="restore")
        reply = self.event(self.operation, 2, "failed", reasonCode="validation-failed")
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)
        run = models.DRValidationRun.objects.get(operation=self.operation)
        self.assertEqual(
            (run.verdict, run.reason_code, run.revision, run.number),
            ("failed", "validation-failed", "r1", 1),
        )
        event = Event.objects.get(event_type=EventType.DR_VALIDATION_FAILED)
        self.assertEqual(event.context["validation_uuid"], run.uuid.hex)
        self.assertEqual(event.context["reason_code"], "validation-failed")

    def test_another_failure_records_an_inconclusive_run(self):
        self.claim(self.operation)
        self.event(self.operation, 1, "failed", reasonCode="storage-error")
        run = models.DRValidationRun.objects.get(operation=self.operation)
        self.assertEqual(
            (run.verdict, run.reason_code), ("inconclusive", "storage-error")
        )

    def test_an_aborted_validation_records_an_inconclusive_run(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url(OPERATIONS, self.operation, "abort"))
        self.assertEqual(response.data["state"], enums.DRStates.ABORTED)
        run = models.DRValidationRun.objects.get(operation=self.operation)
        self.assertEqual((run.verdict, run.reason_code), ("inconclusive", "aborted"))
        self.assertTrue(
            Event.objects.filter(event_type=EventType.DR_VALIDATION_FAILED).exists()
        )

    def test_a_reported_failure_keeps_its_summary(self):
        self.claim(self.operation)
        self.event(self.operation, 1, "validation-summary", **self.summary("failed"))
        self.event(self.operation, 2, "failed", reasonCode="validation-failed")
        run = models.DRValidationRun.objects.get(operation=self.operation)
        self.assertEqual((run.reason_code, run.executed), ("", 4))
        self.assertEqual(
            Event.objects.filter(event_type=EventType.DR_VALIDATION_FAILED).count(), 1
        )


class ReportKeyPinTest(ValidationBase):
    PIN = "SHA256:abcDEF+/0="

    def pin(self, user, value):
        self.client.force_authenticate(user)
        return self.client.put(
            self.infosystem_url("dr_policy"),
            {"report_key_fingerprint": value},
            format="json",
        )

    def test_unpinned_until_the_organization_pins_a_key(self):
        self.client.force_authenticate(self.fixture.owner)
        policy = self.client.get(self.infosystem_url("dr_policy")).data
        self.assertEqual(policy["report_key"], "unpinned")
        response = self.pin(self.fixture.owner, self.PIN)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (response.data["report_key"], response.data["report_key_fingerprint"]),
            ("pinned", self.PIN),
        )

    def test_the_infosystem_team_cannot_move_the_pin(self):
        response = self.pin(self.manager, self.PIN)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.pin(self.fixture.owner, self.PIN)
        self.assertEqual(
            self.pin(self.manager, "").status_code, status.HTTP_403_FORBIDDEN
        )
        # Saving the policy without touching the pin is still the team's.
        self.client.force_authenticate(self.manager)
        response = self.client.put(
            self.infosystem_url("dr_policy"), {"validate_every": "7d"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_report_signed_with_another_key_is_refused(self):
        self.store_package("r1")
        self.policy.report_key_fingerprint = "SHA256:other"
        self.policy.save()
        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        reply = self.event(operation, 1, "validation-summary", **self.summary())
        self.assertEqual(reply.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.DRValidationRun.objects.exists())
        self.assertFalse(models.DREvent.objects.filter(operation=operation).exists())

        self.policy.report_key_fingerprint = self.PIN
        self.policy.save()
        reply = self.event(operation, 1, "validation-summary", **self.summary())
        self.assertEqual(reply.status_code, status.HTTP_200_OK, reply.data)
        self.assertTrue(models.DRValidationRun.objects.exists())

    def test_a_pinned_policy_needs_the_report_located(self):
        self.store_package("r1")
        self.policy.report_key_fingerprint = self.PIN
        self.policy.save()
        response = self.request_validation()
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        summary = self.summary()
        summary["report"] = {
            key: value
            for key, value in summary["report"].items()
            if key not in ("path", "sha256")
        }
        reply = self.event(operation, 1, "validation-summary", **summary)
        self.assertEqual(reply.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.DRValidationRun.objects.exists())


class ScheduleTest(ValidationBase):
    def setUp(self):
        super().setUp()
        self.policy.validate_every_seconds = 86400
        self.policy.save()

    def validations(self):
        return models.DROperation.objects.filter(operation=enums.DROperations.VALIDATE)

    def test_nothing_to_validate_without_a_package(self):
        tasks.schedule_dr_validations()
        self.assertFalse(self.validations().exists())

    def test_a_due_validation_is_enqueued_once(self):
        self.store_package("r1")
        tasks.schedule_dr_validations()
        tasks.schedule_dr_validations()
        self.assertEqual(self.validations().count(), 1)
        operation = self.validations().get()
        self.assertIsNone(operation.requested_by)
        self.assertEqual(operation.parameters["revision"], "r1")

        operation.state = enums.DRStates.COMPLETED
        operation.save()
        tasks.schedule_dr_validations()
        self.assertEqual(self.validations().count(), 1)
        # The hourly beat ticks a little before a day has passed since the
        # previous request; that tick must not postpone the validation by an
        # hour.
        with freeze_time(timezone.now() + timedelta(days=1, minutes=-1)):
            tasks.schedule_dr_validations()
        self.assertEqual(self.validations().count(), 2)

    def test_not_due_well_before_the_interval(self):
        self.store_package("r1")
        tasks.schedule_dr_validations()
        self.validations().update(state=enums.DRStates.COMPLETED)
        with freeze_time(timezone.now() + timedelta(hours=23)):
            tasks.schedule_dr_validations()
        self.assertEqual(self.validations().count(), 1)

    def test_not_while_another_operation_runs(self):
        self.store_package("r1")
        self.store_package("r2", state=enums.DRStates.RUNNING)
        tasks.schedule_dr_validations()
        self.assertFalse(self.validations().exists())

    def test_not_for_the_builtin_service_or_without_an_interval(self):
        self.store_package("r1")
        self.policy.executor = enums.DRExecutors.BUILTIN
        self.policy.save()
        tasks.schedule_dr_validations()
        self.policy.executor = enums.DRExecutors.AGENT
        self.policy.validate_every_seconds = None
        self.policy.save()
        tasks.schedule_dr_validations()
        self.assertFalse(self.validations().exists())


class ValidationApiTest(ValidationBase):
    def setUp(self):
        super().setUp()
        self.store_package("r1")
        self.passed = self.validate()
        self.failed = self.validate("failed")
        models.DRValidationRun.objects.filter(pk=self.passed.pk).update(
            finished_at=timezone.now() - timedelta(days=40)
        )

    def list(self, user=None, **params):
        self.client.force_authenticate(user or self.viewer)
        return self.client.get(url(VALIDATIONS), params)

    def test_a_viewer_reads_the_runs_with_their_levels(self):
        response = self.list()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["number"] for r in response.data], [2, 1])
        row = response.data[0]
        self.assertEqual(str(row["infosystem"]), self.infosystem.uuid.hex)
        self.assertEqual(
            [lv["level"] for lv in row["levels"]],
            ["package", "infrastructure", "connectivity", "application"],
        )
        self.assertEqual(row["public_key_fingerprint"], "SHA256:abcDEF+/0=")
        detail = self.client.get(url(VALIDATIONS, self.failed))
        self.assertEqual(detail.data["verdict"], "failed")

    def test_a_stranger_sees_none(self):
        response = self.list(user=structure_factories.UserFactory())
        self.assertEqual(response.data, [])

    def test_filters(self):
        self.assertEqual([r["number"] for r in self.list(verdict="passed").data], [1])
        after = (timezone.now() - timedelta(days=30)).isoformat()
        self.assertEqual(
            [r["number"] for r in self.list(finished_after=after).data], [2]
        )
        self.assertEqual(
            [r["number"] for r in self.list(finished_before=after).data], [1]
        )
        other = structure_factories.CustomerFactory()
        self.assertEqual(
            self.list(user=self.fixture.staff, customer_uuid=other.uuid.hex).data, []
        )
        self.assertEqual(
            len(
                self.list(
                    user=self.fixture.staff,
                    customer_uuid=self.customer.uuid.hex,
                    infosystem_uuid=self.infosystem.uuid.hex,
                ).data
            ),
            2,
        )

    def test_csv_export(self):
        self.infosystem.name = "=HYPERLINK(1)"
        self.infosystem.save()
        response = self.list(format="csv", verdict="failed")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("text/csv", response["Content-Type"])
        rows = list(csv.DictReader(io.StringIO(response.content.decode())))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uuid"], self.failed.uuid.hex)
        self.assertEqual(rows[0]["verdict"], "failed")
        self.assertEqual(rows[0]["connectivity_verdict"], "inconclusive")
        self.assertEqual(rows[0]["report_sha256"], SHA)
        self.assertEqual(rows[0]["infosystem"], "'=HYPERLINK(1)")

    def test_html_report_of_a_period(self):
        self.client.force_authenticate(self.viewer)
        start = (timezone.now() - timedelta(days=10)).date().isoformat()
        response = self.client.get(
            self.infosystem_url("dr_validation_report"), {"from": start}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("text/html", response["Content-Type"])
        page = response.content.decode()
        self.assertIn("Lab Three Tier", page)
        self.assertIn("Runs in the period</dt><dd>1:", page)
        self.assertIn("validations/op/report.json", page)
        bad = self.client.get(
            self.infosystem_url("dr_validation_report"), {"from": "yesterday"}
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

    def test_html_report_is_hidden_from_strangers(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(self.infosystem_url("dr_validation_report"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class StatusLinkTest(ValidationBase):
    def create(self, user=None, **body):
        self.client.force_authenticate(user or self.manager)
        payload = {
            "infosystem": self.infosystem.uuid.hex,
            "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            "note": "Regulator",
            **body,
        }
        return self.client.post(url(LINKS), payload, format="json")

    def public(self, token):
        self.client.force_authenticate(None)
        return self.client.get(reverse("public-dr-status", kwargs={"token": token}))

    def test_the_token_is_shown_once_and_only_its_hash_kept(self):
        response = self.create()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        token = response.data["token"]
        self.assertTrue(response.data["public_url"].endswith(f"/{token}/"))
        link = models.DRStatusLink.objects.get(uuid=response.data["uuid"])
        self.assertNotEqual(link.token_hash, token)
        self.assertNotIn(token, link.token_hash)
        self.assertEqual(link.created_by, self.manager)
        listed = self.client.get(url(LINKS)).data
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_hash", listed[0])

    def test_the_public_page_shows_the_status_and_nothing_else(self):
        self.policy.rpo_seconds = 4 * 3600
        self.policy.rto_seconds = 7200
        self.policy.save()
        # Distinct enough that no other value on the page contains it, as
        # "r1" does in a factory name such as "Customer1009".
        self.store_package("private-revision")
        run = self.validate("failed")
        token = self.create().data["token"]
        response = self.public(token)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            set(response.data),
            {
                "infosystem_name",
                "organization_name",
                "rpo",
                "rto",
                "protection_status",
                "last_backup_at",
                "last_validation",
                "validations",
                "generated_at",
            },
        )
        self.assertEqual(response.data["infosystem_name"], "Lab Three Tier")
        self.assertEqual(response.data["organization_name"], self.customer.name)
        self.assertEqual((response.data["rpo"], response.data["rto"]), ("4h", "2h"))
        self.assertEqual(response.data["protection_status"], "ok")
        self.assertEqual(
            response.data["last_validation"],
            {"verdict": "failed", "finished_at": run.finished_at},
        )
        self.assertEqual(len(response.data["validations"]), 1)
        body = response.content.decode()
        for internal in (
            self.infosystem.uuid.hex,
            self.customer.uuid.hex,
            run.uuid.hex,
            "private-revision",
            "report.json",
            *self.names,
        ):
            self.assertNotIn(internal, body)

    def test_the_last_ten_verdicts_are_shown(self):
        self.store_package("r1")
        for _ in range(11):
            self.validate()
        token = self.create().data["token"]
        self.assertEqual(len(self.public(token).data["validations"]), 10)

    def test_an_expired_revoked_or_unknown_link_is_not_found(self):
        response = self.create()
        token, link_uuid = response.data["token"], response.data["uuid"]
        self.assertEqual(self.public("not-a-token").status_code, 404)
        with freeze_time(timezone.now() + timedelta(days=31)):
            self.assertEqual(self.public(token).status_code, 404)
        self.assertEqual(self.public(token).status_code, 200)
        self.client.force_authenticate(self.viewer)
        link = models.DRStatusLink.objects.get(uuid=link_uuid)
        response = self.client.post(url(LINKS, link, "revoke"))
        self.assertIn(response.status_code, (403, 404))
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url(LINKS, link, "revoke"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["is_active"])
        self.assertEqual(self.public(token).status_code, 404)

    def test_a_viewer_may_not_share_the_status(self):
        response = self.create(user=self.viewer)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.create()
        self.client.force_authenticate(self.viewer)
        self.assertEqual(self.client.get(url(LINKS)).data, [])

    def test_the_expiry_is_in_the_future_and_within_a_year(self):
        past = (timezone.now() - timedelta(minutes=1)).isoformat()
        self.assertEqual(self.create(expires_at=past).status_code, 400)
        far = (timezone.now() + timedelta(days=400)).isoformat()
        self.assertEqual(self.create(expires_at=far).status_code, 400)

    def test_links_cannot_be_edited(self):
        link_uuid = self.create().data["uuid"]
        self.client.force_authenticate(self.fixture.owner)
        link = models.DRStatusLink.objects.get(uuid=link_uuid)
        response = self.client.patch(url(LINKS, link), {"note": "x"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
