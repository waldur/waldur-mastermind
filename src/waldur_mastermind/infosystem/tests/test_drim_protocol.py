from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core.models import Feature
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models

from .test_drim_manifest import DrimSystemBase

OPERATIONS = "infosystem-dr-operation"


def url(name, obj=None, action=None):
    if obj is None:
        return reverse(f"{name}-list")
    path = reverse(f"{name}-detail", kwargs={"uuid": obj.uuid.hex})
    return path + (f"{action}/" if action else "")


class DrimApiBase(DrimSystemBase):
    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        CustomerRole.OWNER.add_permission(PermissionEnum.REQUEST_DR_OPERATION)
        InfosystemRole.DR_SERVICE.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        InfosystemRole.DR_SERVICE.add_permission(PermissionEnum.EXECUTE_DR_OPERATION)
        self.store = models.DRStore.objects.create(
            customer=self.customer,
            name="lab",
            endpoint="http://127.0.0.1:13900",
            bucket="drim-packages",
            access_key="key",
            secret_key="secret",
        )
        self.policy = models.DRPolicy.objects.create(
            environment=self.environment, store=self.store
        )
        # Every operation is executed by an external DR service in the team.
        self.agent = structure_factories.UserFactory()
        self.environment.add_user(self.agent, InfosystemRole.DR_SERVICE)

    def environment_url(self, action):
        return (
            reverse(
                "infosystem-environment-detail",
                kwargs={"uuid": self.environment.uuid.hex},
            )
            + f"{action}/"
        )

    def enqueue(self):
        self.client.force_authenticate(self.fixture.owner)
        with self.captureOnCommitCallbacks(execute=False):
            response = self.client.post(
                self.environment_url("dr_operation"), {"operation": "backup"}
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return models.DROperation.objects.get(uuid=response.data["uuid"])

    def event(self, operation, seq, event, user=None, **fields):
        self.client.force_authenticate(user or self.agent)
        return self.client.post(
            url(OPERATIONS, operation, "events"),
            {"protocolVersion": "1.0", "seq": seq, "event": event, **fields},
            format="json",
        )


class DrimInfosystemEnvironmentActionsTest(DrimApiBase):
    def test_owner_queues_a_backup_for_the_dr_service(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.environment_url("dr_operation"), {"operation": "backup"}
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertNotIn("executor", response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        # It waits for the DR service to claim it: Waldur runs nothing itself.
        self.assertEqual(operation.state, enums.DRStates.PENDING)
        self.assertIsNone(operation.claimed_by)
        self.assertEqual(
            operation.manifest["metadata"]["id"], str(self.environment.uuid)
        )

    def test_one_operation_at_a_time(self):
        self.enqueue()
        response = self.client.post(
            self.environment_url("dr_operation"), {"operation": "backup"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_member_may_not_start_one(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(
            self.environment_url("dr_operation"), {"operation": "backup"}
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_routes_404_while_the_module_is_off(self):
        Feature.objects.filter(key=enums.DISASTER_RECOVERY).update(value=False)
        self.client.force_authenticate(self.fixture.staff)
        for path in (
            self.environment_url("dr_manifest"),
            self.environment_url("dr_policy"),
            url(OPERATIONS),
            url("infosystem-dr-package"),
            url("infosystem-dr-store"),
        ):
            self.assertEqual(
                self.client.get(path).status_code, status.HTTP_404_NOT_FOUND, path
            )

    def test_manifest_and_preflight_preview(self):
        profile = models.DRProfile.objects.create(
            customer=self.customer, name="lab dr", capability={}
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.put(
            self.environment_url("dr_policy"),
            {"profiles": [profile.uuid.hex], "rpo": "24h"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.patch(
            reverse("infosystem-dr-profile-detail", kwargs={"uuid": profile.uuid.hex}),
            {"capability_name": "rhosp17"},
            format="json",
        )
        manifest = self.client.get(self.environment_url("dr_manifest")).data
        self.assertEqual(manifest["errors"], [])
        self.assertEqual(manifest["manifest"]["metadata"]["labels"], {"rpo": "1d"})
        report = self.client.get(self.environment_url("dr_preflight")).data
        self.assertEqual(report["target"], "rhosp17")
        self.assertEqual(report["blocking"], 0)

    def test_secrets_are_names_only(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.put(
            self.environment_url("dr_policy"),
            {"secrets_required": [{"name": "db", "value": "hunter2"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_misspelt_check_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.put(
            self.environment_url("dr_policy"),
            {"application_checks": [{"type": "tpc", "target": "db-1:5432"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_checks_naming_environment_components_are_accepted(self):
        # The checks editor offers the infosystem's components, not the
        # manifest's per-instance names; the manifest expands them.
        checks = [
            {"type": "http", "target": "web:443", "expectStatus": 200},
            {"type": "tcp", "from": "web", "target": "db:5432"},
        ]
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.put(
            self.environment_url("dr_policy"),
            {"application_checks": checks},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.application_checks, checks)
        report = self.client.get(self.environment_url("dr_preflight")).data
        self.assertEqual(
            [
                row
                for row in report["rows"]
                if row["support"] == "unsupported" and row["item"].startswith("check ")
            ],
            [],
        )


class DrimProtocolTest(DrimApiBase):
    def setUp(self):
        super().setUp()
        self.operation = self.enqueue()

    def fetch(self):
        self.client.force_authenticate(self.agent)
        response = self.client.get(url(OPERATIONS), {"state": "PENDING"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_the_agent_fetches_and_claims_its_operation(self):
        rows = self.fetch().data
        self.assertEqual([r["uuid"] for r in rows], [self.operation.uuid.hex])
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.claimed_by, self.agent)
        command = self.client.get(url(OPERATIONS, self.operation, "command")).data
        self.assertEqual(command["taskId"], self.operation.uuid.hex)
        self.assertEqual(command["operation"], "backup")
        self.assertIn("manifest", command)
        self.assertEqual(command["store"]["bucket"], present(self.policy.store).bucket)
        self.assertNotIn("secret_key", command["store"])

    def test_events_move_the_state_and_duplicates_are_ignored(self):
        self.fetch()
        response = self.event(self.operation, 1, "started", stage="snapshot")
        self.assertEqual(response.data, {"applied": True, "state": "RUNNING"})
        again = self.event(self.operation, 1, "progress", progressPercent=50)
        self.assertEqual(again.data["applied"], False)
        self.event(self.operation, 2, "progress", stage="upload", progressPercent=40)
        self.operation.refresh_from_db()
        self.assertEqual(
            (self.operation.stage, self.operation.progress_percent), ("upload", 40)
        )

    def test_only_the_claimant_reports(self):
        self.fetch()
        other = structure_factories.UserFactory(is_staff=True)
        response = self.event(self.operation, 1, "started", user=other)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_nothing_outside_the_vocabulary_is_stored(self):
        self.fetch()
        self.client.force_authenticate(self.agent)
        self.client.post(
            url(OPERATIONS, self.operation, "events"),
            {
                "protocolVersion": "1.0",
                "seq": 1,
                "event": "progress",
                "stage": "snapshot",
                "message": "rbd export of volume-123 from pool volumes",
                "traceback": "…",
            },
            format="json",
        )
        event = models.DREvent.objects.get(operation=self.operation)
        self.assertEqual(event.payload, {"stage": "snapshot"})
        bad = self.event(self.operation, 2, "failed", reasonCode="disk on fire")
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)
        bad = self.event(self.operation, 2, "progress", stage="rbd-export")
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

    def test_progress_detail_keeps_only_names_paths_steps_and_counters(self):
        self.fetch()
        component = self.operation.manifest["spec"]["components"][0]["name"]
        self.event(
            self.operation,
            1,
            "progress",
            stage="upload",
            progressPercent=30,
            detail={
                "component": component,
                "artifact": f"snapshots/vm/{component}/disk-0",
                "step": "reading",
                "bytesDone": 1024,
                "bytesTotal": 4096,
                "itemsDone": 1,
                "itemsTotal": 5,
                "message": "rbd export of volume-123 from pool volumes",
            },
        )
        self.event(
            self.operation,
            2,
            "progress",
            detail={
                "component": "not-in-the-manifest",
                "artifact": "../../etc/passwd",
                "step": "rbd-export volumes/volume-123",
                "bytesDone": -1,
                "itemsDone": True,
            },
        )
        first, second = models.DREvent.objects.filter(
            operation=self.operation
        ).order_by("seq")
        self.assertEqual(
            first.payload["detail"],
            {
                "component": component,
                "artifact": f"snapshots/vm/{component}/disk-0",
                "step": "reading",
                "bytesDone": 1024,
                "bytesTotal": 4096,
                "itemsDone": 1,
                "itemsTotal": 5,
            },
        )
        self.assertNotIn("detail", second.payload)

    def test_the_timeline_and_latest_detail_are_visible_to_the_owner(self):
        self.fetch()
        self.event(self.operation, 1, "started", stage="snapshot")
        self.event(
            self.operation,
            2,
            "progress",
            stage="upload",
            progressPercent=20,
            detail={"step": "preparing", "itemsDone": 0, "itemsTotal": 5},
        )
        self.client.force_authenticate(self.fixture.owner)
        timeline = self.client.get(url(OPERATIONS, self.operation, "timeline"))
        self.assertEqual(timeline.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(e["seq"], e["event"], e["stage"]) for e in timeline.data],
            [(1, "started", "snapshot"), (2, "progress", "upload")],
        )
        self.assertEqual(timeline.data[1]["detail"]["step"], "preparing")
        row = self.client.get(url(OPERATIONS, self.operation)).data
        self.assertEqual(
            row["progress_detail"],
            {"step": "preparing", "itemsDone": 0, "itemsTotal": 5},
        )

    def test_the_policy_lists_its_dr_services_with_last_seen(self):
        self.client.force_authenticate(self.fixture.owner)
        policy = self.client.get(self.environment_url("dr_policy")).data
        self.assertEqual(
            [(s["uuid"], s["role"]) for s in policy["dr_services"]],
            [(self.agent.uuid.hex, InfosystemRole.DR_SERVICE.name)],
        )
        self.assertIsNone(policy["dr_services"][0]["last_seen"])
        self.fetch()
        self.event(self.operation, 1, "started", stage="snapshot")
        self.client.force_authenticate(self.fixture.owner)
        policy = self.client.get(self.environment_url("dr_policy")).data
        event = models.DREvent.objects.get(operation=self.operation)
        self.assertEqual(policy["dr_services"][0]["last_seen"], event.received_at)

    def test_the_timeline_is_hidden_from_strangers(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(url(OPERATIONS, self.operation, "timeline"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_store_changed_mid_backup_does_not_move_the_package(self):
        self.fetch()
        other = models.DRStore.objects.create(
            customer=self.customer,
            name="elsewhere",
            endpoint="http://127.0.0.1:13901",
            bucket="other",
            access_key="key",
            secret_key="secret",
        )
        self.policy.store = other
        self.policy.save()
        command = self.client.get(url(OPERATIONS, self.operation, "command")).data
        self.assertEqual(command["store"]["bucket"], self.store.bucket)
        self.event(
            self.operation,
            1,
            "package-stored",
            revision="2026-11-25T10-00-00Z",
            sizeBytes=10,
            indexChecksum="cd" * 32,
            packageFormatVersion="2.0.0",
            index={"artifacts": {}},
        )
        package = models.DRPackage.objects.get(environment=self.environment)
        self.assertEqual(package.store, self.store)

    def test_package_stored_registers_the_package(self):
        self.fetch()
        index = {"artifacts": {"manifest.yaml": {"sizeBytes": 10, "sha256": "ab" * 32}}}
        self.event(
            self.operation,
            1,
            "package-stored",
            revision="2026-11-25T10-00-00Z",
            sizeBytes=10,
            indexChecksum="cd" * 32,
            packageFormatVersion="2.0.0",
            index=index,
            capture={"mode": "full", "method": "rbd-export"},
        )
        self.event(self.operation, 2, "completed")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, enums.DRStates.COMPLETED)
        package_row = models.DRPackage.objects.get(environment=self.environment)
        self.assertEqual(package_row.index, index)
        self.assertEqual(package_row.manifest, self.operation.manifest)
        late = self.event(self.operation, 3, "progress", progressPercent=1)
        self.assertEqual(late.status_code, status.HTTP_400_BAD_REQUEST)

        self.client.force_authenticate(self.fixture.owner)
        listed = self.client.get(
            url("infosystem-dr-package"),
            {"environment_uuid": self.environment.uuid.hex},
        ).data
        self.assertEqual(listed[0]["artifacts_count"], 1)
        detail = self.client.get(url("infosystem-dr-package", package_row)).data
        self.assertEqual(detail["index"], index)

    def test_abort_ends_an_unclaimed_operation(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url(OPERATIONS, self.operation, "abort"))
        self.assertEqual(response.data["state"], enums.DRStates.ABORTED)

    def test_a_stranger_sees_no_operation(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        self.assertEqual(self.client.get(url(OPERATIONS)).data, [])
