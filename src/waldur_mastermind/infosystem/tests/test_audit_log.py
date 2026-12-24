"""The infosystem audit log, and why a DR operation failed (DRIM §9.7)."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core.tests.helpers import present
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, InfosystemRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models, tasks
from waldur_mastermind.infosystem.drim import gates, protocol
from waldur_mastermind.marketplace.models import Resource
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_drim_hardening import AgentOperationBase, backdate
from .test_drim_protocol import OPERATIONS, DrimApiBase, url
from .test_drim_recovery import RecoverBase


def events(event_type):
    return list(Event.objects.filter(event_type=event_type).order_by("created"))


class AuditBase(DrimApiBase):
    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_INFOSYSTEM)
        CustomerRole.OWNER.add_permission(PermissionEnum.DELETE_INFOSYSTEM)
        self.client.force_authenticate(self.fixture.owner)

    def assert_once(self, event_type, **context):
        found = events(event_type)
        self.assertEqual(len(found), 1, f"{event_type}: {len(found)} events")
        for key, value in context.items():
            self.assertEqual(found[0].context.get(key), value, key)
        return found[0]


class InfosystemEnvironmentEventsTest(AuditBase):
    def test_create_update_delete(self):
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(),
            {"name": "Portal", "customer": self.customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        environment = models.InfosystemEnvironment.objects.get(
            uuid=response.data["uuid"]
        )
        event = self.assert_once(
            EventType.INFOSYSTEM_CREATED,
            environment_uuid=environment.uuid.hex,
            environment_name="Portal",
            customer_uuid=self.customer.uuid.hex,
        )
        self.assertEqual(event.message, "Infosystem Portal has been created.")

        url_ = factories.InfosystemEnvironmentFactory.get_url(environment)
        self.client.patch(url_, {"description": "New"})
        self.assert_once(EventType.INFOSYSTEM_UPDATED, changes=["description"])
        # Saving the same values again changes nothing, so logs nothing.
        self.client.patch(url_, {"description": "New"})
        self.assertEqual(len(events(EventType.INFOSYSTEM_UPDATED)), 1)

        response = self.client.delete(url_)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_once(
            EventType.INFOSYSTEM_DELETED, environment_uuid=environment.uuid.hex
        )

    def test_components(self):
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {
                "environment": self.environment.uuid.hex,
                "name": "cache",
                "selector": {"type": "manual"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        component = models.Component.objects.get(uuid=response.data["uuid"])
        self.assert_once(
            EventType.INFOSYSTEM_COMPONENT_CREATED,
            component_uuid=component.uuid.hex,
            component_name="cache",
            environment_uuid=self.environment.uuid.hex,
        )
        url_ = factories.ComponentFactory.get_url(component)
        self.client.patch(url_, {"description": "Redis"}, format="json")
        self.assert_once(
            EventType.INFOSYSTEM_COMPONENT_UPDATED, changes=["description"]
        )
        self.client.delete(url_)
        self.assert_once(EventType.INFOSYSTEM_COMPONENT_DELETED, component_name="cache")

    def test_bind_and_unbind(self):
        resource = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            name="extra-vm",
            state=Resource.States.OK,
        )
        url_ = factories.ComponentFactory.get_url(self.mail)
        response = self.client.post(
            url_ + "bind/", {"resource": resource.uuid.hex}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assert_once(
            EventType.INFOSYSTEM_RESOURCE_BOUND,
            resource_uuid=resource.uuid.hex,
            resource_name="extra-vm",
            resource_project_uuid=self.project.uuid.hex,
            component_name="mail",
            binding_origin=enums.BindingOrigins.MANUAL,
        )
        response = self.client.post(
            url_ + "unbind/", {"binding": response.data["uuid"]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_once(
            EventType.INFOSYSTEM_RESOURCE_UNBOUND,
            resource_uuid=resource.uuid.hex,
            unbind_reason=models.Binding.objects.get(resource=resource).unbind_reason,
        )

    def test_dependencies(self):
        dependency_url = reverse(
            "infosystem-dependency-detail", kwargs={"uuid": self.dependency.uuid.hex}
        )
        self.client.delete(dependency_url)
        self.assert_once(
            EventType.INFOSYSTEM_DEPENDENCY_DELETED,
            from_component_name="web",
            to_component_name="db",
            port=5432,
        )
        response = self.client.post(self.environment_url("detect_dependencies"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        detected = self.assert_once(
            EventType.INFOSYSTEM_DEPENDENCY_DETECTED,
            from_component_name="web",
            to_component_name="db",
        )
        dependency = models.Dependency.objects.get(
            uuid=detected.context["dependency_uuid"]
        )
        dependency_url = reverse(
            "infosystem-dependency-detail", kwargs={"uuid": dependency.uuid.hex}
        )
        self.client.patch(dependency_url, {"confirmed": True}, format="json")
        self.assert_once(EventType.INFOSYSTEM_DEPENDENCY_CONFIRMED)
        self.client.patch(dependency_url, {"dismissed": True}, format="json")
        self.assert_once(EventType.INFOSYSTEM_DEPENDENCY_DISMISSED)
        self.client.patch(dependency_url, {"criticality": "soft"}, format="json")
        self.assert_once(
            EventType.INFOSYSTEM_DEPENDENCY_UPDATED, changes=["criticality"]
        )


class DRSetupEventsTest(AuditBase):
    def test_policy(self):
        response = self.client.put(
            self.environment_url("dr_policy"), {"rpo": "4h"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_once(EventType.DR_POLICY_UPDATED, changes=["rpo_seconds"])

    def test_store_events_carry_no_secrets(self):
        response = self.client.post(
            reverse("infosystem-dr-store-list"),
            {
                "customer": self.customer.uuid.hex,
                "name": "offsite",
                "endpoint": "https://s3.example.com",
                "bucket": "packages",
                "access_key": "AKIAEXAMPLE",
                "secret_key": "very-secret",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        store = models.DRStore.objects.get(uuid=response.data["uuid"])
        created = self.assert_once(
            EventType.DR_STORE_CREATED,
            store_name="offsite",
            bucket="packages",
            access_key="set",
        )
        store_url = reverse(
            "infosystem-dr-store-detail", kwargs={"uuid": store.uuid.hex}
        )
        self.client.patch(
            store_url, {"secret_key": "rotated", "access_key": "AKIANEW"}, format="json"
        )
        updated = self.assert_once(
            EventType.DR_STORE_UPDATED, changes=["access_key", "secret_key"]
        )
        self.client.delete(store_url)
        deleted = self.assert_once(EventType.DR_STORE_DELETED, store_name="offsite")
        for event in (created, updated, deleted):
            text = f"{event.message} {event.context}"
            for secret in ("AKIAEXAMPLE", "AKIANEW", "very-secret", "rotated"):
                self.assertNotIn(secret, text)

    def test_store_in_use_is_logged_on_its_environments(self):
        store_url = reverse(
            "infosystem-dr-store-detail", kwargs={"uuid": self.store.uuid.hex}
        )
        self.client.patch(store_url, {"region": "eu-1"}, format="json")
        found = events(EventType.DR_STORE_UPDATED)
        feeds = {
            tuple(feed.scope for feed in event.feed_set.all()): event.context
            for event in found
        }
        # The organization's copy says where packages go; its infosystems'
        # copy names the store only.
        self.assertEqual(set(feeds), {(self.customer,), (self.environment,)})
        owners = feeds[(self.customer,)]
        team = feeds[(self.environment,)]
        self.assertEqual(owners["endpoint"], self.store.endpoint)
        self.assertEqual(owners["bucket"], self.store.bucket)
        for key in ("endpoint", "bucket", "access_key"):
            self.assertNotIn(key, team)
        self.assertEqual(team["store_name"], self.store.name)
        self.assertEqual(team["changes"], ["region"])

    def test_profile(self):
        response = self.client.post(
            reverse("infosystem-dr-profile-list"),
            {"customer": self.customer.uuid.hex, "name": "Lab DR"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        profile_url = reverse(
            "infosystem-dr-profile-detail", kwargs={"uuid": response.data["uuid"]}
        )
        self.assert_once(EventType.DR_PROFILE_CREATED, profile_name="Lab DR")
        self.client.patch(profile_url, {"name": "Lab DR 2"}, format="json")
        self.assert_once(EventType.DR_PROFILE_UPDATED, changes=["name"])
        self.client.delete(profile_url)
        self.assert_once(EventType.DR_PROFILE_DELETED, profile_name="Lab DR 2")

    def test_gates(self):
        response = self.client.post(
            reverse("infosystem-dr-gate-list"),
            {
                "environment": self.environment.uuid.hex,
                "kind": "manual",
                "title": "Switch DNS",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        gate_url = reverse(
            "infosystem-dr-gate-detail", kwargs={"uuid": response.data["uuid"]}
        )
        self.assert_once(
            EventType.DR_GATE_CREATED, gate_title="Switch DNS", gate_kind="manual"
        )
        self.client.patch(gate_url, {"title": "Switch the DNS"}, format="json")
        self.assert_once(EventType.DR_GATE_UPDATED, changes=["title"])
        self.client.delete(gate_url)
        self.assert_once(EventType.DR_GATE_DELETED, gate_title="Switch the DNS")

    def test_status_links(self):
        response = self.client.post(
            reverse("infosystem-dr-status-link-list"),
            {
                "environment": self.environment.uuid.hex,
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        token = response.data["token"]
        created = self.assert_once(
            EventType.DR_STATUS_LINK_CREATED, link_uuid=response.data["uuid"]
        )
        self.assertNotIn(token, f"{created.message} {created.context}")
        revoke = (
            reverse(
                "infosystem-dr-status-link-detail",
                kwargs={"uuid": response.data["uuid"]},
            )
            + "revoke/"
        )
        self.client.post(revoke)
        self.client.post(revoke)
        self.assert_once(EventType.DR_STATUS_LINK_REVOKED)


class OperationEventsTest(AgentOperationBase):
    def test_requested_claimed_and_completed(self):
        self.assert_requested()
        self.fetch()
        self.fetch()
        claimed = events(EventType.DR_OPERATION_CLAIMED)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].context["dr_service_uuid"], self.agent.uuid.hex)
        self.event(self.operation, 1, "completed")
        self.assertEqual(len(events(EventType.DR_OPERATION_COMPLETED)), 1)

    def assert_requested(self):
        requested = events(EventType.DR_OPERATION_REQUESTED)
        self.assertEqual(len(requested), 1)
        self.assertEqual(requested[0].context["operation_kind"], "backup")
        self.assertEqual(
            requested[0].context["operation_uuid"], self.operation.uuid.hex
        )

    def test_failed_carries_the_cause(self):
        self.fetch()
        self.event(
            self.operation,
            1,
            "failed",
            reasonCode="storage-error",
            detail={"cause": "store-denied", "resource": "store"},
        )
        failed = events(EventType.DR_OPERATION_FAILED)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].context["reason_code"], "storage-error")
        self.assertEqual(failed[0].context["cause"], "store-denied")
        self.assertEqual(failed[0].context["failure_resource"], "store")

    def test_aborted_by_the_service(self):
        self.fetch()
        self.event(self.operation, 1, "aborted", detail={"cause": "interrupted"})
        aborted = events(EventType.DR_OPERATION_ABORTED)
        self.assertEqual(len(aborted), 1)
        self.assertEqual(aborted[0].context["cause"], "interrupted")


class CauseTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()
        self.component = self.operation.manifest["spec"]["components"][0]["name"]
        # The gate and the profile the operation's manifest names.
        self.gate_id = "a" * 32
        spec = self.operation.manifest["spec"]
        spec["recovery"] = {"gates": [{"id": self.gate_id}]}
        spec["profiles"] = [{"name": "lab-dr-tenant"}]
        self.operation.save(update_fields=["manifest"])

    def fail(self, reason, detail, seq=1):
        response = self.event(
            self.operation, seq, "failed", reasonCode=reason, detail=detail
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.DREvent.objects.get(operation=self.operation, seq=seq)

    def test_valid_references_are_kept(self):
        detail = {
            "cause": "quota-exceeded",
            "component": self.component,
            "artifact": f"snapshots/vm/{self.component}/disk-0",
            "gate": self.gate_id,
            "profile": "lab-dr-tenant",
            "resource": "quota",
            "limit": "floating-ips",
            "incident": "a12c8152-0007",
        }
        event = self.fail("internal-error", detail)
        self.assertEqual(event.payload["detail"], detail)

    def test_a_startup_gate_names_its_target_component(self):
        event = self.fail(
            "precondition-failed",
            {"cause": "startup-gate-failed", "gate": self.component},
        )
        self.assertEqual(event.payload["detail"]["gate"], self.component)

    def test_unsafe_values_and_unknown_keys_are_dropped(self):
        event = self.fail(
            "internal-error",
            {
                "cause": "cloud-api-error",
                "component": "db-1.internal.example.com",
                "artifact": "../../etc/passwd",
                "gate": "Approve now",
                "profile": "Lab DR Tenant",
                "resource": "hypervisor",
                "limit": "everything",
                "incident": "Traceback (most recent call last)",
                "message": "rbd export of volume-123 failed",
                "step": "reading",
                "bytesDone": 10,
            },
        )
        self.assertEqual(event.payload["detail"], {"cause": "cloud-api-error"})

    def test_references_the_manifest_does_not_name_are_dropped(self):
        # A backend id, a host name and an address match the shape of a gate
        # id, a profile name and a path, but name nothing in the manifest.
        event = self.fail(
            "internal-error",
            {
                "cause": "cloud-api-error",
                "gate": "3f2b9c1d4e5f60718293a4b5c6d7e8f9",
                "profile": "dr-host-01",
                "artifact": "snapshots/vm/10.0.0.5/disk-0",
            },
        )
        self.assertEqual(event.payload["detail"], {"cause": "cloud-api-error"})

    def test_only_package_paths_are_kept_as_artifacts(self):
        kept = [
            "index.json",
            "manifest.yaml",
            "representation-info/producer.json",
            "representation-info/drim-schema-v1beta1.json",
            f"snapshots/vm/{self.component}/disk-1",
            f"snapshots/vm/{self.component}/disk-0.meta.json",
        ]
        dropped = [
            "db-1.internal.example.com",
            "10.0.0.5",
            "s3.example.com/packages/index.json",
            "representation-info/10.0.0.5",
            f"snapshots/vm/{self.component}/10.0.0.5",
            f"snapshots/vm/{self.component}/disk-0/extra",
            "artifacts/registry.example.com/app",
        ]
        for artifact in kept + dropped:
            detail = protocol.failure_detail(
                {"cause": "artifact-missing", "artifact": artifact},
                "validation-failed",
                self.operation.manifest,
            )
            self.assertEqual(
                detail.get("artifact"), artifact if artifact in kept else None
            )

    def test_a_gate_in_the_specification_place_is_kept(self):
        manifest = {"spec": {"gates": [{"id": "41aa-inspect"}]}}
        detail = protocol.failure_detail(
            {"cause": "gate-timed-out", "gate": "41aa-inspect"},
            "input-timeout",
            manifest,
        )
        self.assertEqual(detail, {"cause": "gate-timed-out", "gate": "41aa-inspect"})

    def test_a_cause_of_another_reason_code_is_dropped(self):
        event = self.fail(
            "storage-error", {"cause": "target-not-configured", "resource": "store"}
        )
        self.assertEqual(event.payload["detail"], {"resource": "store"})
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, enums.DRStates.FAILED)

    def test_a_waldur_only_cause_is_dropped(self):
        event = self.fail("internal-error", {"cause": "service-silent"})
        self.assertNotIn("detail", event.payload)

    def test_an_aborted_event_keeps_an_abort_cause_only(self):
        self.event(self.operation, 1, "aborted", detail={"cause": "store-denied"})
        event = models.DREvent.objects.get(operation=self.operation)
        self.assertNotIn("detail", event.payload)

    def test_the_operation_shows_the_failure(self):
        self.client.force_authenticate(self.fixture.owner)
        running = self.client.get(url(OPERATIONS, self.operation)).data
        self.assertIsNone(running["failure"])
        self.fail(
            "precondition-failed",
            {
                "cause": "target-not-configured",
                "profile": "lab-dr-tenant",
                "incident": "a12c8152-0007",
            },
        )
        self.client.force_authenticate(self.fixture.owner)
        row = self.client.get(url(OPERATIONS, self.operation)).data
        self.assertEqual(
            row["failure"],
            {
                "reason_code": "precondition-failed",
                "cause": "target-not-configured",
                "detail": {"profile": "lab-dr-tenant", "incident": "a12c8152-0007"},
            },
        )

    def test_a_failure_without_a_cause(self):
        self.fail("storage-error", {})
        self.client.force_authenticate(self.fixture.owner)
        row = self.client.get(url(OPERATIONS, self.operation)).data
        self.assertEqual(
            row["failure"],
            {"reason_code": "storage-error", "cause": None, "detail": {}},
        )


class WaldurTerminationTest(AgentOperationBase):
    def setUp(self):
        super().setUp()
        self.fetch()
        self.event(self.operation, 1, "started", stage="snapshot")
        self.event(self.operation, 2, "progress", stage="upload", progressPercent=10)

    def last(self):
        return models.DREvent.objects.filter(operation=self.operation).latest("seq")

    def test_the_watchdog(self):
        backdate(self.operation, timedelta(hours=7))
        tasks.fail_stale_dr_operations()
        event = self.last()
        self.assertEqual(
            (event.seq, event.event, event.source),
            (3, "failed", enums.DREventSources.WALDUR),
        )
        self.assertEqual(
            event.payload,
            {"reasonCode": "internal-error", "detail": {"cause": "service-silent"}},
        )
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.last_seq, 3)
        self.client.force_authenticate(self.fixture.owner)
        row = self.client.get(url(OPERATIONS, self.operation)).data
        self.assertEqual(row["failure"]["cause"], "service-silent")
        # The timeline's last stage is not stretched by the portal's event.
        self.assertEqual(row["timing"]["stages"][-1]["stage"], "upload")

    def test_an_abort_the_portal_carries_out(self):
        self.client.force_authenticate(self.fixture.staff)
        self.client.post(url(OPERATIONS, self.operation, "abort"))
        event = self.last()
        self.assertEqual(
            (event.seq, event.event, event.source, event.user),
            (3, "aborted", enums.DREventSources.WALDUR, self.fixture.staff),
        )
        self.assertEqual(event.payload, {"detail": {"cause": "abort-requested"}})
        aborted = events(EventType.DR_OPERATION_ABORTED)
        self.assertEqual(len(aborted), 1)
        self.assertEqual(aborted[0].context["cause"], "abort-requested")
        self.assertEqual(aborted[0].context["user_uuid"], self.fixture.staff.uuid.hex)

        # The DR service cannot take that seq, nor report after the end.
        again = self.event(self.operation, 3, "aborted")
        self.assertEqual(again.data["applied"], False)
        late = self.event(self.operation, 4, "aborted")
        self.assertEqual(late.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            models.DREvent.objects.filter(operation=self.operation).count(), 3
        )

        self.client.force_authenticate(self.fixture.owner)
        timeline = self.client.get(url(OPERATIONS, self.operation, "timeline")).data
        self.assertEqual(
            [(row["seq"], row["source"]) for row in timeline],
            [(1, "service"), (2, "service"), (3, "waldur")],
        )
        self.assertEqual(timeline[-1]["user_uuid"], self.fixture.staff.uuid.hex)
        self.assertEqual(timeline[-1]["detail"], {"cause": "abort-requested"})

    def test_a_requested_abort_waits_for_the_service(self):
        self.client.force_authenticate(self.fixture.owner)
        self.client.post(url(OPERATIONS, self.operation, "abort"))
        self.assertEqual(self.last().seq, 2)
        self.assertEqual(len(events(EventType.DR_OPERATION_ABORT_REQUESTED)), 1)
        self.assertEqual(events(EventType.DR_OPERATION_ABORTED), [])
        # Its own seq is free for the service's report.
        reply = self.event(
            self.operation, 3, "aborted", detail={"cause": "abort-requested"}
        )
        self.assertEqual(reply.data, {"applied": True, "state": "ABORTED"})


class PendingAbortTest(AgentOperationBase):
    def test_an_unclaimed_operation_aborted_at_once(self):
        self.client.force_authenticate(self.fixture.owner)
        row = self.client.post(url(OPERATIONS, self.operation, "abort")).data
        self.assertEqual(row["state"], enums.DRStates.ABORTED)
        event = models.DREvent.objects.get(operation=self.operation)
        self.assertEqual((event.seq, event.source), (0, enums.DREventSources.WALDUR))
        # Nothing ran, so nothing started.
        self.assertIsNone(row["timing"]["started_at"])
        self.assertEqual(row["failure"]["cause"], "abort-requested")


class GateTimeoutEventTest(RecoverBase):
    def test_the_gate_timeout_is_on_the_timeline(self):
        gate = self.gate()
        operation = self.start()
        run = self.wait_at(operation, gate)
        run.deadline = timezone.now() - timedelta(minutes=1)
        run.save()
        gates.expire()
        event = models.DREvent.objects.filter(operation=operation).latest("seq")
        self.assertEqual(
            (event.seq, event.event, event.source),
            (2, "failed", enums.DREventSources.WALDUR),
        )
        self.assertEqual(
            event.payload,
            {
                "reasonCode": "input-timeout",
                "detail": {"cause": "gate-timed-out", "gate": gate.uuid.hex},
            },
        )
        operation.refresh_from_db()
        self.assertEqual(
            present(protocol.failure(operation))["detail"], {"gate": gate.uuid.hex}
        )


class ScopeQueryTest(AuditBase):
    def setUp(self):
        super().setUp()
        self.scope = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
        ).data["url"]

    def listed(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(reverse("event-list"), {"scope": self.scope})
        if response.status_code != status.HTTP_200_OK:
            return response.status_code
        return [row["event_type"] for row in response.data]

    def test_the_environment_lists_its_events(self):
        self.client.patch(
            factories.InfosystemEnvironmentFactory.get_url(self.environment),
            {"description": "x"},
        )
        manager = structure_factories.UserFactory()
        InfosystemRole.MANAGER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        self.environment.add_user(manager, InfosystemRole.MANAGER)
        self.policy.rpo_seconds = 60
        self.policy.save()
        backdate_policy = timezone.now() - timedelta(hours=1)
        models.DRPolicy.objects.filter(pk=self.policy.pk).update(
            created=backdate_policy
        )
        tasks.check_dr_rpo()
        listed = self.listed(self.fixture.owner)
        self.assertIn(EventType.INFOSYSTEM_UPDATED, listed)
        self.assertIn(EventType.ROLE_GRANTED, listed)
        self.assertIn(EventType.DR_RPO_BREACHED, listed)
        # A team member reads it too.
        self.assertIn(EventType.INFOSYSTEM_UPDATED, self.listed(manager))

    def test_the_team_reads_store_events_without_where_packages_go(self):
        store_url = reverse(
            "infosystem-dr-store-detail", kwargs={"uuid": self.store.uuid.hex}
        )
        self.client.patch(store_url, {"region": "eu-1"}, format="json")
        manager = structure_factories.UserFactory()
        InfosystemRole.MANAGER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
        self.environment.add_user(manager, InfosystemRole.MANAGER)

        def store_rows(user, scope):
            self.client.force_authenticate(user)
            response = self.client.get(reverse("event-list"), {"scope": scope})
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            return [
                row["context"]
                for row in response.data
                if row["event_type"] == EventType.DR_STORE_UPDATED
            ]

        team = store_rows(manager, self.scope)
        self.assertEqual(len(team), 1)
        self.assertEqual(team[0]["store_name"], self.store.name)
        for key in ("endpoint", "bucket"):
            self.assertNotIn(key, team[0])
            self.assertNotIn(
                str(getattr(self.store, key)), str(team[0]), f"{key} leaked"
            )

        self.client.force_authenticate(self.fixture.owner)
        customer_scope = self.client.get(
            structure_factories.CustomerFactory.get_url(self.customer)
        ).data["url"]
        owners = store_rows(self.fixture.owner, customer_scope)
        self.assertEqual(len(owners), 1)
        self.assertEqual(owners[0]["endpoint"], self.store.endpoint)
        self.assertEqual(owners[0]["bucket"], self.store.bucket)

    def test_a_stranger_sees_nothing(self):
        self.client.patch(
            factories.InfosystemEnvironmentFactory.get_url(self.environment),
            {"description": "x"},
        )
        listed = self.listed(structure_factories.UserFactory())
        self.assertIn(listed, ([], status.HTTP_400_BAD_REQUEST))

    def test_a_project_member_reads_only_bindings_of_their_projects(self):
        # Organization-wide, so it takes resources of any of its projects.
        self.environment.project = None
        self.environment.save()
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        theirs = marketplace_factories.ResourceFactory(
            project=self.project, offering=self.offering, state=Resource.States.OK
        )
        foreign = marketplace_factories.ResourceFactory(
            project=other_project, offering=self.offering, state=Resource.States.OK
        )
        component_url = factories.ComponentFactory.get_url(self.mail)
        for resource in (theirs, foreign):
            self.client.post(
                component_url + "bind/", {"resource": resource.uuid.hex}, format="json"
            )
        self.assertEqual(len(events(EventType.INFOSYSTEM_RESOURCE_BOUND)), 2)
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(reverse("event-list"), {"scope": self.scope})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        bound = [
            row["context"]["resource_uuid"]
            for row in response.data
            if row["event_type"] == EventType.INFOSYSTEM_RESOURCE_BOUND
        ]
        self.assertEqual(bound, [theirs.uuid.hex])
        # The owner reads both.
        self.assertEqual(
            self.listed(self.fixture.owner).count(EventType.INFOSYSTEM_RESOURCE_BOUND),
            2,
        )
