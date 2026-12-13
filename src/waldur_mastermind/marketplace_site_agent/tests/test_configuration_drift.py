"""Which configuration version a site agent runs, and what drifted since (#1641).

A site agent that takes its configuration from Waldur loads it once, at start.
It reports the version it loaded; Waldur keeps a digest of each version it
served, and tells the agent, and who manages the offering, whether the agent
needs a restart and what changed. Values are never returned: role backends
by name, every other setting by its key only.
"""

import datetime
import json
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.permissions.models import Role, RolePermission
from waldur_core.permissions.utils import has_permission
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    SITE_AGENT_OFFERING,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_site_agent import config_drift, models
from waldur_mastermind.marketplace_site_agent.tests import factories
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy

SECRET_LOOKING_VALUE = "s3cr3t-looking-value"


class DigestTest(test.APITestCase):
    def test_roles_are_kept_and_other_values_hashed(self):
        digest = config_drift.digest(
            {
                "name": "Cluster",
                "backend_type": "slurm",
                "order_processing_backend": "slurm",
                "stomp_enabled": True,
                "backend_settings": {
                    "allocation_prefix": SECRET_LOOKING_VALUE,
                    "ldap": {"uri": "ldap://x"},
                },
                "backend_components": {"cpu": {"unit_factor": 60}},
                "policy_settings": {"grace_ratio": 0.2},
            }
        )

        self.assertEqual(
            digest["roles"],
            {"backend_type": "slurm", "order_processing_backend": "slurm"},
        )
        self.assertEqual(set(digest["settings"]), {"stomp_enabled"})
        self.assertEqual(
            set(digest["backend_settings"]), {"allocation_prefix", "ldap.uri"}
        )
        self.assertEqual(set(digest["components"]["cpu"]), {"unit_factor"})
        self.assertEqual(set(digest["policy"]), {"grace_ratio"})
        self.assertNotIn(SECRET_LOOKING_VALUE, json.dumps(digest))
        self.assertNotIn("ldap://x", json.dumps(digest))

    def test_diff_names_what_changed(self):
        old = config_drift.digest(
            {
                "name": "Cluster",
                "backend_type": "slurm",
                "reporting_backend": "slurm",
                "stomp_enabled": True,
                "backend_settings": {"allocation_prefix": "a_", "qos": "normal"},
                "backend_components": {
                    "cpu": {"unit_factor": 60, "label": "CPU"},
                    "gpu": {"unit_factor": 1},
                },
                "policy_settings": {"grace_ratio": 0.2},
            }
        )
        new = config_drift.digest(
            {
                "name": "Cluster 2",
                "backend_type": "slurm",
                "reporting_backend": "cscs-dwdi-compute",
                "stomp_enabled": True,
                "resource_import_enabled": True,
                "backend_settings": {"allocation_prefix": "b_"},
                "backend_components": {
                    "cpu": {"unit_factor": 30, "label": "CPU"},
                    "mem": {"unit_factor": 1},
                },
            }
        )

        changes = config_drift.diff(old, new)

        self.assertEqual(
            changes,
            [
                change("offering", "name", "changed"),
                change(
                    "role",
                    "reporting_backend",
                    "changed",
                    old_backend="slurm",
                    new_backend="cscs-dwdi-compute",
                ),
                change("setting", "resource_import_enabled", "added"),
                change("backend_setting", "allocation_prefix", "changed"),
                change("backend_setting", "qos", "removed"),
                change("component", "cpu", "changed", fields=["unit_factor"]),
                change("component", "gpu", "removed"),
                change("component", "mem", "added"),
                change("policy", "grace_ratio", "removed"),
            ],
        )

    def test_same_configuration_has_no_changes(self):
        config = {"name": "x", "backend_type": "slurm", "backend_settings": {"a": 1}}
        self.assertEqual(
            config_drift.diff(config_drift.digest(config), config_drift.digest(config)),
            [],
        )


def change(section, key, kind, fields=None, old_backend=None, new_backend=None):
    return {
        "section": section,
        "key": key,
        "change": kind,
        "fields": fields or [],
        "old_backend": old_backend,
        "new_backend": new_backend,
    }


class AgentConfigurationDriftTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.offering_customer,
            name="Test SLURM Cluster",
        )
        self.offering.agent_configuration = {
            "order_processing_backend": "slurm",
            "membership_sync_backend": "slurm",
            "reporting_backend": "slurm",
            "backend_settings": {
                "default_account": "root",
                "customer_prefix": "c_",
                "project_prefix": "p_",
                "allocation_prefix": "a_",
                "cluster_name": "alpha",
            },
        }
        self.offering.save()
        self.cpu = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            name="CPU Hours",
            measured_unit="hours",
            unit_factor=60,
            billing_type=BillingTypes.USAGE,
        )
        for role in (CustomerRole.OWNER, OfferingRole.MANAGER):
            role.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
            role.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.offering_manager = structure_factories.UserFactory()
        self.offering.add_user(self.offering_manager, OfferingRole.MANAGER)
        self.identity = factories.AgentIdentityFactory(
            offering=self.offering, name=f"agent-{self.offering.uuid}"
        )

    def load(self):
        """What the agent does at start: read site_agent_config."""
        self.client.force_authenticate(self.offering_manager)
        response = self.client.get(
            marketplace_factories.OfferingFactory.get_url(
                self.offering, "site_agent_config"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return json.loads(response.content)["version"]

    def report(self, version, mode="order_process", user=None):
        self.client.force_authenticate(user or self.offering_manager)
        return self.client.post(
            factories.AgentIdentityFactory.get_url(
                self.identity, "report_configuration"
            ),
            {"agent_mode": mode, "configuration_version": version},
            format="json",
        )

    def status_of(self, user=None):
        self.client.force_authenticate(user or self.offering_manager)
        return self.client.get(
            factories.AgentIdentityFactory.get_url(
                self.identity, "configuration_status"
            )
        )

    def test_serving_the_configuration_keeps_its_digest(self):
        version = self.load()

        snapshot = models.AgentConfigurationSnapshot.objects.get(
            offering=self.offering, version=version
        )
        self.assertEqual(snapshot.digest["roles"]["order_processing_backend"], "slurm")
        self.assertNotIn("a_", json.dumps(snapshot.digest))

    def test_agent_reports_the_version_it_loaded_and_is_current(self):
        version = self.load()

        response = self.report(version)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["loaded_version"], version)
        self.assertEqual(response.data["current_version"], version)
        self.assertFalse(response.data["restart_needed"])
        self.assertEqual(response.data["changes"], [])
        report = models.AgentConfigurationReport.objects.get(identity=self.identity)
        self.assertEqual(report.agent_mode, "order_process")
        self.assertEqual(report.configuration_version, version)

    def test_a_change_in_waldur_makes_a_restart_needed_and_names_it(self):
        version = self.load()
        self.report(version)

        self.offering.agent_configuration["backend_settings"]["allocation_prefix"] = (
            SECRET_LOOKING_VALUE
        )
        self.offering.agent_configuration["reporting_backend"] = "cscs-dwdi-compute"
        self.offering.save()
        self.cpu.unit_factor = 30
        self.cpu.save()
        SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            actions="notify_organization_owners",
            limit_type="GrpTRESMins",
        )

        response = self.report(version)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["restart_needed"])
        self.assertTrue(response.data["changes_known"])
        self.assertNotEqual(response.data["current_version"], version)
        changes = {(c["section"], c["key"]): c for c in response.data["changes"]}
        self.assertEqual(
            changes[("backend_setting", "allocation_prefix")]["change"], "changed"
        )
        self.assertEqual(
            changes[("role", "reporting_backend")]["new_backend"], "cscs-dwdi-compute"
        )
        self.assertEqual(changes[("component", "cpu")]["fields"], ["unit_factor"])
        self.assertIn("policy", {section for section, _ in changes})
        self.assertNotIn(SECRET_LOOKING_VALUE, response.content.decode())

        # The agent stays where it is: nothing is reloaded or rewritten.
        report = models.AgentConfigurationReport.objects.get(identity=self.identity)
        self.assertEqual(report.configuration_version, version)

    def test_after_a_restart_the_agent_is_current_again(self):
        version = self.load()
        self.report(version)
        self.offering.name = "Renamed"
        self.offering.save()
        self.assertTrue(self.report(version).data["restart_needed"])

        new_version = self.load()
        response = self.report(new_version)

        self.assertFalse(response.data["restart_needed"])
        self.assertEqual(response.data["changes"], [])

    def test_status_lists_every_process_of_the_identity(self):
        version = self.load()
        self.report(version, mode="order_process")
        self.offering.name = "Renamed"
        self.offering.save()
        self.report(self.load(), mode="report")

        response = self.status_of()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        by_mode = {item["agent_mode"]: item for item in response.data}
        self.assertTrue(by_mode["order_process"]["restart_needed"])
        self.assertEqual(
            by_mode["order_process"]["changes"], [change("offering", "name", "changed")]
        )
        self.assertFalse(by_mode["report"]["restart_needed"])

    def test_identity_without_reports_has_an_empty_status(self):
        response = self.status_of()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_version_waldur_never_served_needs_a_restart_without_changes(self):
        self.load()

        response = self.report("f" * 64)

        self.assertTrue(response.data["restart_needed"])
        self.assertFalse(response.data["changes_known"])
        self.assertEqual(response.data["changes"], [])

    def test_malformed_version_is_refused(self):
        response = self.report("not-a-version")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_offering_of_another_type_is_refused(self):
        self.offering.type = BASIC_OFFERING
        self.offering.save()

        response = self.report("f" * 64)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_who_cannot_manage_the_agent_neither_reports_nor_reads(self):
        stranger = structure_factories.UserFactory()

        self.assertIn(
            self.report("f" * 64, user=stranger).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertIn(
            self.status_of(user=stranger).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(models.AgentConfigurationReport.objects.exists())

    def agent_user(self, offering=None):
        """A user holding only OFFERING.MANAGE_AGENT, as a site agent's token."""
        role, _ = Role.objects.get_or_create(
            name="OFFERING.AGENT_ONLY",
            content_type=ContentType.objects.get_for_model(Offering),
        )
        RolePermission.objects.get_or_create(
            role=role, permission=PermissionEnum.MANAGE_OFFERING_AGENT.value
        )
        user = structure_factories.UserFactory()
        (offering or self.offering).add_user(user, role)
        return user

    def test_agent_token_with_only_manage_agent_reports_and_reads(self):
        agent_user = self.agent_user()
        self.assertFalse(
            has_permission(
                mock.Mock(user=agent_user),
                PermissionEnum.UPDATE_OFFERING,
                self.offering,
            )
        )

        response = self.report(self.load(), user=agent_user)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.status_of(user=agent_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data), 1)

    def test_manager_or_agent_of_another_offering_is_refused(self):
        other = marketplace_factories.OfferingFactory(
            type=SITE_AGENT_OFFERING, state=OfferingStates.ACTIVE
        )
        other_manager = structure_factories.UserFactory()
        other.add_user(other_manager, OfferingRole.MANAGER)
        version = self.load()

        for user in (other_manager, self.agent_user(other)):
            self.assertIn(
                self.report(version, user=user).status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )
            self.assertIn(
                self.status_of(user=user).status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )
        self.assertFalse(models.AgentConfigurationReport.objects.exists())

    def test_identity_manager_reports_for_own_identity_only(self):
        version = self.load()
        identity_manager = structure_factories.UserFactory(
            is_identity_manager=True, managed_isds=["isd:efp"]
        )
        own = factories.AgentIdentityFactory(
            offering=self.offering, created_by=identity_manager
        )

        self.client.force_authenticate(identity_manager)
        body = {"agent_mode": "order_process", "configuration_version": version}
        response = self.client.post(
            factories.AgentIdentityFactory.get_url(own, "report_configuration"),
            body,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.get(
            factories.AgentIdentityFactory.get_url(own, "configuration_status")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        # The identity someone else created.
        self.assertIn(
            self.report(version, user=identity_manager).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertIn(
            self.status_of(user=identity_manager).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_unknown_agent_mode_is_refused(self):
        response = self.report(self.load(), mode="anything")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent_mode", response.data)
        self.assertFalse(models.AgentConfigurationReport.objects.exists())

    def test_report_of_a_process_that_stopped_is_forgotten(self):
        with freeze_time(timezone.now() - datetime.timedelta(days=8)):
            stopped = self.load()
            self.report(stopped, mode="report")
        self.offering.name = "Renamed"
        self.offering.save()
        current = self.load()

        self.report(current, mode="order_process")

        self.assertEqual(
            list(
                models.AgentConfigurationReport.objects.values_list(
                    "agent_mode", flat=True
                )
            ),
            ["order_process"],
        )
        self.assertEqual(
            [item["agent_mode"] for item in self.status_of().data], ["order_process"]
        )
        # Nothing pins the stopped process's version any more.
        self.assertFalse(
            models.AgentConfigurationSnapshot.objects.filter(version=stopped).exists()
        )

    def test_stale_report_is_not_shown_before_it_is_pruned(self):
        with freeze_time(timezone.now() - datetime.timedelta(days=8)):
            self.report(self.load())

        self.assertEqual(self.status_of().data, [])

    def test_serving_again_within_an_hour_writes_nothing(self):
        self.load()
        snapshot = models.AgentConfigurationSnapshot.objects.get(offering=self.offering)

        with mock.patch.object(config_drift, "prune") as prune:
            self.load()

        prune.assert_not_called()
        snapshot.refresh_from_db()
        last_served = snapshot.last_served
        with freeze_time(timezone.now() + datetime.timedelta(minutes=30)):
            self.load()
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.last_served, last_served)

        with freeze_time(timezone.now() + datetime.timedelta(hours=2)):
            self.load()
            snapshot.refresh_from_db()
            self.assertEqual(snapshot.last_served, timezone.now())

    def test_service_provider_endpoint_records_each_offering(self):
        second = marketplace_factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.offering_customer,
            name="Second cluster",
        )
        CustomerRole.OWNER.add_permission(
            PermissionEnum.GET_SERVICE_PROVIDER_API_SECRET_CODE
        )
        self.client.force_authenticate(self.fixture.offering_owner)

        response = self.client.get(
            marketplace_factories.ServiceProviderFactory.get_url(
                self.fixture.service_provider, "site_agent_config"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        served = {item["offering_uuid"]: item["version"] for item in response.data}
        for offering in (self.offering, second):
            self.assertTrue(
                models.AgentConfigurationSnapshot.objects.filter(
                    offering=offering, version=served[offering.uuid.hex]
                ).exists()
            )

    def test_declared_backend_secret_is_not_in_the_digest(self):
        self.offering.agent_configuration["backend_settings"]["ldap"] = {
            "uri": "ldap://ldap.example.com",
            "bind_password": SECRET_LOOKING_VALUE,
        }
        self.offering.save()

        version = self.load()

        digest = models.AgentConfigurationSnapshot.objects.get(
            offering=self.offering, version=version
        ).digest
        self.assertIn("ldap.uri", digest["backend_settings"])
        self.assertNotIn("ldap.bind_password", digest["backend_settings"])
        self.assertNotIn(SECRET_LOOKING_VALUE, json.dumps(digest))

    def test_history_keeps_only_what_is_current_referenced_or_recent(self):
        with freeze_time(timezone.now() - datetime.timedelta(days=3)):
            referenced = self.load()
            self.report(referenced)
            self.offering.name = "Second"
            self.offering.save()
            unreferenced = self.load()
        self.offering.name = "Third"
        self.offering.save()

        current = self.load()

        versions = set(
            models.AgentConfigurationSnapshot.objects.filter(
                offering=self.offering
            ).values_list("version", flat=True)
        )
        self.assertEqual(versions, {referenced, current})
        self.assertNotIn(unreferenced, versions)

    def test_recently_served_versions_are_kept_for_agents_yet_to_report(self):
        first = self.load()
        self.offering.name = "Second"
        self.offering.save()

        second = self.load()

        versions = set(
            models.AgentConfigurationSnapshot.objects.filter(
                offering=self.offering
            ).values_list("version", flat=True)
        )
        self.assertEqual(versions, {first, second})
