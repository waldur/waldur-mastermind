"""The steps of a recover, validate or failback operation and the gates
between them (DRIM §9.6, §9.8): where a gate may stop each operation, how
the manifest and the commands name the gates, a validation stopping at its
gates as a recovery does, and the plan Steps & settings shows."""

from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status

from waldur_core.permissions.fixtures import InfosystemRole
from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.infosystem.drim import gates, plan, preflight, service
from waldur_mastermind.infosystem.drim import manifest as manifest_module

from .test_drim_recovery import RecoverBase, descriptor, lab_manifest
from .test_drim_recovery_phases import ROLES

P = enums.DRGatePositions
RECOVER = enums.DRGateOperations.RECOVER
VALIDATE = enums.DRGateOperations.VALIDATE
FAILBACK = enums.DRGateOperations.FAILBACK


def lab_with_roles():
    """db-1 (database) at level 1, app-1/app-2 at 2, web-1/web-2 at 3 and
    bastion-1 (access, on the webs) at 4: db boots before the applications,
    the rest after."""
    manifest = lab_manifest()
    for component in manifest["spec"]["components"]:
        component["role"] = ROLES[component["name"]]
    return manifest


def gate(operation=RECOVER, position=P.BEFORE_HANDOVER, level=None, **fields):
    """A gate not saved: the plan is a pure function of the gates."""
    return models.DRGate(
        operation=operation,
        position=position,
        level=level,
        kind=fields.pop("kind", enums.DRGateKinds.MANUAL),
        title=fields.pop("title", position),
        **fields,
    )


def keys(result):
    return [row["key"] for row in result["rows"]]


def gate_key(found):
    return f"gate:{found.uuid.hex}"


class GatePositionTest(RecoverBase):
    def create(self, **body):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            self.gate_url(),
            {
                "environment": self.environment.uuid.hex,
                "kind": "manual",
                "title": "Step",
                **body,
            },
            format="json",
        )

    def test_each_operation_takes_its_own_positions_only(self):
        for operation in enums.DRGateOperations.values:
            allowed = enums.DR_GATE_POSITIONS_BY_OPERATION[operation]
            for position in P.values:
                level = 2 if position == P.BEFORE_LEVEL else None
                response = self.create(
                    operation=operation, position=position, level=level
                )
                if position in allowed:
                    self.assertEqual(
                        response.status_code,
                        status.HTTP_201_CREATED,
                        (operation, position, response.data),
                    )
                    self.assertEqual(response.data["operation"], operation)
                    self.assertEqual(response.data["level"], level)
                    self.assertTrue(response.data["is_enabled"])
                else:
                    self.assertEqual(
                        response.status_code,
                        status.HTTP_400_BAD_REQUEST,
                        (operation, position),
                    )
                    self.assertIn("position", response.data)

    def test_a_before_level_gate_names_a_level_from_two(self):
        response = self.create(position=P.BEFORE_LEVEL)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("level", response.data)
        response = self.create(position=P.BEFORE_LEVEL, level=1)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("level", response.data)
        response = self.create(position=P.BEFORE_CHECKS, level=3)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("level", response.data)
        response = self.create(position=P.BEFORE_LEVEL, level=3)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_an_unknown_operation_is_refused(self):
        response = self.create(operation="backup", position=P.BEFORE_TRANSFER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("operation", response.data)

    def test_a_change_is_checked_against_the_gate_as_it_stays(self):
        response = self.create(position=P.BEFORE_HANDOVER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        detail = response.data["url"]
        # A validation has no hand-over.
        response = self.client.patch(detail, {"operation": VALIDATE}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(
            detail,
            {"operation": VALIDATE, "position": P.BEFORE_TEARDOWN},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(detail, {"is_enabled": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(models.DRGate.objects.get().is_enabled)

    def test_existing_gates_filter_by_operation(self):
        self.gate(
            enums.DRGateKinds.MANUAL, operation=VALIDATE, position=P.BEFORE_TEARDOWN
        )
        self.gate(enums.DRGateKinds.MANUAL)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.gate_url(), {"operation": VALIDATE})
        self.assertEqual([g["operation"] for g in response.data], [VALIDATE])


class ManifestGatesTest(RecoverBase):
    def test_the_manifest_names_the_enabled_gates_of_every_operation(self):
        recover = self.gate(position=P.BEFORE_TRANSFER)
        level = self.gate(
            enums.DRGateKinds.MANUAL, position=P.BEFORE_LEVEL, level=2, title="Unseal"
        )
        validate = self.gate(
            enums.DRGateKinds.MANUAL,
            operation=VALIDATE,
            position=P.BEFORE_TEARDOWN,
            title="Inspect the clone",
        )
        failback = self.gate(
            enums.DRGateKinds.MANUAL, operation=FAILBACK, position=P.BEFORE_FREEZE
        )
        self.gate(enums.DRGateKinds.MANUAL, title="Off", is_enabled=False)
        built = manifest_module.build(self.environment)
        self.assertEqual(preflight.schema_errors(built), [])
        self.assertNotIn("recovery", built["spec"])
        entries = built["spec"]["gates"]
        self.assertEqual(
            [entry["id"] for entry in entries],
            [g.uuid.hex for g in (recover, level, validate, failback)],
        )
        self.assertEqual(entries[0]["operation"], RECOVER)
        self.assertNotIn("level", entries[0])
        self.assertEqual(entries[1]["level"], 2)
        self.assertEqual(entries[2]["operation"], VALIDATE)
        self.assertEqual(entries[3]["position"], P.BEFORE_FREEZE)
        self.assertNotIn("Off", built["metadata"]["runbook"])
        self.assertIn("before boot level 2 of a recovery", built["metadata"]["runbook"])

    def test_a_gate_at_a_position_its_operation_lacks_fails_the_schema(self):
        built = manifest_module.build(self.environment)
        built["spec"]["gates"] = [
            {
                "id": "a" * 32,
                "operation": VALIDATE,
                "position": P.BEFORE_HANDOVER,
                "kind": "manual",
                "title": "Wrong",
            }
        ]
        self.assertNotEqual(preflight.schema_errors(built), [])
        built["spec"]["gates"][0].update(position=P.BEFORE_LEVEL)
        self.assertNotEqual(preflight.schema_errors(built), [])
        built["spec"]["gates"][0].update(level=2)
        self.assertEqual(preflight.schema_errors(built), [])

    def test_the_earlier_drafts_recovery_gates_are_read_as_recover_gates(self):
        legacy = lab_manifest()
        entries = gates.manifest_gates(legacy, RECOVER)
        self.assertEqual(len(entries), 2)
        self.assertEqual(gates.manifest_gates(legacy, VALIDATE), [])


class OperationGatesTest(RecoverBase):
    def validate(self):
        response = self.request_validation()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.claim(operation)
        return operation

    def test_each_command_carries_the_gates_of_its_own_operation(self):
        recover = self.gate(position=P.BEFORE_TRANSFER)
        validate = self.gate(
            operation=VALIDATE, position=P.BEFORE_LEVEL, level=3, title="Check"
        )
        self.gate(
            operation=VALIDATE, title="Off", position=P.BEFORE_CHECKS, is_enabled=False
        )

        operation = self.validate()
        command = self.command(operation)
        self.assertEqual(
            command["gates"],
            [
                {
                    "id": validate.uuid.hex,
                    "position": P.BEFORE_LEVEL,
                    "level": 3,
                    "kind": "approval",
                    "state": "pending",
                    "clearedAt": None,
                }
            ],
        )
        self.assertEqual(
            [entry["id"] for entry in command["manifest"]["spec"]["gates"]],
            [validate.uuid.hex],
        )
        self.assertEqual(set(operation.gate_specs), {validate.uuid.hex})
        self.assertEqual(preflight.schema_errors(operation.manifest), [])

        operation.state = enums.DRStates.COMPLETED
        operation.save()
        recovery = self.start()
        self.assertEqual(
            [entry["id"] for entry in self.command(recovery)["gates"]],
            [recover.uuid.hex],
        )

    def test_a_validation_waits_at_its_gate_until_it_is_cleared(self):
        found = self.gate(operation=VALIDATE, position=P.BEFORE_TEARDOWN)
        recover = self.gate()
        operation = self.validate()
        # A recovery gate is not one of the validation's.
        self.event(
            operation,
            1,
            "state-changed",
            state="WAITING_INPUT",
            instructionsRef=f"manifest:gates/{recover.uuid.hex}",
        )
        self.assertFalse(models.DRGateRun.objects.exists())
        self.event(operation, 2, "state-changed", state="RUNNING")

        run = self.wait_at(operation, found, seq=3)
        self.assertEqual(run.spec["operation"], VALIDATE)
        # The requester never counts.
        response = self.act(
            operation, "gate_approve", self.fixture.owner, gate=found.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        for approver in self.approvers:
            response = self.act(
                operation, "gate_approve", approver, gate=found.uuid.hex
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        gate_row = response.data["gates"][0]
        self.assertEqual(gate_row["state"], "cleared")
        self.assertEqual(gate_row["operation"], VALIDATE)
        self.assertEqual(self.command(operation)["gates"][0]["state"], "cleared")

    def test_a_validation_gate_nobody_clears_fails_the_validation(self):
        found = self.gate(operation=VALIDATE, position=P.AFTER_RESTORE)
        operation = self.validate()
        run = self.wait_at(operation, found)
        run.deadline = timezone.now() - timedelta(seconds=1)
        run.save()
        self.assertEqual(len(gates.expire()), 1)
        operation.refresh_from_db()
        self.assertEqual(operation.state, enums.DRStates.FAILED)
        self.assertEqual(operation.reason_code, enums.DRReasonCodes.INPUT_TIMEOUT)


class PlanDerivationTest(SimpleTestCase):
    def test_recover_runs_the_lab_level_by_level_with_its_gates(self):
        approval = gate(position=P.BEFORE_TRANSFER, kind="approval")
        unseal = gate(position=P.BEFORE_LEVEL, level=2)
        check_db = gate(position=P.BEFORE_APPLICATIONS)
        handover = gate(position=P.BEFORE_HANDOVER)
        result = plan.derive(
            RECOVER,
            lab_with_roles(),
            [approval, unseal, check_db, handover],
            descriptor(),
            rto_seconds=7 * 86400,
        )
        self.assertEqual(
            keys(result),
            [
                gate_key(approval),
                "transfer",
                "restore",
                "boot-1",
                gate_key(unseal),
                gate_key(check_db),
                "boot-2",
                "boot-3",
                "boot-4",
                "checks",
                gate_key(handover),
                "handover",
            ],
        )
        boots = [row for row in result["rows"] if row["stage"] == "boot"]
        self.assertEqual(
            [(r["key"], r["level"], r["phase"], r["components"]) for r in boots[:2]],
            [
                ("boot-1", 1, "infrastructure", ["db-1"]),
                (gate_key(unseal), 2, None, []),
            ],
        )
        self.assertEqual(boots[3]["components"], ["app-1", "app-2"])
        self.assertEqual(boots[3]["phase"], "applications")
        steps = [row for row in result["rows"] if row["type"] == "step"]
        self.assertTrue(all(row["estimate_seconds"] is not None for row in steps))
        self.assertEqual(
            result["total_seconds"], sum(row["estimate_seconds"] for row in steps)
        )
        self.assertEqual(
            [(s["position"], s["level"], s["after_key"]) for s in result["slots"]],
            [
                (P.BEFORE_TRANSFER, None, None),
                (P.AFTER_RESTORE, None, "restore"),
                (P.BEFORE_LEVEL, 2, "boot-1"),
                (P.BEFORE_APPLICATIONS, None, "boot-1"),
                (P.BEFORE_LEVEL, 3, "boot-2"),
                (P.BEFORE_LEVEL, 4, "boot-3"),
                (P.BEFORE_CHECKS, None, "boot-4"),
                (P.BEFORE_HANDOVER, None, "checks"),
            ],
        )
        self.assertEqual(
            result["slots"][2]["label"], "Before boot level 2 (app-1, app-2)"
        )
        self.assertEqual(result["findings"], [])

    def test_validate_ends_in_the_teardown_and_failback_in_the_decommission(self):
        result = plan.derive(
            VALIDATE,
            lab_with_roles(),
            [gate(VALIDATE, P.BEFORE_TEARDOWN)],
        )
        self.assertEqual(
            [k for k in keys(result) if not k.startswith("gate:")],
            ["transfer", "restore", "boot-1", "boot-2", "boot-3", "boot-4"]
            + ["checks", "teardown"],
        )
        self.assertEqual(result["rows"][-2]["type"], "gate")
        self.assertIsNone(result["rows"][-1]["estimate_seconds"])
        self.assertEqual(
            [s["position"] for s in result["slots"]][-1], P.BEFORE_TEARDOWN
        )

        result = plan.derive(FAILBACK, lab_with_roles(), [])
        self.assertEqual(
            keys(result),
            ["freeze", "capture", "transfer", "restore"]
            + ["boot-1", "boot-2", "boot-3", "boot-4"]
            + ["checks", "switchover", "handover", "decommission"],
        )
        estimates = {row["key"]: row["estimate_seconds"] for row in result["rows"]}
        for unknown in ("freeze", "capture", "switchover", "decommission"):
            self.assertIsNone(estimates[unknown])
        self.assertIsNotNone(estimates["transfer"])
        self.assertEqual(
            [s["position"] for s in result["slots"]],
            [
                P.BEFORE_FREEZE,
                P.BEFORE_TRANSFER,
                P.AFTER_RESTORE,
                P.BEFORE_LEVEL,
                P.BEFORE_APPLICATIONS,
                P.BEFORE_LEVEL,
                P.BEFORE_LEVEL,
                P.BEFORE_CHECKS,
                P.BEFORE_SWITCHOVER,
                P.BEFORE_HANDOVER,
                P.BEFORE_DECOMMISSION,
            ],
        )

    def test_a_level_the_boot_does_not_reach_stops_after_the_last(self):
        missing = gate(position=P.BEFORE_LEVEL, level=7)
        checks = gate(position=P.BEFORE_CHECKS)
        result = plan.derive(RECOVER, lab_with_roles(), [checks, missing])
        rows = keys(result)
        self.assertEqual(
            rows[rows.index("boot-4") + 1 : rows.index("checks")],
            [gate_key(missing), gate_key(checks)],
        )
        self.assertEqual(
            [(f["code"], f["severity"], f["gate"]) for f in result["findings"]],
            [(enums.DRPlanFindingCodes.MISSING_LEVEL, "warning", missing.uuid.hex)],
        )
        # A disabled one is shown but not warned about.
        missing.is_enabled = False
        result = plan.derive(RECOVER, lab_with_roles(), [missing])
        self.assertEqual(result["findings"], [])
        self.assertIn(gate_key(missing), keys(result))

    def test_without_roles_the_applications_gates_follow_the_boot(self):
        found = gate(position=P.BEFORE_APPLICATIONS)
        result = plan.derive(RECOVER, lab_manifest(), [found])
        rows = keys(result)
        self.assertEqual(rows.index(gate_key(found)), rows.index("boot-4") + 1)
        self.assertEqual(
            [f["code"] for f in result["findings"]], [enums.DRPlanFindingCodes.NO_ROLES]
        )

    def test_a_level_that_puts_infrastructure_after_an_application_conflicts(self):
        manifest = lab_manifest()
        spec = manifest["spec"]

        def vm(name, role):
            return {
                "name": name,
                "type": "vm",
                "role": role,
                "disks": [{"name": "root", "role": "system", "sizeGiB": 10}],
            }

        spec["components"] = [
            vm("db-1", "database"),
            vm("queue-1", "infrastructure"),
            vm("cache-1", "infrastructure"),
            vm("app-1", "application"),
        ]
        spec["relationships"] = [
            {"from": "queue-1", "to": "db-1", "type": "depends-on"},
            {"from": "cache-1", "to": "queue-1", "type": "depends-on"},
            {"from": "app-1", "to": "db-1", "type": "depends-on"},
        ]
        found = gate(position=P.BEFORE_APPLICATIONS)
        result = plan.derive(RECOVER, manifest, [found])
        self.assertEqual(
            result["findings"],
            [
                {
                    "code": enums.DRPlanFindingCodes.LEVEL_CONFLICT,
                    "severity": "error",
                    "message": "cache-1 boots at level 3, after the applications "
                    "at level 2, so the gate cannot stop between them.",
                    "gate": found.uuid.hex,
                }
            ],
        )
        # Without a before-applications gate there is nothing to conflict.
        self.assertEqual(plan.derive(RECOVER, manifest, [])["findings"], [])

    def test_the_rto_findings(self):
        slow = gate(position=P.BEFORE_HANDOVER, timeout_seconds=86400)
        result = plan.derive(RECOVER, lab_with_roles(), [slow], descriptor(), 6 * 3600)
        self.assertLess(result["total_seconds"], 6 * 3600)
        self.assertEqual(
            [(f["code"], f["gate"]) for f in result["findings"]],
            [(enums.DRPlanFindingCodes.TIMEOUT_OVER_RTO, slow.uuid.hex)],
        )
        result = plan.derive(RECOVER, lab_with_roles(), [slow], descriptor(), 600)
        self.assertEqual(
            [f["code"] for f in result["findings"]], [enums.DRPlanFindingCodes.OVER_RTO]
        )
        self.assertEqual(result["rto_seconds"], 600)


class PlanApiTest(RecoverBase):
    def read(self, user=None, **query):
        self.client.force_authenticate(user or self.manager)
        return self.client.get(self.environment_url("dr_plan"), query)

    def test_the_recover_plan_with_its_gates(self):
        approval = self.gate(position=P.BEFORE_TRANSFER, approvals_required=3)
        secret = self.gate(
            enums.DRGateKinds.SECRET,
            position=P.AFTER_RESTORE,
            secret_names=["db-password"],
            confirmations_required=2,
        )
        self.gate(operation=VALIDATE, position=P.BEFORE_TEARDOWN)
        response = self.read()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        data = response.data
        self.assertEqual(data["operation"], RECOVER)
        self.assertTrue(data["available"], data["unavailable_reason"])
        self.assertEqual(data["unavailable_reason"], "")
        gate_rows = [row for row in data["rows"] if row["type"] == "gate"]
        self.assertEqual(
            [row["gate"]["uuid"] for row in gate_rows],
            [approval.uuid.hex, secret.uuid.hex],
        )
        self.assertEqual(gate_rows[0]["key"], f"gate:{approval.uuid.hex}")
        self.assertEqual(gate_rows[0]["stage"], "transfer")
        self.assertEqual(gate_rows[0]["gate"]["operation"], RECOVER)
        self.assertEqual(data["rows"][1]["key"], "transfer")
        # Two approvers: too few for three approvals, enough for two
        # confirmations.
        self.assertEqual(
            [(f["code"], f["gate"]) for f in data["findings"]],
            [(enums.DRPlanFindingCodes.NO_APPROVER, approval.uuid.hex)],
        )
        self.assertIsNotNone(data["total_seconds"])

    def test_failback_is_planned_but_not_available(self):
        response = self.read(operation=FAILBACK)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["available"])
        self.assertTrue(response.data["unavailable_reason"])
        self.assertIn(
            enums.DRPlanFindingCodes.UNSUPPORTED,
            [f["code"] for f in response.data["findings"]],
        )
        self.assertEqual(response.data["rows"][0]["key"], "freeze")

    def test_unavailable_without_a_dr_service_in_the_team(self):
        self.environment.remove_user(self.agent, InfosystemRole.DR_SERVICE)
        response = self.read(operation=VALIDATE)
        self.assertFalse(response.data["available"])
        self.assertEqual(
            response.data["unavailable_reason"], str(service.NO_DR_SERVICE)
        )

    def test_an_unknown_operation_and_a_viewer_are_refused(self):
        self.assertEqual(
            self.read(operation="backup").status_code, status.HTTP_400_BAD_REQUEST
        )
        self.assertEqual(
            self.read(user=self.viewer).status_code, status.HTTP_403_FORBIDDEN
        )
