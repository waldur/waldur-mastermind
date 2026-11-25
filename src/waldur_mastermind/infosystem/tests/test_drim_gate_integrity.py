"""A recovery is held to its gates as they were when it was requested, and
only the people the rules name may clear them, in time."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.infosystem import permissions as infosystem_permissions
from waldur_mastermind.infosystem.drim import gates

from .test_drim_protocol import OPERATIONS, url
from .test_drim_recovery import RecoverBase


class FrozenGatesTest(RecoverBase):
    def test_a_deleted_gate_still_opens_its_run(self):
        gate = self.gate()
        operation = self.start()
        models.DRGate.objects.filter(pk=gate.pk).delete()
        run = self.wait_at(operation, gate)
        self.assertEqual(run.spec["kind"], enums.DRGateKinds.APPROVAL)
        self.assertEqual(run.spec["approvals_required"], 2)
        self.assertIsNone(run.gate)

    def test_an_edited_gate_does_not_loosen_the_recovery(self):
        gate = self.gate(approvals_required=2, timeout_seconds=3600)
        operation = self.start()
        models.DRGate.objects.filter(pk=gate.pk).update(
            approvals_required=1, timeout_seconds=30 * 86400
        )
        run = self.wait_at(operation, gate)
        self.assertEqual(run.spec["approvals_required"], 2)
        self.assertLessEqual(run.deadline, timezone.now() + timedelta(hours=1))
        response = self.act(
            operation, "gate_approve", self.approvers[0], gate=gate.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["gates"][0]["state"], "pending")

    def test_only_a_recovery_opens_gate_runs(self):
        gate = self.gate()
        manifest = gates.apply({"spec": {}}, [gate])
        operation = models.DROperation.objects.create(
            infosystem=self.infosystem,
            operation=enums.DROperations.VALIDATE,
            executor=enums.DRExecutors.AGENT,
            state=enums.DRStates.WAITING_INPUT,
            manifest=manifest,
            gate_specs=gates.snapshot([gate]),
        )
        self.assertIsNone(gates.open_run(operation, gate.uuid.hex))
        self.assertFalse(models.DRGateRun.objects.exists())


class GateChangesTest(RecoverBase):
    def create(self, user, kind, **fields):
        self.client.force_authenticate(user)
        body = {"infosystem": self.infosystem.uuid.hex, "kind": kind, "title": kind}
        if kind == enums.DRGateKinds.SECRET:
            body["secret_names"] = ["db-password"]
        return self.client.post(self.gate_url(), {**body, **fields}, format="json")

    def test_gates_stay_while_a_recovery_is_under_way(self):
        gate = self.gate(enums.DRGateKinds.MANUAL)
        other = self.gate(enums.DRGateKinds.MANUAL, order=1)
        operation = self.start()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(self.gate_url(gate), {"title": "y"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.delete(self.gate_url(gate))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(
            self.gate_url(action="reorder"),
            {
                "infosystem": self.infosystem.uuid.hex,
                "gates": [other.uuid.hex, gate.uuid.hex],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(models.DRGate.objects.filter(pk=gate.pk).exists())

        operation.state = enums.DRStates.COMPLETED
        operation.save()
        response = self.client.patch(self.gate_url(gate), {"title": "y"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_approval_and_secret_gates_need_the_organization(self):
        for kind in (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET):
            response = self.create(self.manager, kind)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, kind)
            response = self.create(self.fixture.owner, kind)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, kind)
        response = self.create(self.manager, enums.DRGateKinds.MANUAL)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        manual = models.DRGate.objects.get(uuid=response.data["uuid"])
        approval = models.DRGate.objects.filter(kind=enums.DRGateKinds.APPROVAL).get()

        self.client.force_authenticate(self.manager)
        # Neither loosening an approval gate nor turning a step into one.
        response = self.client.patch(
            self.gate_url(approval), {"approvals_required": 1}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.patch(
            self.gate_url(manual), {"kind": "approval"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.delete(self.gate_url(approval))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.patch(
            self.gate_url(manual), {"title": "Switch DNS"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.delete(self.gate_url(approval))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class GateActionsTest(RecoverBase):
    def test_the_requester_completes_no_gate_of_their_own_recovery(self):
        gate = self.gate(enums.DRGateKinds.MANUAL, title="Runbook")
        operation = self.start()
        run = self.wait_at(operation, gate)
        response = self.act(
            operation, "gate_complete", self.fixture.owner, gate=gate.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.fixture.owner)
        you = self.client.get(url(OPERATIONS, operation)).data["gates"][0]["you"]
        self.assertFalse(you["can_act"])
        self.assertIn("requested", you["reason"])
        run.refresh_from_db()
        self.assertEqual(run.state, enums.DRGateRunStates.PENDING)

    def test_a_secret_is_not_confirmed_by_the_requester(self):
        gate = self.gate(enums.DRGateKinds.SECRET, secret_names=["db-password"])
        operation = self.start()
        self.wait_at(operation, gate)
        self.infosystem.add_user(self.fixture.owner, InfosystemRole.DR_APPROVER)
        response = self.act(
            operation,
            "gate_confirm",
            self.fixture.owner,
            gate=gate.uuid.hex,
            secret_name="db-password",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_nothing_counts_after_the_deadline(self):
        gate = self.gate(approvals_required=1)
        operation = self.start()
        run = self.wait_at(operation, gate)
        run.deadline = timezone.now() - timedelta(seconds=1)
        run.save()
        response = self.act(
            operation, "gate_approve", self.approvers[0], gate=gate.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        run.refresh_from_db()
        self.assertEqual(run.state, enums.DRGateRunStates.PENDING)
        self.assertFalse(run.actions.exists())

    def test_an_approval_counts_only_while_its_approver_holds_the_role(self):
        gate = self.gate(approvals_required=2)
        operation = self.start()
        self.wait_at(operation, gate)
        first, second = self.approvers
        body = {"gate": gate.uuid.hex}
        self.act(operation, "gate_approve", first, **body)
        self.infosystem.remove_user(first)
        response = self.act(operation, "gate_approve", second, **body)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["gates"][0]["state"], "pending")

        third = structure_factories.UserFactory()
        self.infosystem.add_user(third, InfosystemRole.DR_APPROVER)
        response = self.act(operation, "gate_approve", third, **body)
        self.assertEqual(response.data["gates"][0]["state"], "cleared")

    def test_an_inactive_account_holds_no_role(self):
        self.assertTrue(
            infosystem_permissions.holds_role(
                self.manager, self.infosystem, InfosystemRole.MANAGER.name
            )
        )
        self.manager.is_active = False
        self.manager.save()
        self.assertFalse(
            infosystem_permissions.holds_role(
                self.manager, self.infosystem, InfosystemRole.MANAGER.name
            )
        )


class InstructionsRefTest(RecoverBase):
    def test_only_a_gate_of_the_manifest_is_referenced(self):
        gate = self.gate()
        operation = self.start()
        for seq, reference in enumerate(
            (
                "manifest:runbook",
                f"manifest:gates/{gate.uuid.hex}/x",
                f"manifest:gates/{gate.uuid.hex.upper()}",
                "manifest:" + "x" * 300,
            ),
            start=1,
        ):
            response = self.event(
                operation,
                seq,
                "state-changed",
                state="WAITING_INPUT",
                instructionsRef=reference,
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, reference
            )
        operation.refresh_from_db()
        self.assertEqual(operation.instructions_ref, "")
        self.wait_at(operation, gate, seq=5)


class ExpireLockOrderTest(RecoverBase):
    def test_the_operation_is_locked_before_the_run(self):
        gate = self.gate()
        operation = self.start()
        run = self.wait_at(operation, gate)
        run.deadline = timezone.now() - timedelta(minutes=1)
        run.save()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(len(gates.expire()), 1)
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(len(locks), 2, locks)
        self.assertIn('FROM "infosystem_droperation"', locks[0])
        self.assertIn('FROM "infosystem_drgaterun"', locks[1])
        self.assertIn("FOR UPDATE OF", locks[1])
        self.assertNotIn("infosystem_droperation", locks[1].split("FROM", 1)[1])


class RecoveryPlanVisibilityTest(RecoverBase):
    def test_only_those_who_may_act_read_the_plan(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.get(self.infosystem_url("dr_recovery_plan"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        for user in (self.manager, self.fixture.owner, self.agent):
            self.client.force_authenticate(user)
            response = self.client.get(self.infosystem_url("dr_recovery_plan"))
            self.assertEqual(response.status_code, status.HTTP_200_OK, user)


class OperationListGateQueriesTest(RecoverBase):
    def test_gate_runs_and_approver_status_are_not_fetched_per_row(self):
        gate = self.gate(approvals_required=2)
        first, second = self.approvers
        for _ in range(10):
            operation = models.DROperation.objects.create(
                infosystem=self.infosystem,
                operation=enums.DROperations.RECOVER,
                executor=enums.DRExecutors.AGENT,
                state=enums.DRStates.WAITING_INPUT,
                requested_by=self.fixture.owner,
                manifest=gates.apply({"spec": {}}, [gate]),
                gate_specs=gates.snapshot([gate]),
            )
            run = gates.open_run(operation, gate.uuid.hex)
            for user in (first, second):
                models.DRGateAction.objects.create(
                    run=run, user=user, kind=enums.DRGateActionKinds.APPROVE
                )
        self.client.force_authenticate(first)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse(f"{OPERATIONS}-list"), {"page_size": 50})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = [r for r in response.data if r["operation"] == "recover"]
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["gates"][0]["approvals_given"], 2)
        sql = [q["sql"] for q in queries.captured_queries]
        gate_queries = [
            q
            for q in sql
            if "infosystem_drgaterun" in q or "infosystem_drgateaction" in q
        ]
        self.assertLessEqual(len(gate_queries), 2, gate_queries)
        approver_queries = [q for q in sql if PermissionEnum.APPROVE_DR_GATE.value in q]
        self.assertLessEqual(len(approver_queries), 2, approver_queries)
