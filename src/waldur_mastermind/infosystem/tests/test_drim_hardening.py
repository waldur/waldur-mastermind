"""The DR protocol and API refuse what they cannot vouch for: malformed
reports, stale or stuck operations, and readers who may not see a system's
layout."""

from datetime import timedelta
from typing import Any, cast
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models, tasks
from waldur_mastermind.infosystem.drim import protocol, timing
from waldur_mastermind.infosystem.extension import InfosystemExtension
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from .test_drim_protocol import OPERATIONS, DrimApiBase, url
from .test_drim_timing import START, disk, event, operation
from .test_environment_team import grant_shipped_permissions

INDEX_CHECKSUM = "a" * 64
REVISION = "2026-11-25T10-00-00Z"


def index(**extra):
    return {
        "packageFormatVersion": "2.0.0",
        "revision": REVISION,
        "artifacts": {
            "manifest.yaml": {
                "sizeBytes": 10,
                "sha256": "b" * 64,
                "format": "raw",
                "compression": "none",
            }
        },
        **extra,
    }


def stored(**overrides):
    fields = {
        "revision": REVISION,
        "sizeBytes": 10,
        "indexChecksum": INDEX_CHECKSUM,
        "packageFormatVersion": "2.0.0",
        "index": index(),
        "capture": {"mode": "full", "method": "volume-upload-to-image"},
    }
    fields.update(overrides)
    return fields


def backdate(operation, delta):
    old = timezone.now() - delta
    models.DROperation.objects.filter(pk=operation.pk).update(
        created=old, claimed_at=old, modified=old
    )
    models.DREvent.objects.filter(operation=operation).update(received_at=old)
    operation.refresh_from_db()


class AgentOperationBase(DrimApiBase):
    def setUp(self):
        super().setUp()
        self.operation = self.enqueue()

    def fetch(self):
        self.client.force_authenticate(self.agent)
        self.client.get(url(OPERATIONS), {"state": "PENDING"})
        self.operation.refresh_from_db()


class ClaimTest(AgentOperationBase):
    def test_an_operation_aborted_meanwhile_is_not_claimed(self):
        stale = models.DROperation.objects.get(pk=self.operation.pk)
        protocol.abort(self.operation)
        self.assertFalse(protocol.claim(stale, self.agent))
        self.operation.refresh_from_db()
        self.assertIsNone(self.operation.claimed_by)


class AbortTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()
        self.event(self.operation, 1, "started", stage="snapshot")

    def abort(self, user):
        self.client.force_authenticate(user)
        response = self.client.post(url(OPERATIONS, self.operation, "abort"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def test_a_live_service_is_asked_to_stop(self):
        data = self.abort(self.fixture.owner)
        self.assertEqual(data["state"], enums.DRStates.RUNNING)
        self.operation.refresh_from_db()
        self.assertTrue(self.operation.parameters["abortRequested"])

    def test_a_silent_service_is_not_waited_for(self):
        backdate(self.operation, timedelta(minutes=31))
        data = self.abort(self.fixture.owner)
        self.assertEqual(data["state"], enums.DRStates.ABORTED)
        self.assertEqual(data["reason_code"], enums.DRReasonCodes.ABORTED)

    def test_staff_end_it_at_once(self):
        data = self.abort(self.fixture.staff)
        self.assertEqual(data["state"], enums.DRStates.ABORTED)

    def test_an_aborted_event_records_the_aborted_reason(self):
        self.event(self.operation, 2, "aborted")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, enums.DRStates.ABORTED)
        self.assertEqual(self.operation.reason_code, enums.DRReasonCodes.ABORTED)


class WatchdogTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()
        self.event(self.operation, 1, "started", stage="snapshot")

    def test_an_operation_silent_for_hours_fails(self):
        backdate(self.operation, timedelta(hours=7))
        tasks.fail_stale_dr_operations()
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, enums.DRStates.FAILED)
        self.assertEqual(self.operation.reason_code, enums.DRReasonCodes.INTERNAL_ERROR)
        self.assertTrue(
            Event.objects.filter(event_type=EventType.DR_OPERATION_TIMED_OUT).exists()
        )
        failed = Event.objects.get(event_type=EventType.DR_OPERATION_FAILED)
        self.assertEqual(failed.context["reason_code"], "internal-error")
        # The infosystem is free for the next one.
        self.enqueue()

    def test_a_silent_validation_leaves_an_inconclusive_run(self):
        models.DROperation.objects.filter(pk=self.operation.pk).update(
            operation=enums.DROperations.VALIDATE
        )
        backdate(self.operation, timedelta(hours=7))
        tasks.fail_stale_dr_operations()
        run = models.DRValidationRun.objects.get(operation=self.operation)
        self.assertEqual(run.verdict, enums.DRValidationVerdicts.INCONCLUSIVE)
        self.assertEqual(run.reason_code, enums.DRReasonCodes.INTERNAL_ERROR)

    def test_a_recently_heard_operation_is_left_alone(self):
        backdate(self.operation, timedelta(hours=7))
        self.event(self.operation, 2, "progress", progressPercent=10)
        tasks.fail_stale_dr_operations()
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, enums.DRStates.RUNNING)

    def test_the_watchdog_runs_hourly(self):
        schedule = InfosystemExtension.celery_tasks()[
            "infosystem-fail-stale-dr-operations"
        ]
        self.assertEqual(schedule["schedule"], timedelta(hours=1))


class EventFormatTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()

    def assertRefused(self, response, field):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(field, response.data)

    def test_seq_beyond_its_column_is_refused(self):
        response = self.event(self.operation, 2**31, "started")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        with self.assertRaises(Exception) as caught:
            protocol.apply_event(
                self.operation,
                self.agent,
                {"protocolVersion": "1.0", "seq": 2**31, "event": "started"},
            )
        self.assertIn("seq", cast(Any, caught.exception).detail)

    def test_a_revision_is_a_utc_time(self):
        for revision in ("latest", "../2026-11-25T10-00-00Z", "2026-11-25"):
            response = self.event(
                self.operation, 1, "package-stored", **stored(revision=revision)
            )
            self.assertRefused(response, "revision")

    def test_the_index_checksum_is_a_sha256(self):
        response = self.event(
            self.operation, 1, "package-stored", **stored(indexChecksum="cd")
        )
        self.assertRefused(response, "indexChecksum")

    def test_capture_and_consistency_are_from_the_vocabulary(self):
        response = self.event(
            self.operation,
            1,
            "package-stored",
            **stored(capture={"mode": "full", "note": "rbd export of volume-123"}),
        )
        self.assertRefused(response, "capture")
        response = self.event(
            self.operation,
            1,
            "package-stored",
            **stored(consistency={"web": {"achieved": "mostly", "skewObservedMs": 3}}),
        )
        self.assertRefused(response, "consistency")

    def test_the_index_is_checked_and_bounded(self):
        bad = index(note="rbd export of volume-123")
        response = self.event(self.operation, 1, "package-stored", **stored(index=bad))
        self.assertRefused(response, "index")
        bad = index()
        bad["artifacts"]["../escape"] = {"sizeBytes": 1, "sha256": "c" * 64}
        response = self.event(self.operation, 1, "package-stored", **stored(index=bad))
        self.assertRefused(response, "index")
        with mock.patch.object(protocol, "MAX_INDEX_BYTES", 100):
            response = self.event(self.operation, 1, "package-stored", **stored())
        self.assertRefused(response, "index")

    def test_a_valid_package_is_stored_without_the_index_on_the_event(self):
        response = self.event(self.operation, 1, "package-stored", **stored())
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        package = models.DRPackage.objects.get(environment=self.environment)
        self.assertEqual(package.index, index())
        event_row = models.DREvent.objects.get(operation=self.operation)
        self.assertNotIn("index", event_row.payload)

    def test_a_stored_revision_is_never_rewritten(self):
        other = self.enqueue_after_finishing(self.operation)
        package = models.DRPackage.objects.get(environment=self.environment)
        response = self.event(
            other, 1, "package-stored", **stored(sizeBytes=99, index=index())
        )
        self.assertRefused(response, "revision")
        package.refresh_from_db()
        self.assertEqual((package.operation, package.size_bytes), (self.operation, 10))

    def enqueue_after_finishing(self, operation):
        self.event(operation, 1, "package-stored", **stored())
        self.event(operation, 2, "completed")
        other = self.enqueue()
        self.fetch_operation(other)
        return other

    def fetch_operation(self, operation):
        self.client.force_authenticate(self.agent)
        self.client.get(url(OPERATIONS), {"state": "PENDING"})
        operation.refresh_from_db()

    def test_only_a_backup_stores_a_package(self):
        models.DROperation.objects.filter(pk=self.operation.pk).update(
            operation=enums.DROperations.VALIDATE
        )
        response = self.event(self.operation, 1, "package-stored", **stored())
        self.assertRefused(response, "event")
        self.assertFalse(models.DRPackage.objects.exists())


class EnqueueLockTest(DrimApiBase):
    def test_the_policy_row_is_locked_before_the_busy_check(self):
        with CaptureQueriesContext(connection) as queries:
            self.enqueue()
        locks = [
            q["sql"]
            for q in queries.captured_queries
            if "FOR UPDATE" in q["sql"] and '"infosystem_drpolicy"' in q["sql"]
        ]
        self.assertTrue(locks)


class DetailVisibilityTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()
        self.package = models.DRPackage.objects.create(
            environment=self.environment,
            operation=self.operation,
            revision=REVISION,
            manifest=self.operation.manifest,
            index=index(),
        )
        self.reader = self.fixture.admin
        self.client.force_authenticate(self.reader)
        # The project's admin sees the infosystem and its operations…
        self.assertEqual(
            self.client.get(
                reverse(
                    "infosystem-environment-detail",
                    kwargs={"uuid": self.environment.uuid.hex},
                )
            ).status_code,
            status.HTTP_200_OK,
        )

    def paths(self):
        return {
            "manifest": self.environment_url("dr_manifest"),
            "preflight": self.environment_url("dr_preflight"),
            "command": url(OPERATIONS, self.operation, "command"),
            "timeline": url(OPERATIONS, self.operation, "timeline"),
            "package": url("infosystem-dr-package", self.package),
        }

    def test_the_layout_is_hidden_from_readers(self):
        self.client.force_authenticate(self.reader)
        self.assertEqual(
            self.client.get(url(OPERATIONS, self.operation)).status_code,
            status.HTTP_200_OK,
        )
        for name, path in self.paths().items():
            self.assertEqual(
                self.client.get(path).status_code, status.HTTP_403_FORBIDDEN, name
            )

    def test_the_owner_reads_it(self):
        self.client.force_authenticate(self.fixture.owner)
        for name, path in self.paths().items():
            self.assertEqual(
                self.client.get(path).status_code, status.HTTP_200_OK, name
            )

    def test_the_service_reads_its_command_and_timeline(self):
        self.client.force_authenticate(self.agent)
        for name in ("command", "timeline"):
            self.assertEqual(
                self.client.get(self.paths()[name]).status_code,
                status.HTTP_200_OK,
                name,
            )

    def test_the_team_manager_reads_the_layout_and_a_viewer_does_not(self):
        grant_shipped_permissions()
        manager = structure_factories.UserFactory()
        viewer = structure_factories.UserFactory()
        self.environment.add_user(manager, InfosystemRole.MANAGER)
        self.environment.add_user(viewer, InfosystemRole.VIEWER)
        for user, expected in (
            (manager, status.HTTP_200_OK),
            (viewer, status.HTTP_403_FORBIDDEN),
        ):
            self.client.force_authenticate(user)
            for name, path in self.paths().items():
                self.assertEqual(
                    self.client.get(path).status_code, expected, (user, name)
                )


STORES = "infosystem-dr-store"
PROFILES = "infosystem-dr-profile"


class StoreAndProfileTest(DrimApiBase):
    def create_store(self, endpoint):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            url(STORES),
            {
                "name": "s3",
                "customer": self.customer.uuid.hex,
                "endpoint": endpoint,
                "bucket": "b",
                "access_key": "AKIA-key",
                "secret_key": "secret",
            },
        )

    def test_a_store_endpoint_is_a_public_http_url(self):
        for endpoint in (
            "ftp://s3.example.com",
            "http://127.0.0.1:9000",
            "http://localhost:9000",
            "http://169.254.169.254/latest",
            "http://[::1]:9000",
            "http://metadata.google.internal",
        ):
            response = self.create_store(endpoint)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, endpoint
            )
            self.assertIn("endpoint", response.data)
        with mock.patch(
            "socket.getaddrinfo", return_value=[(0, 0, 0, "", ("203.0.113.5", 0))]
        ):
            response = self.create_store("https://s3.example.com")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_client_side_encryption_is_refused_until_a_dr_service_has_it(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            url(STORES, self.store), {"encryption": "client-side"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("encryption", response.data)
        response = self.client.patch(url(STORES, self.store), {"encryption": "sse-kms"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_no_backup_goes_to_a_client_side_store(self):
        # One set before the setting was refused.
        models.DRStore.objects.filter(pk=self.store.pk).update(
            encryption=enums.DREncryption.CLIENT_SIDE
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.environment_url("dr_operation"), {"operation": "backup"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("store", response.data)
        self.assertFalse(models.DROperation.objects.exists())

    def test_a_local_store_may_be_allowed(self):
        with override_settings(
            WALDUR_INFOSYSTEM={
                **settings.WALDUR_INFOSYSTEM,
                "DR_STORE_ALLOW_LOCAL_ENDPOINTS": True,
            }
        ):
            response = self.create_store("http://127.0.0.1:9000")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_the_access_key_is_shown_only_to_who_may_change_it(self):
        path = url(STORES, self.store)
        self.client.force_authenticate(self.fixture.owner)
        self.assertEqual(self.client.get(path).data["access_key"], "key")
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(path)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("access_key", response.data)

    def test_a_profile_stays_with_its_organization(self):
        profile = models.DRProfile.objects.create(customer=self.customer, name="p")
        other = structure_factories.CustomerFactory()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.patch(
            url(PROFILES, profile), {"customer": other.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        profile.refresh_from_db()
        self.assertEqual(profile.customer, self.customer)

    def test_a_profile_targets_only_an_offering_the_caller_sees(self):
        hidden = marketplace_factories.OfferingFactory(shared=False)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            url(PROFILES),
            {
                "name": "p",
                "customer": self.customer.uuid.hex,
                "target_offering": hidden.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("target_offering", response.data)
        response = self.client.post(
            url(PROFILES),
            {
                "name": "p",
                "customer": self.customer.uuid.hex,
                "target_offering": self.offering.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_profile_has_the_shape_the_drim_schemas_give_it(self):
        self.client.force_authenticate(self.fixture.owner)
        for field, malformed in (
            ("platform", "ab"),
            ("platform", {"vm": "openstack"}),
            ("networks", {"not": "a list"}),
            ("capability", {"landingZones": []}),
            ("capability", {"metadata": "x"}),
        ):
            response = self.client.post(
                url(PROFILES),
                {"name": "p", "customer": self.customer.uuid.hex, field: malformed},
                format="json",
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, (field, malformed)
            )
        response = self.client.post(
            url(PROFILES),
            {
                "name": "p",
                "customer": self.customer.uuid.hex,
                "platform": {"vm": {"provider": "openstack", "region": "dr"}},
                "capability_name": "rhosp17",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        profile = models.DRProfile.objects.get(uuid=response.data["uuid"])
        response = self.client.patch(
            url(PROFILES, profile), {"platform": "ab"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OperationListQueriesTest(DrimApiBase):
    def test_the_list_reads_a_fixed_number_of_queries(self):
        operations = [
            models.DROperation(
                environment=self.environment,
                operation=enums.DROperations.BACKUP,
                state=enums.DRStates.COMPLETED,
            )
            for _ in range(50)
        ]
        models.DROperation.objects.bulk_create(operations)
        models.DREvent.objects.bulk_create(
            models.DREvent(
                operation=op,
                seq=seq,
                event=enums.DREvents.PROGRESS,
                payload={"stage": "upload", "progressPercent": seq * 10},
            )
            for op in operations
            for seq in range(3)
        )
        self.client.force_authenticate(self.fixture.owner)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url(OPERATIONS), {"page_size": 50})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Not one per operation: the events come in one prefetch.
        self.assertLessEqual(len(queries), 10)
        self.assertEqual(len(response.data), 50)

    def test_the_agent_polls_for_operations_waiting_for_input(self):
        waiting = models.DROperation.objects.create(
            environment=self.environment,
            operation=enums.DROperations.BACKUP,
            state=enums.DRStates.WAITING_INPUT,
            claimed_by=self.agent,
        )
        self.client.force_authenticate(self.agent)
        response = self.client.get(url(OPERATIONS), {"state": "WAITING_INPUT"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["uuid"] for row in response.data], [waiting.uuid.hex])


class SmallItemsTest(AgentOperationBase):
    def test_steps_name_gate_waits_and_boots(self):
        self.fetch()
        for seq, step in enumerate(("waiting", "booting"), 1):
            self.event(self.operation, seq, "progress", detail={"step": step})
        steps = [
            e.payload["detail"]["step"]
            for e in models.DREvent.objects.filter(operation=self.operation).order_by(
                "seq"
            )
        ]
        self.assertEqual(steps, ["waiting", "booting"])

    @freeze_time(START + timedelta(minutes=10))
    def test_the_estimate_starts_from_the_progress_at_the_upload_start(self):
        events = [
            event(0, "snapshot", 20),
            # The upload opens without a percentage: it starts at 20%.
            *disk("web-1", 2, 10, percents=(None, 60)),
        ]
        result = timing.timing(operation(), events)
        # 40 of the remaining 80 points in 8 minutes: 8 more.
        self.assertEqual(result["eta_seconds"], 480)
