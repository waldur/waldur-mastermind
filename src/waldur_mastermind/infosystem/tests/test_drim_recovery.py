import copy
from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models, tasks
from waldur_mastermind.infosystem.drim import gates, preflight, recovery
from waldur_mastermind.infosystem.drim import manifest as manifest_module

from .test_drim_hardening import backdate
from .test_drim_protocol import OPERATIONS, url
from .test_drim_validation import ValidationBase

GATES = "infosystem-dr-gate"
APPROVAL_ID = "a" * 32
SECRET_ID = "b" * 32


def lab_manifest():
    """Six components in four dependency levels: db 10, app 20, web 30,
    bastion 40."""

    def vm(name, boot, size=10):
        return {
            "name": name,
            "type": "vm",
            "targetRef": "vm",
            "disks": [{"name": "root", "role": "system", "sizeGiB": size}],
            "restore": {"method": "volume-import", "bootOrder": boot},
        }

    def gate(target):
        return {
            "check": "tcp",
            "from": "dr-service",
            "target": target,
            "timeoutSeconds": 600,
        }

    relationships = [
        {
            "from": app,
            "to": "db-1",
            "type": "depends-on",
            "startupGate": gate("db-1:5432"),
        }
        for app in ("app-1", "app-2")
    ]
    relationships += [
        {
            "from": web,
            "to": app,
            "type": "depends-on",
            "startupGate": gate(f"{app}:8080"),
        }
        for web in ("web-1", "web-2")
        for app in ("app-1", "app-2")
    ]
    relationships += [
        {"from": "bastion-1", "to": web, "type": "depends-on"}
        for web in ("web-1", "web-2")
    ]
    return {
        "apiVersion": "drim/v1beta1",
        "kind": "Infosystem",
        "metadata": {"name": "lab", "id": "0d9f7c2e-0000-4000-8000-000000000000"},
        "spec": {
            "components": [
                vm("db-1", 10, size=100),
                vm("app-1", 20),
                vm("app-2", 20),
                vm("web-1", 30),
                vm("web-2", 30),
                vm("bastion-1", 40),
            ],
            "relationships": relationships,
            "secretsRequired": [
                {"name": "db-password", "consumedBy": ["db-1"]},
                {"name": "tls-key", "consumedBy": ["web-1", "web-2"]},
            ],
            "validation": {
                "levels": [
                    {"name": "package", "checks": [{"type": "checksum"}]},
                    {
                        "name": "application",
                        "checks": [
                            {
                                "type": "tcp",
                                "from": "dr-service",
                                "target": "db-1:5432",
                            },
                            {
                                "type": "http",
                                "from": "dr-service",
                                "target": "web-1:443/",
                            },
                            {
                                "type": "http",
                                "from": "dr-service",
                                "target": "web-2:443/",
                            },
                        ],
                    },
                ]
            },
            "launchModes": {"recovery": {"dnsCutover": {"manual": True}}},
            "recovery": {
                "gates": [
                    {
                        "id": APPROVAL_ID,
                        "position": "before-transfer",
                        "kind": "approval",
                        "title": "Approve the recovery",
                        "timeoutSeconds": 86400,
                        "approvalsRequired": 2,
                    },
                    {
                        "id": SECRET_ID,
                        "position": "after-restore",
                        "kind": "secret",
                        "title": "Database password",
                        "timeoutSeconds": 3600,
                        "secrets": ["db-password"],
                        "confirmationsRequired": 2,
                    },
                ]
            },
        },
    }


def descriptor():
    return preflight.known_descriptors()["rhosp17"]


class RecoveryPlanDerivationTest(SimpleTestCase):
    def test_stages_follow_the_dependency_levels_with_gates_between(self):
        plan = recovery.derive(lab_manifest(), descriptor())
        self.assertEqual(plan["errors"], [])
        self.assertEqual(
            [stage["key"] for stage in plan["stages"]],
            [
                f"gate-{APPROVAL_ID}",
                "transfer",
                "restore",
                f"gate-{SECRET_ID}",
                "boot-1",
                "boot-2",
                "boot-3",
                "boot-4",
                "checks",
                "handover",
            ],
        )
        boots = {s["key"]: s for s in plan["stages"] if s["key"].startswith("boot")}
        self.assertEqual(boots["boot-1"]["components"], ["db-1"])
        self.assertEqual(boots["boot-2"]["components"], ["app-1", "app-2"])
        self.assertEqual(boots["boot-3"]["components"], ["web-1", "web-2"])
        self.assertEqual(boots["boot-4"]["components"], ["bastion-1"])
        # The startup gates on the edges into a level are noted on it.
        self.assertTrue(any("db-1:5432" in n for n in boots["boot-2"]["notes"]))
        self.assertTrue(any("app-1:8080" in n for n in boots["boot-3"]["notes"]))
        self.assertEqual(boots["boot-1"]["notes"], [])
        gate = plan["stages"][0]
        self.assertEqual(gate["kind"], "gate")
        self.assertEqual(gate["gate"], APPROVAL_ID)

    def test_descriptor_basis_matches_the_throughput_arithmetic(self):
        plan = recovery.derive(lab_manifest(), descriptor())
        stages = {s["key"]: s for s in plan["stages"]}
        self.assertEqual(stages["transfer"]["basis"], enums.DRRecoveryBases.DESCRIPTOR)
        self.assertEqual(stages["restore"]["basis"], enums.DRRecoveryBases.DESCRIPTOR)
        self.assertEqual(stages["boot-1"]["basis"], enums.DRRecoveryBases.DEFAULT)
        gib = 150
        self.assertEqual(
            stages["transfer"]["estimate_seconds"],
            round(gib * 1024**3 / 1e6 / 19.1),
        )
        self.assertEqual(stages["restore"]["estimate_seconds"], 300)
        self.assertEqual(
            plan["estimate_seconds"],
            sum(s["estimate_seconds"] for s in plan["stages"]),
        )

    def test_measured_runs_take_precedence_over_defaults(self):
        measured = recovery.Measured(
            package_size_bytes=40 * 10**9,
            backup_mbps=80.0,
            validation_seconds={"infrastructure": 400, "application": 90},
        )
        plan = recovery.derive(lab_manifest(), None, measured=measured)
        stages = {s["key"]: s for s in plan["stages"]}
        self.assertEqual(
            stages["transfer"]["basis"], enums.DRRecoveryBases.MEASURED_BACKUP
        )
        self.assertEqual(stages["transfer"]["estimate_seconds"], 500)
        self.assertEqual(
            stages["boot-2"]["basis"], enums.DRRecoveryBases.MEASURED_VALIDATION
        )
        self.assertEqual(stages["boot-2"]["estimate_seconds"], 100)
        self.assertEqual(
            stages["checks"]["basis"], enums.DRRecoveryBases.MEASURED_VALIDATION
        )
        self.assertEqual(stages["checks"]["estimate_seconds"], 90)
        self.assertEqual(stages["restore"]["basis"], enums.DRRecoveryBases.DEFAULT)

    def test_without_anything_measured_or_declared_the_defaults_say_so(self):
        plan = recovery.derive(lab_manifest())
        stages = {s["key"]: s for s in plan["stages"]}
        self.assertEqual(stages["transfer"]["basis"], enums.DRRecoveryBases.DEFAULT)
        self.assertIn("assumed", stages["transfer"]["notes"][0])
        self.assertIn(
            enums.DRRecoveryGapKinds.NO_TARGET_PROFILE,
            [gap["kind"] for gap in plan["gaps"]],
        )

    def test_total_against_the_rto(self):
        self.assertIsNone(recovery.derive(lab_manifest(), descriptor())["within_rto"])
        self.assertTrue(
            recovery.derive(lab_manifest(), descriptor(), 7 * 86400)["within_rto"]
        )
        tight = recovery.derive(lab_manifest(), descriptor(), 3600)
        self.assertFalse(tight["within_rto"])
        self.assertEqual(tight["rto_seconds"], 3600)
        row = recovery.rto_row(tight)
        assert row is not None
        self.assertEqual(row["support"], "unsupported")
        self.assertIn("cannot meet its own RTO", row["why"])
        self.assertIn("transfer descriptor", row["evidence"])

    def test_the_manifest_label_is_the_rto_without_a_policy(self):
        manifest = lab_manifest()
        manifest["metadata"]["labels"] = {"rto": "8h"}
        self.assertEqual(
            recovery.derive(manifest, descriptor())["rto_seconds"], 8 * 3600
        )

    def test_gaps(self):
        plan = recovery.derive(lab_manifest(), descriptor())
        gaps = {(gap["kind"], gap["subject"]) for gap in plan["gaps"]}
        # db-password has custodians; tls-key does not.
        self.assertIn((enums.DRRecoveryGapKinds.SECRET_WITHOUT_SOURCE, "tls-key"), gaps)
        self.assertNotIn(
            (enums.DRRecoveryGapKinds.SECRET_WITHOUT_SOURCE, "db-password"), gaps
        )
        unchecked = {
            s for k, s in gaps if k == enums.DRRecoveryGapKinds.COMPONENT_WITHOUT_CHECKS
        }
        self.assertEqual(unchecked, {"app-1", "app-2", "bastion-1"})
        # Both apps depend on the one database; the apps and webs come in
        # pairs.
        spof = {
            s for k, s in gaps if k == enums.DRRecoveryGapKinds.SINGLE_POINT_OF_FAILURE
        }
        self.assertEqual(spof, {"db-1"})
        self.assertNotIn(
            enums.DRRecoveryGapKinds.NO_TARGET_PROFILE, {k for k, _ in gaps}
        )

    def test_a_cycle_is_an_error_not_a_plan(self):
        manifest = lab_manifest()
        manifest["spec"]["relationships"].append(
            {"from": "db-1", "to": "bastion-1", "type": "depends-on"}
        )
        plan = recovery.derive(manifest, descriptor())
        self.assertEqual(plan["stages"], [])
        self.assertTrue(plan["errors"])

    def test_the_gates_block_validates_against_the_schema(self):
        manifest = lab_manifest()
        self.assertFalse(
            [e for e in preflight.schema_errors(manifest) if "recovery" in e]
        )
        broken = copy.deepcopy(manifest)
        broken["spec"]["recovery"]["gates"][0]["value"] = "s3cret"
        self.assertTrue([e for e in preflight.schema_errors(broken) if "recovery" in e])


class GateBase(ValidationBase):
    def setUp(self):
        super().setUp()
        InfosystemRole.DR_APPROVER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        InfosystemRole.DR_APPROVER.add_permission(PermissionEnum.APPROVE_DR_GATE)
        self.policy.secrets_required = [{"name": "db-password"}, {"name": "tls-key"}]
        self.policy.save()
        self.approvers = [structure_factories.UserFactory() for _ in range(2)]
        for approver in self.approvers:
            self.environment.add_user(approver, InfosystemRole.DR_APPROVER)

    def gate(self, kind=enums.DRGateKinds.APPROVAL, **fields):
        return models.DRGate.objects.create(
            policy=self.policy, kind=kind, title=fields.pop("title", kind), **fields
        )

    def gate_url(self, gate=None, action=None):
        if gate is None:
            return reverse(f"{GATES}-list") + (f"{action}/" if action else "")
        return url(GATES, gate, action)


class GateCrudTest(GateBase):
    def test_a_manager_creates_gates_and_a_viewer_reads_them(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.gate_url(),
            {
                "environment": self.environment.uuid.hex,
                "kind": "manual",
                "title": "Switch DNS",
                "position": "before-transfer",
                "timeout": "12h",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["timeout_seconds"], 12 * 3600)
        self.assertEqual(response.data["order"], 0)

        self.client.force_authenticate(self.viewer)
        listed = self.client.get(
            self.gate_url(), {"environment_uuid": self.environment.uuid.hex}
        )
        self.assertEqual(len(listed.data), 1)
        refused = self.client.post(
            self.gate_url(),
            {"environment": self.environment.uuid.hex, "kind": "manual", "title": "x"},
            format="json",
        )
        self.assertEqual(refused.status_code, status.HTTP_403_FORBIDDEN)
        gate = models.DRGate.objects.get()
        self.assertEqual(
            self.client.patch(self.gate_url(gate), {"title": "y"}).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_a_secret_gate_names_secrets_the_policy_requires(self):
        self.client.force_authenticate(self.fixture.owner)
        body = {
            "environment": self.environment.uuid.hex,
            "kind": "secret",
            "title": "Keys",
            "secret_names": ["db-password", "ssh-key"],
            "confirmations_required": 2,
        }
        response = self.client.post(self.gate_url(), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("ssh-key", str(response.data["secret_names"]))
        body["secret_names"] = ["db-password"]
        response = self.client.post(self.gate_url(), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_manual_gate_owner_role_must_exist(self):
        self.client.force_authenticate(self.manager)
        body = {
            "environment": self.environment.uuid.hex,
            "kind": "manual",
            "title": "Switch DNS",
            "owner_role": "NO.SUCH_ROLE",
        }
        response = self.client.post(self.gate_url(), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body["owner_role"] = InfosystemRole.MANAGER.name
        response = self.client.post(self.gate_url(), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_reorder(self):
        first = self.gate(title="first", order=0)
        second = self.gate(title="second", order=1)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.gate_url(action="reorder"),
            {
                "environment": self.environment.uuid.hex,
                "gates": [second.uuid.hex, first.uuid.hex],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([g["title"] for g in response.data], ["second", "first"])
        first.refresh_from_db()
        self.assertEqual(first.order, 1)
        incomplete = self.client.post(
            self.gate_url(action="reorder"),
            {"environment": self.environment.uuid.hex, "gates": [first.uuid.hex]},
            format="json",
        )
        self.assertEqual(incomplete.status_code, status.HTTP_400_BAD_REQUEST)
        self.client.force_authenticate(self.viewer)
        refused = self.client.post(
            self.gate_url(action="reorder"),
            {
                "environment": self.environment.uuid.hex,
                "gates": [first.uuid.hex, second.uuid.hex],
            },
            format="json",
        )
        self.assertEqual(refused.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_manifest_renders_the_runbook_and_the_gates(self):
        handover = self.gate(
            enums.DRGateKinds.MANUAL,
            title="Switch DNS",
            instructions="Point **billing** at the DR address.",
        )
        approval = self.gate(position=enums.DRGatePositions.BEFORE_TRANSFER, order=5)
        secret = self.gate(
            enums.DRGateKinds.SECRET,
            title="Database password",
            position=enums.DRGatePositions.AFTER_RESTORE,
            secret_names=["db-password"],
            confirmations_required=2,
        )
        built = manifest_module.build(self.environment)
        self.assertEqual(preflight.schema_errors(built), [])
        entries = built["spec"]["gates"]
        self.assertEqual(
            [e["id"] for e in entries],
            [approval.uuid.hex, secret.uuid.hex, handover.uuid.hex],
        )
        self.assertEqual(entries[0]["approvalsRequired"], 2)
        self.assertEqual(entries[1]["secrets"], ["db-password"])
        self.assertEqual(entries[1]["confirmationsRequired"], 2)
        self.assertNotIn("ownerRole", entries[2])
        runbook = built["metadata"]["runbook"]
        self.assertLess(runbook.index("approval"), runbook.index("Database password"))
        self.assertIn("Point **billing** at the DR address.", runbook)
        self.assertNotIn(self.manager.username, str(built))

    def test_the_policy_has_no_runbook_of_its_own(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.environment_url("dr_policy"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("runbook", response.data)
        self.assertFalse(
            any(field.name == "runbook" for field in models.DRPolicy._meta.fields)
        )


class RecoveryPlanApiTest(GateBase):
    def test_a_manager_reads_the_plan_of_the_newest_package(self):
        self.client.force_authenticate(self.manager)
        response = self.client.get(self.environment_url("dr_recovery_plan"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["source"], "manifest")
        kinds = [gap["kind"] for gap in response.data["gaps"]]
        self.assertIn(enums.DRRecoveryGapKinds.NO_PACKAGE, kinds)
        self.assertIn(enums.DRRecoveryGapKinds.NO_TARGET_PROFILE, kinds)

        self.store_package()
        response = self.client.get(self.environment_url("dr_recovery_plan"))
        self.assertEqual(response.data["source"], "package")
        self.assertEqual(response.data["revision"], "r1")
        keys = [stage["key"] for stage in response.data["stages"]]
        self.assertEqual(keys[:2], ["transfer", "restore"])
        # db-1 first: web-1 and web-2 depend on it.
        self.assertEqual(response.data["stages"][2]["components"], ["db-1", "mail-1"])

    def test_preflight_rto_row_is_the_plans_total(self):
        profile = models.DRProfile.objects.create(
            customer=self.customer, name="lab dr", capability=descriptor()
        )
        self.policy.profiles.add(profile)
        self.policy.rto_seconds = 60
        self.policy.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.environment_url("dr_preflight"))
        rows = [row for row in response.data["rows"] if row["area"] == "rto"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["support"], "unsupported")
        self.assertIn("recovery plan", rows[0]["item"])
        self.assertIn("basis:", rows[0]["evidence"])

    def test_a_profile_the_organization_does_not_have_is_refused(self):
        profile = models.DRProfile.objects.create(
            customer=self.customer, name="lab dr", capability=descriptor()
        )
        self.policy.profiles.add(profile)
        elsewhere = models.DRProfile.objects.create(
            customer=structure_factories.CustomerFactory(), name="theirs"
        )
        self.client.force_authenticate(self.fixture.owner)
        for action in ("dr_preflight", "dr_recovery_plan"):
            for uuid in ("0" * 32, "not-a-uuid", elsewhere.uuid.hex):
                response = self.client.get(
                    self.environment_url(action), {"profile_uuid": uuid}
                )
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, (action, uuid)
                )
            response = self.client.get(
                self.environment_url(action), {"profile_uuid": profile.uuid.hex}
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class RecoverBase(GateBase):
    def setUp(self):
        super().setUp()
        self.profile = models.DRProfile.objects.create(
            customer=self.customer, name="Lab DR", capability=descriptor()
        )
        self.policy.profiles.add(self.profile)
        self.package = self.store_package()

    def recover(self, user=None, **body):
        self.client.force_authenticate(user or self.fixture.owner)
        return self.client.post(
            self.environment_url("dr_operation"),
            {"operation": "recover", **body},
            format="json",
        )

    def start(self):
        response = self.recover()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        return operation

    def command(self, operation):
        self.client.force_authenticate(self.agent)
        return self.client.get(url(OPERATIONS, operation, "command")).data

    def wait_at(self, operation, gate, seq=1):
        response = self.event(
            operation,
            seq,
            "state-changed",
            state="WAITING_INPUT",
            instructionsRef=f"manifest:gates/{gate.uuid.hex}",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.DRGateRun.objects.get(operation=operation, gate_ref=gate.uuid.hex)

    def act(self, operation, action, user, **body):
        self.client.force_authenticate(user)
        return self.client.post(url(OPERATIONS, operation, action), body, format="json")


class RecoverEnqueueTest(RecoverBase):
    def test_recover_carries_the_package_its_target_and_the_gates(self):
        gate = self.gate()
        response = self.recover()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(operation.operation, enums.DROperations.RECOVER)
        self.assertEqual(
            operation.parameters,
            {
                "revision": "r1",
                "indexChecksum": self.package.index_checksum,
                "profile": "lab-dr",
            },
        )
        self.assertEqual(operation.manifest["spec"]["gates"][0]["id"], gate.uuid.hex)
        self.assertEqual(operation.manifest["spec"]["profiles"][0]["name"], "lab-dr")
        self.assertEqual(preflight.schema_errors(operation.manifest), [])

    def test_recover_lands_on_the_profile_it_names(self):
        other = models.DRProfile.objects.create(
            customer=self.customer, name="Second site", capability=descriptor()
        )
        self.policy.profiles.add(other)
        response = self.recover(profile=other.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(operation.parameters["profile"], "second-site")

    def test_recover_refuses_a_profile_the_policy_does_not_name(self):
        stranger = models.DRProfile.objects.create(
            customer=self.customer, name="Elsewhere", capability=descriptor()
        )
        response = self.recover(profile=stranger.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("profile", response.data)

    def test_recover_needs_an_external_service_a_target_and_a_package(self):
        self.policy.profiles.clear()
        response = self.recover()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("profiles", response.data)

        self.policy.profiles.add(self.profile)
        response = self.recover(revision="nope")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.environment.remove_user(self.agent, InfosystemRole.DR_SERVICE)
        response = self.recover()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dr_services", response.data)

    def test_a_viewer_may_not_recover(self):
        response = self.recover(user=self.viewer)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class GateFlowTest(RecoverBase):
    def test_waiting_at_a_gate_opens_a_run_and_announces_it(self):
        gate = self.gate()
        operation = self.start()
        self.assertEqual(
            self.command(operation)["gates"],
            [
                {
                    "id": gate.uuid.hex,
                    "position": "before-handover",
                    "kind": "approval",
                    "state": "pending",
                    "clearedAt": None,
                }
            ],
        )
        run = self.wait_at(operation, gate)
        self.assertEqual(run.state, enums.DRGateRunStates.PENDING)
        self.assertEqual(run.spec["approvals_required"], 2)
        events = Event.objects.filter(event_type=EventType.DR_GATE_WAITING)
        self.assertEqual(events.count(), 1)
        context = events.get().context
        self.assertEqual(context["gate_kind"], "approval")
        self.assertEqual(context["required"], 2)
        # Reaching the same gate again does not open it twice.
        self.event(operation, 2, "state-changed", state="RUNNING")
        self.wait_at(operation, gate, seq=3)
        self.assertEqual(models.DRGateRun.objects.count(), 1)

    def test_an_unknown_gate_opens_nothing(self):
        operation = self.start()
        self.event(
            operation,
            1,
            "state-changed",
            state="WAITING_INPUT",
            instructionsRef=f"manifest:gates/{'c' * 32}",
        )
        operation.refresh_from_db()
        self.assertEqual(operation.state, enums.DRStates.WAITING_INPUT)
        self.assertFalse(models.DRGateRun.objects.exists())

    def test_approvals_come_from_distinct_approvers_never_the_requester(self):
        gate = self.gate()
        operation = self.start()
        self.wait_at(operation, gate)
        body = {"gate": gate.uuid.hex}

        # A manager and the owner are not approvers, staff neither.
        for user in (self.manager, self.fixture.owner, self.fixture.staff):
            response = self.act(operation, "gate_approve", user, **body)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, user)

        # Nor is whoever requested the recovery, even as an approver.
        self.environment.add_user(self.fixture.owner, InfosystemRole.DR_APPROVER)
        response = self.act(operation, "gate_approve", self.fixture.owner, **body)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        first, second = self.approvers
        response = self.act(operation, "gate_approve", first, comment="ok", **body)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        card = response.data["gates"][0]
        self.assertEqual(card["approvals_given"], 1)
        self.assertEqual(card["approvals_required"], 2)
        self.assertEqual(card["state"], "pending")
        response = self.act(operation, "gate_approve", first, **body)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.command(operation)["gates"][0]["state"], "pending")

        response = self.act(operation, "gate_approve", second, **body)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        card = response.data["gates"][0]
        self.assertEqual(card["state"], "cleared")
        self.assertEqual(len(card["approvers"]), 2)
        gate_row = self.command(operation)["gates"][0]
        self.assertEqual(gate_row["state"], "cleared")
        self.assertIsNotNone(gate_row["clearedAt"])
        self.assertEqual(
            Event.objects.filter(event_type=EventType.DR_GATE_CLEARED).count(), 1
        )
        # Cleared: nothing more to approve, and the service moves on.
        response = self.act(operation, "gate_approve", self.fixture.owner, **body)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.event(operation, 2, "state-changed", state="RUNNING")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_secrets_are_confirmed_k_of_n_and_never_sent(self):
        gate = self.gate(
            enums.DRGateKinds.SECRET,
            secret_names=["db-password", "tls-key"],
            confirmations_required=2,
        )
        operation = self.start()
        self.wait_at(operation, gate)
        first, second = self.approvers

        response = self.act(
            operation,
            "gate_confirm",
            first,
            gate=gate.uuid.hex,
            secret_name="db-password",
            value="hunter2",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("value", response.data)
        self.assertFalse(models.DRGateAction.objects.exists())

        response = self.act(
            operation, "gate_confirm", first, gate=gate.uuid.hex, secret_name="nope"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # An approval is not a confirmation.
        response = self.act(operation, "gate_approve", first, gate=gate.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        for user in (first, second):
            response = self.act(
                operation,
                "gate_confirm",
                user,
                gate=gate.uuid.hex,
                secret_name="db-password",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.act(
            operation, "gate_confirm", first, gate=gate.uuid.hex, secret_name="tls-key"
        )
        card = response.data["gates"][0]
        self.assertEqual(card["state"], "pending")
        self.assertEqual(
            {c["secret_name"]: c["given"] for c in card["confirmations"]},
            {"db-password": 2, "tls-key": 1},
        )
        response = self.act(
            operation, "gate_confirm", second, gate=gate.uuid.hex, secret_name="tls-key"
        )
        self.assertEqual(response.data["gates"][0]["state"], "cleared")
        stored = list(models.DRGateAction.objects.values_list("secret_name", "comment"))
        self.assertNotIn("hunter2", str(stored))

    def test_a_manual_step_is_completed_by_its_owner_role(self):
        InfosystemRole.MANAGER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        gate = self.gate(
            enums.DRGateKinds.MANUAL,
            title="Switch DNS",
            owner_role=InfosystemRole.MANAGER.name,
        )
        operation = self.start()
        self.wait_at(operation, gate)
        response = self.act(
            operation, "gate_complete", self.approvers[0], gate=gate.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.act(
            operation, "gate_complete", self.manager, gate=gate.uuid.hex, comment="done"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        card = response.data["gates"][0]
        self.assertEqual(card["state"], "cleared")
        self.assertTrue(card["completed_by"])

    def test_without_an_owner_role_the_managers_complete_a_step(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        gate = self.gate(enums.DRGateKinds.MANUAL, title="Runbook")
        operation = self.start()
        self.wait_at(operation, gate)
        response = self.act(operation, "gate_complete", self.viewer, gate=gate.uuid.hex)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        # Not the owner: whoever requested the recovery clears none of its
        # gates.
        response = self.act(
            operation, "gate_complete", self.manager, gate=gate.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class GateTimeoutTest(RecoverBase):
    def test_a_gate_past_its_deadline_fails_the_recovery_once(self):
        gate = self.gate()
        operation = self.start()
        run = self.wait_at(operation, gate)
        run.deadline = timezone.now() - timedelta(minutes=1)
        run.save()
        tasks.check_dr_gate_timeouts()
        operation.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(operation.state, enums.DRStates.FAILED)
        self.assertEqual(operation.reason_code, enums.DRReasonCodes.INPUT_TIMEOUT)
        self.assertEqual(run.state, enums.DRGateRunStates.TIMED_OUT)
        self.assertEqual(self.command(operation)["gates"][0]["state"], "timed-out")
        self.assertEqual(gates.expire(), [])
        self.assertEqual(
            Event.objects.filter(event_type=EventType.DR_GATE_TIMED_OUT).count(), 1
        )
        failed = Event.objects.get(event_type=EventType.DR_OPERATION_FAILED)
        self.assertEqual(failed.context["reason_code"], "input-timeout")

    def test_a_service_that_moved_on_is_left_alone(self):
        gate = self.gate()
        operation = self.start()
        run = self.wait_at(operation, gate)
        self.event(operation, 2, "state-changed", state="RUNNING")
        run.deadline = timezone.now() - timedelta(minutes=1)
        run.save()
        self.assertEqual(gates.expire(), [])
        operation.refresh_from_db()
        self.assertEqual(operation.state, enums.DRStates.RUNNING)

    def test_not_before_the_deadline(self):
        gate = self.gate()
        operation = self.start()
        self.wait_at(operation, gate)
        self.assertEqual(gates.expire(), [])

    def test_a_long_wait_at_a_gate_is_not_a_silent_service(self):
        gate = self.gate()
        operation = self.start()
        self.wait_at(operation, gate)
        # Approvers take longer than the watchdog's silence limit.
        backdate(operation, timedelta(hours=7))
        tasks.fail_stale_dr_operations()
        operation.refresh_from_db()
        self.assertEqual(operation.state, enums.DRStates.WAITING_INPUT)
        # The gate's own deadline still ends it.
        models.DRGateRun.objects.filter(operation=operation).update(
            deadline=timezone.now() - timedelta(minutes=1)
        )
        tasks.check_dr_gate_timeouts()
        operation.refresh_from_db()
        self.assertEqual(operation.reason_code, enums.DRReasonCodes.INPUT_TIMEOUT)


class GateViewerTest(RecoverBase):
    """Each gate run tells its viewer what they may do there, by the same rules
    the gate actions enforce."""

    def you(self, operation, user):
        self.client.force_authenticate(user)
        return self.client.get(url(OPERATIONS, operation)).data["gates"][0]["you"]

    def test_requester_approver_and_stranger_each_see_their_own_answer(self):
        gate = self.gate()
        operation = self.start()
        self.wait_at(operation, gate)
        first, _ = self.approvers
        self.assertEqual(
            self.you(operation, first), {"can_act": True, "secrets": [], "reason": ""}
        )
        # The requester (the owner) sees why not, even holding the role.
        self.environment.add_user(self.fixture.owner, InfosystemRole.DR_APPROVER)
        requester = self.you(operation, self.fixture.owner)
        self.assertFalse(requester["can_act"])
        self.assertIn("requested", requester["reason"])
        # A manager is no approver.
        self.assertFalse(self.you(operation, self.manager)["can_act"])
        # After approving, the approver cannot approve again.
        self.act(operation, "gate_approve", first, gate=gate.uuid.hex)
        again = self.you(operation, first)
        self.assertFalse(again["can_act"])
        self.assertIn("already", again["reason"])
        self.client.force_authenticate(self.fixture.owner)
        row = self.client.get(url(OPERATIONS, operation)).data
        self.assertEqual(row["requested_by_uuid"], self.fixture.owner.uuid.hex)
