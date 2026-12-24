import json
import uuid
from datetime import timedelta
from typing import Any, cast
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import PersonalAccessToken
from waldur_core.core.tests.helpers import ApiTestCaseHost, present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ProjectRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.software_catalog import (
    availability,
    push,
    serializers,
    tasks,
)
from waldur_mastermind.marketplace.software_catalog.loaders.base import (
    BaseCatalogLoader,
)
from waldur_mastermind.marketplace.software_catalog.loaders.pushed import (
    PushedCatalogLoader,
)

from . import factories


def make_payload(packages=None, **kwargs):
    payload = {
        "name": "Cluster software",
        "version": "2026.10",
        "catalog_type": "binary_runtime",
        "description": "Modules installed on the cluster",
        "packages": packages
        if packages is not None
        else [
            {
                "name": "GROMACS",
                "description": "Molecular dynamics",
                "homepage": "https://www.gromacs.org/",
                "categories": ["chemistry"],
                "versions": [
                    {
                        "version": "2024.1",
                        "module_version": "2024.1-foss-2023b",
                        "release_date": "2024-02-29",
                        "metadata": {"toolchain": {"name": "foss", "version": "2023b"}},
                        "targets": [
                            {
                                "target_type": "cpu_architecture",
                                "target_name": "x86_64",
                                "target_subtype": "amd/zen3",
                                "location": "/apps/x86_64/amd/zen3",
                            },
                            {
                                "target_type": "cpu_architecture",
                                "target_name": "x86_64",
                                "target_subtype": "generic",
                            },
                        ],
                    },
                    {"version": "2023.3", "module_version": "2023.3-foss-2023a"},
                ],
            },
            {
                "name": "Python",
                "versions": [{"version": "3.12.1"}],
            },
            {
                "name": "numpy",
                "is_extension": True,
                "parent_software_names": ["Python"],
                "versions": [{"version": "1.26.4"}],
            },
        ],
    }
    payload.update(kwargs)
    return payload


def create_pat(user, scopes, bound_to=()):
    expires_at = timezone.now() + timedelta(days=30)
    token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
    PersonalAccessToken.objects.create(
        user=user,
        name="site-agent",
        token_prefix=prefix,
        token_hash=token_hash,
        scopes=scopes,
        allowed_scopes=[
            {
                "content_type_id": ContentType.objects.get_for_model(obj).id,
                "object_id": obj.id,
            }
            for obj in bound_to
        ],
        expires_at=expires_at,
    )
    return token


def make_publisher(offering, **user_fields):
    """A manager of ``offering``, whose role carries SOFTWARE_CATALOG.PUSH as
    permissions.yaml ships it."""
    publisher = structure_factories.UserFactory(**user_fields)
    offering.add_user(publisher, OfferingRole.MANAGER)
    OfferingRole.MANAGER.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)
    OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
    return publisher


def run_load_task_inline():
    """Run the load task when its on_commit callback queues it."""
    return mock.patch.object(
        tasks.load_pushed_software_catalog,
        "delay",
        side_effect=tasks.load_pushed_software_catalog,
    )


class SoftwareCatalogPushTestMixin(ApiTestCaseHost):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)

    def push_catalog(self, payload, user=None):
        self.client.force_authenticate(user or self.fixture.staff)
        url = factories.SoftwareCatalogFactory.get_list_url("push_catalog")
        with run_load_task_inline(), self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, payload, format="json")

    def pushed_catalog(self):
        return models.SoftwareCatalog.objects.get(
            name="Cluster software", version="2026.10"
        )


class PushCatalogTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def test_staff_pushes_a_catalog(self):
        response = self.push_catalog(make_payload())

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        catalog = self.pushed_catalog()
        self.assertEqual(response.data["catalog_uuid"], str(catalog.uuid))
        self.assertIsNone(response.data["offering_catalog_uuid"])
        self.assertFalse(catalog.offerings.exists())
        self.assertFalse(catalog.auto_update_enabled)
        self.assertTrue(catalog.pushed)

        self.assertEqual(catalog.description, "Modules installed on the cluster")
        self.assertIsNotNone(catalog.last_update_attempt)
        self.assertIsNotNone(catalog.last_successful_update)
        self.assertEqual(catalog.update_errors, "")
        self.assertFalse(catalog.pending_imports.exists())

        gromacs = catalog.packages.get(name="GROMACS")
        self.assertEqual(gromacs.categories, ["chemistry"])
        version = gromacs.versions.get(module_version="2024.1-foss-2023b")
        self.assertEqual(str(version.release_date), "2024-02-29")
        self.assertEqual(version.metadata["toolchain"]["name"], "foss")
        self.assertEqual(version.targets.count(), 2)
        numpy = catalog.packages.get(name="numpy")
        self.assertTrue(numpy.is_extension)
        self.assertEqual(
            list(numpy.parent_softwares.values_list("name", flat=True)), ["Python"]
        )

    def test_push_for_an_offering_links_the_catalog(self):
        response = self.push_catalog(make_payload(offering_uuid=self.offering.uuid.hex))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        link = models.OfferingSoftwareCatalog.objects.get(
            offering=self.offering, catalog=self.pushed_catalog()
        )
        self.assertEqual(response.data["offering_catalog_uuid"], str(link.uuid))
        self.assertFalse(link.tracks_installation)
        self.assertFalse(link.availability.exists())

    def test_catalog_appears_on_the_offering_software_tab(self):
        self.push_catalog(make_payload(offering_uuid=self.offering.uuid.hex))

        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex, "is_extension": False},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(package["name"] for package in response.data), ["GROMACS", "Python"]
        )

    def test_pushes_5000_versions_in_one_request(self):
        packages = [
            {
                "name": f"package-{p}",
                "versions": [
                    {
                        "version": f"{v}.0",
                        "targets": [
                            {"target_type": "cpu_architecture", "target_name": "x86_64"}
                        ],
                    }
                    for v in range(10)
                ],
            }
            for p in range(500)
        ]

        response = self.push_catalog(make_payload(packages))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        catalog = self.pushed_catalog()
        self.assertEqual(catalog.packages.count(), 500)
        self.assertEqual(
            models.SoftwareVersion.objects.filter(package__catalog=catalog).count(),
            5000,
        )
        self.assertEqual(
            models.SoftwareTarget.objects.filter(
                version__package__catalog=catalog
            ).count(),
            5000,
        )

    def test_push_without_the_push_permission_is_forbidden(self):
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)

        for user in (self.fixture.owner, manager, self.fixture.user):
            response = self.push_catalog(
                make_payload(offering_uuid=self.offering.uuid.hex), user=user
            )
            self.assertEqual(
                response.status_code, status.HTTP_403_FORBIDDEN, (user, response.data)
            )
        self.assertFalse(models.SoftwareCatalog.objects.exists())

    def test_offering_manager_pushes_a_catalog_for_its_offering(self):
        publisher = make_publisher(self.offering)

        response = self.push_catalog(
            make_payload(
                offering_uuid=self.offering.uuid.hex, tracks_installation=True
            ),
            user=publisher,
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(self.pushed_catalog().packages.count(), 3)
        link = models.OfferingSoftwareCatalog.objects.get(
            offering=self.offering, catalog=self.pushed_catalog()
        )
        self.assertTrue(link.tracks_installation)

    def test_push_permission_on_the_organization_or_service_provider_pushes(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)
        service_provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        provider_manager = structure_factories.UserFactory()
        service_provider.add_user(provider_manager, ServiceProviderRole.MANAGER)
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)

        for user in (self.fixture.owner, provider_manager):
            response = self.push_catalog(
                make_payload(offering_uuid=self.offering.uuid.hex), user=user
            )
            self.assertEqual(
                response.status_code, status.HTTP_202_ACCEPTED, (user, response.data)
            )

    def test_push_permission_on_another_offering_does_not_push_for_this_one(self):
        publisher = make_publisher(factories.OfferingFactory())

        response = self.push_catalog(
            make_payload(offering_uuid=self.offering.uuid.hex), user=publisher
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.SoftwareCatalog.objects.exists())
        self.assertFalse(models.OfferingSoftwareCatalog.objects.exists())

    @override_config(PAT_ENABLED=True)
    def test_token_bound_to_the_offering_cannot_use_a_role_on_its_organization(
        self,
    ):
        CustomerRole.OWNER.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)
        owner = self.fixture.owner
        owner.can_use_personal_access_tokens = True
        owner.save()
        push = PermissionEnum.PUSH_SOFTWARE_CATALOG.value
        url = factories.SoftwareCatalogFactory.get_list_url("push_catalog")
        payload = make_payload(offering_uuid=self.offering.uuid.hex)

        for bound_to, allowed in (([self.offering], False), ([], True)):
            self.client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {create_pat(owner, [push], bound_to)}"
            )
            with run_load_task_inline(), self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, payload, format="json")
            self.assertEqual(
                response.status_code,
                status.HTTP_202_ACCEPTED if allowed else status.HTTP_403_FORBIDDEN,
                (bound_to, response.data),
            )

    def test_anyone_but_staff_must_name_an_offering(self):
        publisher = make_publisher(self.offering)

        response = self.push_catalog(make_payload(), user=publisher)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("offering_uuid", response.data)
        self.assertFalse(models.SoftwareCatalog.objects.exists())

    def test_an_unknown_offering_is_forbidden_to_anyone_but_staff(self):
        publisher = make_publisher(self.offering)

        for offering_uuid in (factories.OfferingFactory.build().uuid.hex, "x"):
            response = self.push_catalog(
                make_payload(offering_uuid=offering_uuid), user=publisher
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        response = self.push_catalog(
            make_payload(offering_uuid=factories.OfferingFactory.build().uuid.hex)
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_config(PAT_ENABLED=True)
    def test_token_must_carry_the_push_permission(self):
        publisher = make_publisher(self.offering, can_use_personal_access_tokens=True)
        url = factories.SoftwareCatalogFactory.get_list_url("push_catalog")
        payload = make_payload(offering_uuid=self.offering.uuid.hex)
        push = PermissionEnum.PUSH_SOFTWARE_CATALOG.value
        update = PermissionEnum.UPDATE_OFFERING.value
        cases = (
            ([update], [], False),
            ([push], [factories.OfferingFactory()], False),
            ([push], [], True),
            # The agent's token may be bound to the offering it pushes for.
            ([push], [self.offering], True),
        )
        for scopes, bound_to, allowed in cases:
            self.client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {create_pat(publisher, scopes, bound_to)}"
            )
            with run_load_task_inline(), self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, payload, format="json")
            self.assertEqual(
                response.status_code,
                status.HTTP_202_ACCEPTED if allowed else status.HTTP_403_FORBIDDEN,
                (scopes, bound_to, response.data),
            )

    def test_catalogs_of_an_upstream_loader_cannot_be_pushed(self):
        eessi = factories.SoftwareCatalogFactory(
            name="EESSI", version="2026.06", catalog_type="binary_runtime"
        )

        for name, catalog_type in (
            ("EESSI", "binary_runtime"),
            ("EESSI", "source_package"),
            ("eessi", "binary_runtime"),
            ("Eessi", "binary_runtime"),
            ("Spack", "source_package"),
            ("SPACK", "source_package"),
        ):
            response = self.push_catalog(
                make_payload(name=name, version="2026.06", catalog_type=catalog_type)
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
            self.assertIn("name", response.data)
        self.assertFalse(eessi.packages.exists())
        self.assertFalse(models.PendingSoftwareCatalogImport.objects.exists())

    def test_a_staged_push_is_dropped_when_an_upstream_load_takes_the_catalog(self):
        catalog, _ = push.stage_import(make_payload(), sync=True)
        # An upstream loader writes into the catalog before the task runs.
        models.SoftwareCatalog.objects.filter(pk=catalog.pk).update(pushed=False)
        upstream = factories.SoftwarePackageFactory(catalog=catalog, name="Upstream")

        self.assertIsNone(push.load_pending_import(catalog.uuid.hex))

        catalog.refresh_from_db()
        self.assertFalse(catalog.pending_imports.exists())
        self.assertIn("upstream", catalog.update_errors)
        self.assertEqual(
            list(catalog.packages.values_list("id", flat=True)), [upstream.id]
        )

    def test_a_catalog_an_upstream_loader_created_under_another_name_is_refused(self):
        # load_eessi_catalog --catalog-name, then frozen by staff: no flag but
        # the push's own marks it as pushable.
        factories.SoftwareCatalogFactory(
            name="EESSI-pilot",
            version="2023.06",
            catalog_type="binary_runtime",
            auto_update_enabled=False,
        )
        publisher = make_publisher(self.offering)

        for user in (self.fixture.staff, publisher):
            response = self.push_catalog(
                make_payload(
                    name="EESSI-pilot",
                    version="2023.06",
                    sync=True,
                    offering_uuid=self.offering.uuid.hex,
                ),
                user=user,
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
            self.assertIn("name", response.data)
        self.assertFalse(models.PendingSoftwareCatalogImport.objects.exists())

    def test_push_updates_an_existing_catalog_of_the_same_identity(self):
        existing = factories.SoftwareCatalogFactory(
            name="Cluster software",
            version="2026.10",
            catalog_type="binary_runtime",
            description="Before",
            pushed=True,
        )

        response = self.push_catalog(make_payload())

        self.assertEqual(response.data["catalog_uuid"], str(existing.uuid))
        existing.refresh_from_db()
        self.assertEqual(existing.description, "Modules installed on the cluster")
        self.assertEqual(existing.packages.count(), 3)

    def test_repush_updates_changed_content(self):
        self.push_catalog(make_payload())
        payload = make_payload(description="Updated")
        gromacs = payload["packages"][0]
        gromacs["description"] = "New description"
        gromacs["versions"][0]["metadata"] = {"toolchain": {"name": "gfbf"}}
        gromacs["versions"][0]["targets"][0]["location"] = "/new/location"

        self.push_catalog(payload)

        catalog = self.pushed_catalog()
        self.assertEqual(catalog.description, "Updated")
        package = catalog.packages.get(name="GROMACS")
        self.assertEqual(package.description, "New description")
        version = package.versions.get(module_version="2024.1-foss-2023b")
        self.assertEqual(version.metadata, {"toolchain": {"name": "gfbf"}})
        self.assertEqual(
            version.targets.get(target_subtype="amd/zen3").location, "/new/location"
        )

    def _reduced_payload(self, sync):
        payload = make_payload(sync=sync)
        gromacs = payload["packages"][0]
        gromacs["versions"] = gromacs["versions"][:1]  # drop 2023.3
        gromacs["versions"][0]["targets"] = gromacs["versions"][0]["targets"][:1]
        payload["packages"] = [gromacs]  # drop Python and numpy
        return payload

    def test_sync_removes_absent_packages_versions_and_targets(self):
        self.push_catalog(make_payload())

        self.push_catalog(self._reduced_payload(sync=True))

        catalog = self.pushed_catalog()
        self.assertEqual(
            list(catalog.packages.values_list("name", flat=True)), ["GROMACS"]
        )
        version = models.SoftwareVersion.objects.get(package__catalog=catalog)
        self.assertEqual(version.module_version, "2024.1-foss-2023b")
        self.assertEqual(
            list(version.targets.values_list("target_subtype", flat=True)),
            ["amd/zen3"],
        )

    def test_sync_deletes_the_versions_of_a_package_listed_without_any(self):
        self.push_catalog(make_payload())
        payload = make_payload(sync=True)
        payload["packages"][0]["versions"] = []

        response = self.push_catalog(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        catalog = self.pushed_catalog()
        self.assertFalse(catalog.update_errors)
        gromacs = catalog.packages.get(name="GROMACS")
        self.assertFalse(gromacs.versions.exists())

    def test_without_sync_a_package_listed_without_versions_keeps_them(self):
        self.push_catalog(make_payload())
        payload = make_payload()
        payload["packages"][0]["versions"] = []

        response = self.push_catalog(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        catalog = self.pushed_catalog()
        self.assertFalse(catalog.update_errors)
        gromacs = catalog.packages.get(name="GROMACS")
        self.assertEqual(gromacs.versions.count(), 2)

    def test_without_sync_absent_entries_are_kept(self):
        self.push_catalog(make_payload())

        self.push_catalog(self._reduced_payload(sync=False))

        catalog = self.pushed_catalog()
        self.assertEqual(catalog.packages.count(), 3)
        self.assertEqual(
            models.SoftwareVersion.objects.filter(package__catalog=catalog).count(), 4
        )
        self.assertEqual(
            models.SoftwareTarget.objects.filter(
                version__package__catalog=catalog
            ).count(),
            2,
        )

    def test_failed_load_is_reported_in_update_errors(self):
        self.push_catalog(make_payload())
        catalog = self.pushed_catalog()
        last_success = catalog.last_successful_update

        with mock.patch.object(
            PushedCatalogLoader, "fetch_catalog_data", side_effect=ValueError("boom")
        ):
            response = self.push_catalog(make_payload(description="Changed"))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        catalog.refresh_from_db()
        self.assertIn("boom", catalog.update_errors)
        self.assertEqual(catalog.last_successful_update, last_success)
        self.assertEqual(catalog.description, "Modules installed on the cluster")
        self.assertFalse(catalog.pending_imports.exists())

    def test_database_error_during_load_is_rolled_back_and_reported(self):
        self.push_catalog(make_payload())
        catalog = self.pushed_catalog()
        last_success = catalog.last_successful_update

        def failing_sql(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        with mock.patch.object(
            BaseCatalogLoader, "_process_packages", side_effect=failing_sql
        ):
            response = self.push_catalog(make_payload(description="Changed"))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        catalog.refresh_from_db()
        self.assertIn("division by zero", catalog.update_errors)
        # The catalog fields the loader saved before failing are rolled back.
        self.assertEqual(catalog.description, "Modules installed on the cluster")
        self.assertEqual(catalog.last_successful_update, last_success)
        self.assertFalse(catalog.pending_imports.exists())

    def _stage(self, packages, sync, **kwargs):
        catalog, _ = push.stage_import(make_payload(packages, **kwargs), sync)
        return catalog

    def _package_names(self, catalog):
        return sorted(catalog.packages.values_list("name", flat=True))

    def test_merging_payloads_staged_before_a_load_are_all_loaded_in_order(self):
        catalog = self._stage([{"name": "A"}], sync=False, description="First")
        self._stage([{"name": "B"}], sync=False, description="Second")
        self._stage([{"name": "C"}], sync=False, description="Third")

        self.assertIsNotNone(push.load_pending_import(catalog.uuid.hex))
        # The tasks queued for the later payloads find nothing left to do.
        self.assertIsNone(push.load_pending_import(catalog.uuid.hex))

        catalog.refresh_from_db()
        self.assertEqual(self._package_names(catalog), ["A", "B", "C"])
        self.assertEqual(catalog.description, "Third")
        self.assertFalse(catalog.pending_imports.exists())

    def test_payload_committed_after_the_read_is_left_for_its_own_task(self):
        # A push that took its id first but committed only after this load
        # read the pending rows: a lower id appearing between read and delete.
        catalog = self._stage([{"name": "Reserved"}], sync=False)
        reserved = catalog.pending_imports.get()
        reserved_id = reserved.id
        reserved.delete()
        self._stage([{"name": "A"}], sync=False)

        # The function's only list() call is its read of the pending rows.
        reads = []

        def read_then_commit_late_push(rows):
            reads.append(rows)
            rows = list(rows)
            models.PendingSoftwareCatalogImport.objects.create(
                id=reserved_id,
                catalog=catalog,
                payload=make_payload([{"name": "Late"}]),
            )
            return rows

        with mock.patch.object(push, "list", read_then_commit_late_push, create=True):
            push.load_pending_import(catalog.uuid.hex)

        self.assertEqual(len(reads), 1)
        self.assertTrue(catalog.pending_imports.filter(id=reserved_id).exists())
        push.load_pending_import(catalog.uuid.hex)
        self.assertEqual(self._package_names(catalog), ["A", "Late"])

    def test_sync_payload_replaces_payloads_staged_before_it(self):
        catalog = self._stage([{"name": "A"}], sync=False)
        self._stage([{"name": "B"}], sync=True)
        self._stage([{"name": "C"}], sync=False)

        push.load_pending_import(catalog.uuid.hex)

        catalog.refresh_from_db()
        self.assertEqual(self._package_names(catalog), ["B", "C"])

    def test_sync_payload_followed_by_a_merging_one_still_deletes_stale_entries(self):
        self.push_catalog(make_payload([{"name": "Stale"}]))
        catalog = self._stage([{"name": "A"}], sync=True)
        self._stage([{"name": "B"}], sync=False)

        push.load_pending_import(catalog.uuid.hex)

        catalog.refresh_from_db()
        self.assertEqual(self._package_names(catalog), ["A", "B"])

    def test_one_failing_payload_does_not_stop_the_others(self):
        catalog = self._stage([{"name": "A"}], sync=False)
        self._stage([{"name": "Broken"}], sync=False)
        self._stage([{"name": "C"}], sync=False)
        original = PushedCatalogLoader.fetch_catalog_data

        def fetch(loader):
            if loader.payload["packages"][0]["name"] == "Broken":
                raise ValueError("boom")
            return original(loader)

        with mock.patch.object(PushedCatalogLoader, "fetch_catalog_data", fetch):
            push.load_pending_import(catalog.uuid.hex)

        catalog.refresh_from_db()
        self.assertEqual(self._package_names(catalog), ["A", "C"])
        self.assertIn("boom", catalog.update_errors)
        self.assertIsNotNone(catalog.last_successful_update)

    def _load_failing_broken(self, catalog):
        original = PushedCatalogLoader.fetch_catalog_data

        def fetch(loader):
            if loader.payload["packages"][0]["name"] == "Broken":
                raise ValueError("boom")
            return original(loader)

        with mock.patch.object(PushedCatalogLoader, "fetch_catalog_data", fetch):
            push.load_pending_import(catalog.uuid.hex)
        catalog.refresh_from_db()

    def test_failed_sync_payload_replaces_none_of_the_payloads_before_it(self):
        self.push_catalog(make_payload([{"name": "Loaded"}]))
        catalog = self._stage([{"name": "A"}], sync=False)
        self._stage([{"name": "Broken"}], sync=True)
        self._stage([{"name": "C"}], sync=False)

        self._load_failing_broken(catalog)

        # A is not lost with the sync that failed, and nothing loaded before
        # is deleted by it.
        self.assertEqual(self._package_names(catalog), ["A", "C", "Loaded"])
        self.assertIn("boom", catalog.update_errors)
        self.assertIsNotNone(catalog.last_successful_update)
        self.assertFalse(catalog.pending_imports.exists())

    def test_failed_sync_payload_falls_back_to_the_sync_before_it(self):
        self.push_catalog(make_payload([{"name": "Stale"}]))
        catalog = self._stage([{"name": "Dropped"}], sync=False)
        self._stage([{"name": "A"}], sync=True)
        self._stage([{"name": "B"}], sync=False)
        self._stage([{"name": "Broken"}], sync=True)
        self._stage([{"name": "C"}], sync=False)

        self._load_failing_broken(catalog)

        self.assertEqual(self._package_names(catalog), ["A", "B", "C"])
        self.assertIn("boom", catalog.update_errors)

    def test_failed_sync_payloads_alone_record_no_successful_update(self):
        catalog = self._stage([{"name": "Broken"}], sync=True)
        self._stage([{"name": "Broken"}], sync=True)

        self._load_failing_broken(catalog)

        self.assertIsNone(catalog.last_successful_update)
        self.assertEqual(catalog.update_errors.count("boom"), 2)


class RetentionOfPushedCatalogsTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    """Cleanup expires a pushed catalog no push refreshed, once nothing links it."""

    def age(self, days, **fields):
        catalog = models.SoftwareCatalog.objects.filter(pk=self.pushed_catalog().pk)
        catalog.update(
            last_successful_update=timezone.now() - timedelta(days=days), **fields
        )
        return catalog

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_an_unlinked_catalog_no_push_refreshed_expires(self):
        self.push_catalog(make_payload())
        catalog = self.age(91)

        tasks.cleanup_old_software_catalogs()

        self.assertFalse(catalog.exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_an_owned_unlinked_catalog_expires_too(self):
        self.push_catalog(make_payload(offering_uuid=self.offering.uuid.hex))
        models.OfferingSoftwareCatalog.objects.filter(offering=self.offering).delete()
        catalog = self.age(91)

        tasks.cleanup_old_software_catalogs()

        self.assertFalse(catalog.exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_a_catalog_that_never_loaded_expires_by_its_creation_date(self):
        self.push_catalog(make_payload())
        catalog = models.SoftwareCatalog.objects.filter(pk=self.pushed_catalog().pk)
        catalog.update(
            last_successful_update=None,
            created=timezone.now() - timedelta(days=91),
        )

        tasks.cleanup_old_software_catalogs()

        self.assertFalse(catalog.exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_a_linked_catalog_is_kept_however_old(self):
        self.push_catalog(make_payload(offering_uuid=self.offering.uuid.hex))
        catalog = self.age(365)

        tasks.cleanup_old_software_catalogs()

        self.assertTrue(catalog.exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_a_recently_pushed_catalog_is_kept(self):
        self.push_catalog(make_payload())
        catalog = self.age(89)

        tasks.cleanup_old_software_catalogs()

        self.assertTrue(catalog.exists())

    @override_config(SOFTWARE_CATALOG_RETENTION_DAYS=90)
    def test_a_push_staged_after_the_selection_keeps_the_catalog(self):
        self.push_catalog(make_payload())
        catalog = self.age(91)
        cutoff = timezone.now() - timedelta(days=90)
        selected = list(tasks._stale_catalogs(cutoff))
        self.assertEqual(selected, [catalog.get()])

        push.stage_import(make_payload(), sync=True)

        self.assertFalse(tasks._delete_if_unlinked(selected[0], cutoff))
        self.assertTrue(catalog.exists())

    @override_config(SOFTWARE_CATALOG_RETENTION_DAYS=90)
    def test_a_push_loaded_after_the_selection_keeps_the_catalog(self):
        self.push_catalog(make_payload())
        catalog = self.age(91)
        cutoff = timezone.now() - timedelta(days=90)
        selected = list(tasks._stale_catalogs(cutoff))

        catalog.update(last_successful_update=timezone.now())

        self.assertFalse(tasks._delete_if_unlinked(selected[0], cutoff))
        self.assertTrue(catalog.exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_a_catalog_with_a_push_waiting_to_load_is_kept(self):
        self.push_catalog(make_payload())
        catalog = self.age(91)
        push.stage_import(make_payload(), sync=True)

        tasks.cleanup_old_software_catalogs()

        self.assertTrue(catalog.exists())


class UpstreamRefreshOfPushedCatalogTest(
    SoftwareCatalogPushTestMixin, test.APITestCase
):
    """A pushed catalog is never refreshed from upstream, whatever its metadata."""

    def setUp(self):
        super().setUp()
        self.push_catalog(make_payload())
        # Spack's marker key, as a pushed payload's metadata might carry it.
        models.SoftwareCatalog.objects.filter(pk=self.pushed_catalog().pk).update(
            name="Spack",
            catalog_type="source_package",
            metadata={"data_source": "site"},
            auto_update_enabled=True,
        )
        self.catalog = models.SoftwareCatalog.objects.get(pk=self.pushed_catalog_pk())

    def pushed_catalog_pk(self):
        return models.SoftwareCatalog.objects.get(pushed=True).pk

    def test_update_catalog_refuses_a_pushed_catalog(self):
        self.client.force_authenticate(self.fixture.staff)
        with mock.patch.object(tasks.update_single_software_catalog, "delay") as delay:
            response = self.client.post(
                factories.SoftwareCatalogFactory.get_url(self.catalog, "update_catalog")
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        delay.assert_not_called()

    @override_config(SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True)
    def test_the_daily_update_leaves_a_pushed_catalog_alone(self):
        with mock.patch.object(tasks, "_update_single_catalog_row") as update_row:
            tasks.update_software_catalogs()

        refreshed = [call.args[1] for call in update_row.call_args_list]
        self.assertNotIn(self.catalog, refreshed)
        self.assertTrue(self.catalog.packages.exists())


class DuplicateCatalogThroughCrudTest(test.APITestCase):
    """Staff create and rename keep answering 400 for a duplicate."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.client.force_authenticate(self.fixture.staff)
        self.unowned = factories.SoftwareCatalogFactory(
            name="Dup", version="1.0", catalog_type="binary_runtime"
        )
        self.owned = factories.SoftwareCatalogFactory(
            name="Own", version="1.0", pushed=True, owner=self.fixture.customer
        )

    def test_creating_a_duplicate_of_a_catalog_without_owner_is_refused(self):
        response = self.client.post(
            factories.SoftwareCatalogFactory.get_list_url(),
            {"name": "Dup", "version": "1.0", "catalog_type": "binary_runtime"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("non_field_errors", response.data)

    def test_a_catalog_named_like_an_organizations_catalog_is_created(self):
        response = self.client.post(
            factories.SoftwareCatalogFactory.get_list_url(),
            {"name": "Own", "version": "1.0", "catalog_type": "binary_runtime"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_renaming_onto_a_catalog_without_owner_is_refused(self):
        other = factories.SoftwareCatalogFactory(
            name="Other", version="1.0", catalog_type="binary_runtime"
        )

        response = self.client.patch(
            factories.SoftwareCatalogFactory.get_url(other), {"name": "Dup"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("non_field_errors", response.data)

    def test_renaming_an_owned_catalog_onto_a_name_without_owner_is_accepted(self):
        response = self.client.patch(
            factories.SoftwareCatalogFactory.get_url(self.owned),
            {"name": "Dup", "catalog_type": "binary_runtime"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_renaming_onto_a_catalog_of_the_same_owner_is_refused(self):
        sibling = factories.SoftwareCatalogFactory(
            name="Sibling",
            version="1.0",
            catalog_type=self.owned.catalog_type,
            pushed=True,
            owner=self.fixture.customer,
        )

        response = self.client.patch(
            factories.SoftwareCatalogFactory.get_url(sibling), {"name": "Own"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_saving_a_catalog_unchanged_is_not_a_duplicate_of_itself(self):
        response = self.client.patch(
            factories.SoftwareCatalogFactory.get_url(self.owned),
            {"description": "Same"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class PushedInstallationStateTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def push_with_installation(self, payload=None, **kwargs):
        payload = payload or make_payload()
        payload.update(
            {
                "offering_uuid": self.offering.uuid.hex,
                "tracks_installation": True,
                **kwargs,
            }
        )
        return self.push_catalog(payload)

    def link(self):
        return models.OfferingSoftwareCatalog.objects.get(
            offering=self.offering, catalog=self.pushed_catalog()
        )

    def installed_state(self):
        return {
            (
                row.version.package.name,
                row.version.module_version or row.version.version,
            ): row.installed
            for row in self.link().availability.select_related("version__package")
        }

    def test_pushed_versions_are_installed_unless_marked_otherwise(self):
        payload = make_payload()
        payload["packages"][0]["versions"][1]["installed"] = False

        response = self.push_with_installation(payload)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertTrue(self.link().tracks_installation)
        # The extension is never matched by installation state.
        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): False,
                ("Python", "3.12.1"): True,
            },
        )

    def test_installed_state_follows_the_installed_filter(self):
        payload = make_payload()
        payload["packages"][0]["versions"][1]["installed"] = False
        self.push_with_installation(payload)

        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(
            factories.SoftwareVersionFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex, "installed": False},
        )

        self.assertEqual(
            [version["module_version"] for version in response.data],
            ["2023.3-foss-2023a"],
        )

    def test_tracking_and_state_are_written_only_when_the_push_loads(self):
        payload = make_payload(
            offering_uuid=self.offering.uuid.hex, tracks_installation=True
        )
        self.client.force_authenticate(self.fixture.staff)
        with mock.patch.object(tasks.load_pushed_software_catalog, "delay"):
            self.client.post(
                factories.SoftwareCatalogFactory.get_list_url("push_catalog"),
                payload,
                format="json",
            )

        # Staged, not loaded: the link must not track installation without state.
        self.assertFalse(self.link().tracks_installation)
        push.load_pending_import(self.pushed_catalog().uuid.hex)
        self.assertTrue(self.link().tracks_installation)
        self.assertEqual(len(self.installed_state()), 3)

    def test_failed_load_writes_neither_tracking_nor_state(self):
        with mock.patch.object(
            PushedCatalogLoader, "fetch_catalog_data", side_effect=ValueError("boom")
        ):
            self.push_with_installation()

        self.assertFalse(self.link().tracks_installation)
        self.assertFalse(self.link().availability.exists())
        self.assertIn("boom", self.pushed_catalog().update_errors)

    def test_failed_state_write_rolls_back_the_load(self):
        with mock.patch.object(
            availability,
            "record_installed",
            side_effect=self._failing_sql,
        ):
            self.push_with_installation()

        catalog = self.pushed_catalog()
        self.assertFalse(catalog.packages.exists())
        self.assertIn("division by zero", catalog.update_errors)
        self.assertFalse(self.link().tracks_installation)

    def test_load_rolled_back_by_its_state_write_is_not_counted(self):
        payload = make_payload(
            offering_uuid=self.offering.uuid.hex, tracks_installation=True
        )
        self.client.force_authenticate(self.fixture.staff)
        with mock.patch.object(tasks.load_pushed_software_catalog, "delay"):
            self.client.post(
                factories.SoftwareCatalogFactory.get_list_url("push_catalog"),
                payload,
                format="json",
            )

        with mock.patch.object(
            availability, "record_installed", side_effect=self._failing_sql
        ):
            stats = push.load_pending_import(self.pushed_catalog().uuid.hex)

        self.assertEqual(stats, {})

    @staticmethod
    def _failing_sql(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")

    def test_sync_push_drops_the_state_of_removed_versions(self):
        self.push_with_installation()
        payload = make_payload()
        payload["packages"] = payload["packages"][:1]

        self.push_with_installation(payload, sync=True)

        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): True,
            },
        )

    def test_repush_flips_installed_state(self):
        self.push_with_installation()
        payload = make_payload()
        payload["packages"][1]["versions"][0]["installed"] = False

        self.push_with_installation(payload)

        self.assertFalse(self.installed_state()[("Python", "3.12.1")])

    def test_bare_version_names_only_itself(self):
        # Availability items fall back to every build of a release; a pushed
        # version names exactly the row the loader wrote it under.
        packages = [
            {
                "name": "GROMACS",
                "versions": [
                    {"version": "2024.1", "installed": False},
                    {"version": "2024.1", "module_version": "2024.1-foss-2023b"},
                ],
            }
        ]

        self.push_with_installation(make_payload(packages))

        self.assertEqual(
            self.installed_state(),
            {("GROMACS", "2024.1"): False, ("GROMACS", "2024.1-foss-2023b"): True},
        )

    def stage_with_installation(self, offering, sync=True, packages=None, **kwargs):
        catalog, _ = push.stage_import(
            make_payload(packages), sync, offering=offering, **kwargs
        )
        return catalog

    def test_tracking_of_a_push_replaced_before_it_loaded_is_kept(self):
        # A site agent's first push switches tracking on; its next periodic
        # push, which leaves the switch unset, is staged before the first loads.
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        payload = make_payload()
        payload["packages"][0]["versions"][1]["installed"] = False
        self.stage_with_installation(self.offering, packages=payload["packages"])

        push.load_pending_import(catalog.uuid.hex)

        self.assertTrue(self.link().tracks_installation)
        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): False,
                ("Python", "3.12.1"): True,
            },
        )

    def test_explicit_tracking_of_the_loaded_push_wins_over_a_replaced_one(self):
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        self.stage_with_installation(self.offering, tracks_installation=False)

        push.load_pending_import(catalog.uuid.hex)

        self.assertFalse(self.link().tracks_installation)

    def test_state_of_a_push_replaced_by_another_offerings_push_is_kept(self):
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        other_offering = factories.OfferingFactory(customer=self.fixture.customer)
        # The other offering's push drops Python and adds a package.
        packages = make_payload()["packages"][:1] + [{"name": "jq"}]
        self.stage_with_installation(other_offering, packages=packages)

        push.load_pending_import(catalog.uuid.hex)

        catalog.refresh_from_db()
        self.assertEqual(catalog.update_errors, "")
        self.assertTrue(self.link().tracks_installation)
        # Recorded against the loaded content: Python is gone, and jq, which
        # this offering's push never named, reads as not installed.
        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): True,
            },
        )
        other_link = models.OfferingSoftwareCatalog.objects.get(
            offering=other_offering, catalog=catalog
        )
        self.assertFalse(other_link.tracks_installation)

    def test_state_of_a_replaced_push_comes_before_a_later_chunk_of_its_link(self):
        # The agent's first chunk names everything; a staff sync push lands
        # before it loads, and the agent's next chunk merges in jq.
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        push.stage_import(make_payload(), sync=True, offering=self.offering)
        self.stage_with_installation(
            self.offering,
            sync=False,
            packages=[{"name": "jq", "versions": [{"version": "1.7"}]}],
        )

        push.load_pending_import(catalog.uuid.hex)

        self.assertTrue(self.link().tracks_installation)
        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): True,
                ("Python", "3.12.1"): True,
                ("jq", "1.7"): True,
            },
        )

    def test_failed_sync_push_keeps_the_state_of_the_push_before_it(self):
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        self.stage_with_installation(self.offering, packages=[{"name": "Broken"}])
        self.stage_with_installation(
            self.offering,
            sync=False,
            packages=[{"name": "jq", "versions": [{"version": "1.7"}]}],
        )
        original = PushedCatalogLoader.fetch_catalog_data

        def fetch(loader):
            if loader.payload["packages"][0]["name"] == "Broken":
                raise ValueError("boom")
            return original(loader)

        with mock.patch.object(PushedCatalogLoader, "fetch_catalog_data", fetch):
            push.load_pending_import(catalog.uuid.hex)

        self.assertIn("boom", self.pushed_catalog().update_errors)
        # The failed sync replaces nothing: the push before it loads with its
        # state, then the merge on top.
        self.assertTrue(self.link().tracks_installation)
        self.assertEqual(
            self.installed_state(),
            {
                ("GROMACS", "2024.1-foss-2023b"): True,
                ("GROMACS", "2023.3-foss-2023a"): True,
                ("Python", "3.12.1"): True,
                ("jq", "1.7"): True,
            },
        )

    def test_failed_state_of_a_replaced_push_keeps_the_loads(self):
        catalog = self.stage_with_installation(self.offering, tracks_installation=True)
        # Replaced by a push for another offering of the organization, so
        # the failed state belongs to a link the replacing load does not write.
        second = factories.OfferingFactory(customer=self.fixture.customer)
        push.stage_import(make_payload([{"name": "jq"}]), sync=True, offering=second)
        original = push.record_pushed_installation
        replaced_link_id = self.link().id

        def fail_for_the_replaced_link(row, catalog):
            if row.offering_catalog_id == replaced_link_id:
                raise DatabaseError("boom")
            return original(row, catalog)

        with mock.patch.object(
            push,
            "record_pushed_installation",
            side_effect=fail_for_the_replaced_link,
        ):
            push.load_pending_import(catalog.uuid.hex)

        catalog.refresh_from_db()
        self.assertEqual(self._package_names(catalog), ["jq"])
        self.assertIn("boom", catalog.update_errors)
        self.assertIsNotNone(catalog.last_successful_update)
        self.assertFalse(self.link().tracks_installation)

    def _package_names(self, catalog):
        return sorted(catalog.packages.values_list("name", flat=True))

    def test_push_without_tracking_leaves_the_link_as_it_is(self):
        self.push_with_installation()

        self.push_catalog(make_payload(offering_uuid=self.offering.uuid.hex))

        self.assertTrue(self.link().tracks_installation)

    def test_push_can_switch_tracking_off(self):
        self.push_with_installation()

        self.push_with_installation(tracks_installation=False)

        self.assertFalse(self.link().tracks_installation)
        # A link without tracking keeps no installation state.
        self.assertEqual(self.installed_state(), {})

    def test_push_switching_tracking_back_on_writes_only_its_own_state(self):
        payload = make_payload()
        payload["packages"].append({"name": "jq", "versions": [{"version": "1.7"}]})
        self.push_with_installation(payload)
        self.push_with_installation(tracks_installation=False)

        # Without sync: jq, uninstalled while tracking was off, is not
        # brought back by the state recorded before.
        self.push_with_installation(
            make_payload([{"name": "Python", "versions": [{"version": "3.12.1"}]}])
        )

        self.assertEqual(self.installed_state(), {("Python", "3.12.1"): True})

    def test_link_removed_before_the_load_still_loads_the_catalog(self):
        payload = make_payload(
            offering_uuid=self.offering.uuid.hex, tracks_installation=True
        )
        self.client.force_authenticate(self.fixture.staff)
        with mock.patch.object(tasks.load_pushed_software_catalog, "delay"):
            self.client.post(
                factories.SoftwareCatalogFactory.get_list_url("push_catalog"),
                payload,
                format="json",
            )
        self.link().delete()

        push.load_pending_import(self.pushed_catalog().uuid.hex)

        catalog = self.pushed_catalog()
        self.assertEqual(catalog.packages.count(), 3)
        self.assertEqual(catalog.update_errors, "")

    def test_load_locks_the_catalog_before_the_link(self):
        # set_software_availability takes them in the same order; the reverse
        # would deadlock against it.
        with CaptureQueriesContext(connection) as queries:
            self.push_with_installation()

        catalog_table = models.SoftwareCatalog._meta.db_table
        link_table = models.OfferingSoftwareCatalog._meta.db_table
        locks = [
            table
            for query in queries
            if "FOR " in query["sql"] and "UPDATE" in query["sql"]
            for table in (catalog_table, link_table)
            if f'FROM "{table}"' in query["sql"]
        ]
        self.assertEqual(locks, [catalog_table, link_table])


class PushCatalogValidationTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def assert_rejected(self, payload):
        response = self.push_catalog(payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.SoftwareCatalog.objects.exists())
        self.assertFalse(models.PendingSoftwareCatalogImport.objects.exists())
        return response

    def test_duplicate_package_names_are_rejected(self):
        self.assert_rejected(make_payload([{"name": "A"}, {"name": "A"}]))

    def test_duplicate_versions_are_rejected(self):
        self.assert_rejected(
            make_payload(
                [{"name": "A", "versions": [{"version": "1"}, {"version": "1"}]}]
            )
        )

    def test_duplicate_targets_are_rejected(self):
        target = {"target_type": "cpu_architecture", "target_name": "x86_64"}
        self.assert_rejected(
            make_payload(
                [
                    {
                        "name": "A",
                        "versions": [{"version": "1", "targets": [target, target]}],
                    }
                ]
            )
        )

    def test_extension_needs_a_parent_of_the_payload(self):
        self.assert_rejected(
            make_payload(
                [
                    {
                        "name": "numpy",
                        "is_extension": True,
                        "parent_software_names": ["Python"],
                    }
                ]
            )
        )
        self.assert_rejected(make_payload([{"name": "numpy", "is_extension": True}]))

    def test_unknown_catalog_type_is_rejected(self):
        self.assert_rejected(make_payload(catalog_type="unknown"))

    def test_too_long_fields_are_rejected(self):
        self.assert_rejected(make_payload([{"name": "A" * 201}]))
        long_url = "https://example.com/" + "a" * 200
        self.assert_rejected(make_payload(source_url=long_url))

    def test_invalid_homepages_are_dropped_not_rejected(self):
        packages = [
            {"name": "A", "homepage": "www.example.org"},
            {"name": "B", "homepage": "https://example.com/" + "a" * 200},
            {"name": "C", "homepage": " https://example.org/c "},
        ]

        response = self.push_catalog(make_payload(packages))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(
            dict(self.pushed_catalog().packages.values_list("name", "homepage")),
            {"A": "", "B": "", "C": "https://example.org/c"},
        )

    def test_tracking_requires_an_offering(self):
        response = self.assert_rejected(make_payload(tracks_installation=True))
        self.assertIn("tracks_installation", response.data)

    def test_unknown_offering_is_rejected(self):
        response = self.assert_rejected(
            make_payload(offering_uuid="0" * 32, tracks_installation=True)
        )
        self.assertIn("offering_uuid", response.data)

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_ENTRIES=5)
    def test_payload_above_the_limit_is_rejected(self):
        response = self.assert_rejected(make_payload())
        self.assertIn("packages", response.data)

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_ENTRIES=10)
    def test_payload_at_the_limit_is_accepted(self):
        # 3 packages + 4 versions + 2 targets
        response = self.push_catalog(make_payload())
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    def test_malformed_entries_are_rejected_not_crashed(self):
        self.assert_rejected(make_payload(["not a package"]))
        self.assert_rejected(make_payload([{"name": "A", "versions": "not a list"}]))


class CatalogLinkTrackingTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def test_catalog_can_be_linked_with_installation_tracking(self):
        catalog = factories.SoftwareCatalogFactory()
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(self.offering, "add_software_catalog")

        response = self.client.post(
            url,
            {"catalog": catalog.uuid.hex, "tracks_installation": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            models.OfferingSoftwareCatalog.objects.get(
                offering=self.offering, catalog=catalog
            ).tracks_installation
        )

    def test_update_software_catalog_toggles_installation_tracking(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(
            self.offering, "update_software_catalog"
        )

        response = self.client.patch(
            url,
            {"offering_catalog_uuid": link.uuid.hex, "tracks_installation": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["tracks_installation"])
        link.refresh_from_db()
        self.assertTrue(link.tracks_installation)

    def test_link_update_writes_only_the_fields_given(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)
        # A load switches tracking on after the update read the link.
        models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).update(
            tracks_installation=True
        )

        serializer = serializers.OfferingSoftwareCatalogUpdateSerializer(
            link, data={"enabled_cpu_family": ["x86_64"]}, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        # The response shows it too, not the value read before the update.
        self.assertTrue(serializer.data["tracks_installation"])
        link.refresh_from_db()
        self.assertEqual(link.enabled_cpu_family, ["x86_64"])
        self.assertTrue(link.tracks_installation)

    def test_switching_tracking_off_forgets_the_installed_versions(self):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, tracks_installation=True
        )
        version = factories.SoftwareVersionFactory(
            package=factories.SoftwarePackageFactory(catalog=link.catalog)
        )
        models.OfferingSoftwareAvailability.objects.create(
            offering_catalog=link, version=version, installed=True
        )
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(
            self.offering, "update_software_catalog"
        )

        response = self.client.patch(
            url,
            {"offering_catalog_uuid": link.uuid.hex, "tracks_installation": False},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(link.availability.exists())

    def test_link_update_locks_the_catalog_before_the_link(self):
        # A sync load of a pushed catalog locks the catalog, deletes versions
        # and with them the link's installation state, then locks the link;
        # an update taking the link first would deadlock with it.
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, tracks_installation=True
        )
        self.client.force_authenticate(self.fixture.owner)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.patch(
                factories.OfferingFactory.get_url(
                    self.offering, "update_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex, "tracks_installation": False},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        catalog_table = models.SoftwareCatalog._meta.db_table
        link_table = models.OfferingSoftwareCatalog._meta.db_table
        first_writes = [
            table
            for query in queries
            for table in (catalog_table, link_table)
            if (
                f'FROM "{table}"' in query["sql"]
                and "FOR NO KEY UPDATE" in query["sql"]
            )
            or query["sql"].startswith(f'UPDATE "{table}"')
            or query["sql"].startswith(f'DELETE FROM "{table}"')
        ]
        self.assertEqual(first_writes[:2], [catalog_table, link_table])

    def test_link_moved_during_the_update_is_a_conflict(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)
        other = factories.SoftwareCatalogFactory()
        self.client.force_authenticate(self.fixture.owner)
        real_get = models.OfferingSoftwareCatalog.objects.get

        def move_then_get(*args, **kwargs):
            # Another update moves the link between the catalog read and
            # the lock.
            models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).update(
                catalog=other
            )
            return real_get(*args, **kwargs)

        with mock.patch.object(
            models.OfferingSoftwareCatalog.objects,
            "select_for_update",
            return_value=mock.Mock(get=move_then_get),
        ):
            response = self.client.patch(
                factories.OfferingFactory.get_url(
                    self.offering, "update_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex, "enabled_cpu_family": []},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def lock_order(self, queries):
        catalog_table = models.SoftwareCatalog._meta.db_table
        link_table = models.OfferingSoftwareCatalog._meta.db_table
        return [
            table
            for query in queries
            for table in (catalog_table, link_table)
            if (f'FROM "{table}"' in query["sql"] and "FOR " in query["sql"])
            or query["sql"].startswith(f'UPDATE "{table}"')
            or query["sql"].startswith(f'DELETE FROM "{table}"')
        ]

    def test_link_removal_locks_the_catalog_before_the_link(self):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, tracks_installation=True
        )
        self.client.force_authenticate(self.fixture.owner)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                factories.OfferingFactory.get_url(
                    self.offering, "remove_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.OfferingSoftwareCatalog.objects.filter(pk=link.pk))
        self.assertEqual(
            self.lock_order(queries)[:2],
            [
                models.SoftwareCatalog._meta.db_table,
                models.OfferingSoftwareCatalog._meta.db_table,
            ],
        )

    def test_link_removed_during_the_update_is_not_found(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)
        self.client.force_authenticate(self.fixture.owner)
        real_get = models.OfferingSoftwareCatalog.objects.get

        def delete_then_get(*args, **kwargs):
            # Another request removes the link after the catalog is locked.
            models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).delete()
            return real_get(*args, **kwargs)

        with mock.patch.object(
            models.OfferingSoftwareCatalog.objects,
            "select_for_update",
            return_value=mock.Mock(get=delete_then_get),
        ):
            response = self.client.patch(
                factories.OfferingFactory.get_url(
                    self.offering, "update_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex, "enabled_cpu_family": []},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def remove_while(self, link, change):
        real_get = models.OfferingSoftwareCatalog.objects.get

        def change_then_get(*args, **kwargs):
            # Another request changes the link before it is locked.
            change()
            return real_get(*args, **kwargs)

        self.client.force_authenticate(self.fixture.owner)
        with mock.patch.object(
            models.OfferingSoftwareCatalog.objects,
            "select_for_update",
            return_value=mock.Mock(get=change_then_get),
        ):
            return self.client.post(
                factories.OfferingFactory.get_url(
                    self.offering, "remove_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex},
                format="json",
            )

    def test_link_removed_during_the_removal_is_not_found(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)

        response = self.remove_while(
            link,
            lambda: models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).delete(),
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_link_moved_during_the_removal_is_a_conflict(self):
        link = factories.OfferingSoftwareCatalogFactory(offering=self.offering)
        other = factories.SoftwareCatalogFactory()

        response = self.remove_while(
            link,
            lambda: models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).update(
                catalog=other
            ),
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(models.OfferingSoftwareCatalog.objects.filter(pk=link.pk))


class SoftwareAvailabilityTestMixin(SoftwareCatalogPushTestMixin):
    def setUp(self):
        super().setUp()
        # A shared upstream catalog, linked and tracked per offering.
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI")
        gromacs = factories.SoftwarePackageFactory(catalog=self.catalog, name="GROMACS")
        self.gromacs_foss = factories.SoftwareVersionFactory(
            package=gromacs, version="2024.1", module_version="2024.1-foss-2023b"
        )
        self.gromacs_gfbf = factories.SoftwareVersionFactory(
            package=gromacs, version="2024.1", module_version="2024.1-gfbf-2023b"
        )
        self.gromacs_old = factories.SoftwareVersionFactory(
            package=gromacs, version="2023.3", module_version=""
        )
        python = factories.SoftwarePackageFactory(catalog=self.catalog, name="Python")
        self.python = factories.SoftwareVersionFactory(package=python, version="3.12")
        numpy = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="numpy", is_extension=True
        )
        self.numpy = factories.SoftwareVersionFactory(package=numpy, version="1.26")
        self.link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog, tracks_installation=True
        )

    def set_availability(self, items, sync=False, link=None, user=None, **kwargs):
        self.client.force_authenticate(user or self.fixture.owner)
        url = factories.OfferingFactory.get_url(
            self.offering, "set_software_availability"
        )
        return self.client.post(
            url,
            {
                "offering_catalog_uuid": (link or self.link).uuid.hex,
                "sync": sync,
                "items": items,
                **kwargs,
            },
            format="json",
        )

    def installed_versions(self):
        return set(
            self.link.availability.filter(installed=True).values_list(
                "version_id", flat=True
            )
        )


class SetSoftwareAvailabilityTest(SoftwareAvailabilityTestMixin, test.APITestCase):
    def test_versions_are_marked_by_module_and_by_package_and_version(self):
        response = self.set_availability(
            [
                {"module": "GROMACS/2024.1-foss-2023b", "installed": True},
                {"package": "Python", "version": "3.12", "installed": True},
                {"package": "GROMACS", "version": "2023.3", "installed": False},
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["installed"], 2)
        self.assertEqual(response.data["not_installed"], 1)
        self.assertEqual(response.data["unmatched"], [])
        self.assertEqual(
            self.installed_versions(), {self.gromacs_foss.id, self.python.id}
        )
        self.assertFalse(self.link.availability.get(version=self.gromacs_old).installed)

    def test_a_version_string_names_every_build_of_the_release(self):
        response = self.set_availability(
            [{"package": "GROMACS", "version": "2024.1", "installed": True}]
        )

        self.assertEqual(response.data["installed"], 2)
        self.assertEqual(
            self.installed_versions(), {self.gromacs_foss.id, self.gromacs_gfbf.id}
        )

    def test_unmatched_items_are_returned_not_rejected(self):
        unknown = {"module": "LAMMPS/2Aug2023", "installed": True}
        extension = {"package": "numpy", "version": "1.26", "installed": True}

        response = self.set_availability(
            [unknown, extension, {"module": "Python/3.12", "installed": True}]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["unmatched"], [unknown, extension])
        self.assertEqual(self.installed_versions(), {self.python.id})

    def test_sync_marks_absent_versions_not_installed(self):
        self.set_availability(
            [
                {"module": "GROMACS/2024.1-foss-2023b", "installed": True},
                {"module": "Python/3.12", "installed": True},
            ]
        )

        response = self.set_availability(
            [{"module": "Python/3.12", "installed": True}], sync=True
        )

        self.assertEqual(response.data["not_installed"], 1)
        self.assertEqual(self.installed_versions(), {self.python.id})

    def test_without_sync_absent_versions_keep_their_state(self):
        self.set_availability(
            [
                {"module": "GROMACS/2024.1-foss-2023b", "installed": True},
                {"module": "Python/3.12", "installed": True},
            ]
        )

        self.set_availability([{"module": "Python/3.12", "installed": False}])

        self.assertEqual(self.installed_versions(), {self.gromacs_foss.id})

    def test_later_item_wins_for_the_same_version(self):
        response = self.set_availability(
            [
                {"module": "Python/3.12", "installed": True},
                {"package": "Python", "version": "3.12", "installed": False},
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.installed_versions(), set())

    def test_shared_catalog_itself_is_not_written(self):
        modified = self.catalog.modified

        self.set_availability([{"module": "Python/3.12", "installed": True}])

        self.catalog.refresh_from_db()
        self.assertEqual(self.catalog.modified, modified)

    def test_waits_for_a_load_of_the_catalog_in_progress(self):
        # A load holds FOR NO KEY UPDATE on the catalog row and may delete
        # versions; availability writes must queue behind it.
        with CaptureQueriesContext(connection) as queries:
            self.set_availability([{"module": "Python/3.12", "installed": True}])

        catalog_table = models.SoftwareCatalog._meta.db_table
        self.assertTrue(
            any(
                catalog_table in query["sql"] and "FOR NO KEY UPDATE" in query["sql"]
                for query in queries
            )
        )

    def test_tracking_is_checked_under_the_lock(self):
        with mock.patch.object(
            models.OfferingSoftwareCatalog.objects,
            "get",
            return_value=self.link,
        ):
            # The view's lookup sees tracking on; the link is then switched off.
            models.OfferingSoftwareCatalog.objects.filter(pk=self.link.pk).update(
                tracks_installation=False
            )
            response = self.set_availability(
                [{"module": "Python/3.12", "installed": True}]
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.link.availability.exists())

    def test_lock_order_matches_the_load_of_a_pushed_catalog(self):
        # The load locks the catalog, then the link; the reverse would deadlock.
        with CaptureQueriesContext(connection) as queries:
            self.set_availability([{"module": "Python/3.12", "installed": True}])

        catalog_table = models.SoftwareCatalog._meta.db_table
        link_table = models.OfferingSoftwareCatalog._meta.db_table
        locks = [
            table
            for query in queries
            if "FOR " in query["sql"] and "UPDATE" in query["sql"]
            for table in (catalog_table, link_table)
            if f'FROM "{table}"' in query["sql"]
        ]
        self.assertEqual(locks, [catalog_table, link_table])

    def test_tracking_is_switched_on_in_the_same_call(self):
        self.link.tracks_installation = False
        self.link.save()

        response = self.set_availability(
            [{"module": "Python/3.12", "installed": True}], tracks_installation=True
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.link.refresh_from_db()
        self.assertTrue(self.link.tracks_installation)
        self.assertEqual(self.installed_versions(), {self.python.id})

    def test_failed_call_does_not_switch_tracking_on(self):
        self.link.tracks_installation = False
        self.link.save()

        with mock.patch.object(
            availability, "record_installed", side_effect=RuntimeError
        ):
            with self.assertRaises(RuntimeError):
                self.set_availability(
                    [{"module": "Python/3.12", "installed": True}],
                    tracks_installation=True,
                )

        self.link.refresh_from_db()
        self.assertFalse(self.link.tracks_installation)

    def test_link_moved_to_another_catalog_during_the_call_is_a_conflict(self):
        other = factories.SoftwareCatalogFactory(name="EESSI", version="2025.06")
        original_get = models.SoftwareCatalog.objects.select_for_update

        def move_link_then_lock(*args, **kwargs):
            models.OfferingSoftwareCatalog.objects.filter(pk=self.link.pk).update(
                catalog=other
            )
            return original_get(*args, **kwargs)

        with mock.patch.object(
            models.SoftwareCatalog.objects,
            "select_for_update",
            side_effect=move_link_then_lock,
        ):
            response = self.set_availability(
                [{"module": "Python/3.12", "installed": True}]
            )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.data["detail"], "Software catalog association changed, retry."
        )
        self.assertFalse(self.link.availability.exists())

    def test_link_removed_during_the_call_is_not_found(self):
        with mock.patch.object(
            availability,
            "set_availability",
            side_effect=models.OfferingSoftwareCatalog.DoesNotExist,
        ):
            response = self.set_availability(
                [{"module": "Python/3.12", "installed": True}]
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_catalog_deleted_during_the_call_is_a_removed_link(self):
        # The catalog row is gone by the time it is locked; its links with it.
        with mock.patch.object(
            models.SoftwareCatalog.objects,
            "select_for_update",
            return_value=models.SoftwareCatalog.objects.none(),
        ):
            with self.assertRaises(models.OfferingSoftwareCatalog.DoesNotExist):
                availability.set_availability(
                    self.link, [{"module": "Python/3.12", "installed": True}]
                )

    def test_link_that_does_not_track_installation_is_rejected(self):
        self.link.tracks_installation = False
        self.link.save()

        response = self.set_availability([{"module": "Python/3.12", "installed": True}])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.link.availability.exists())

    def test_link_of_another_offering_is_not_found(self):
        other_link = factories.OfferingSoftwareCatalogFactory(
            catalog=self.catalog, tracks_installation=True
        )

        response = self.set_availability(
            [{"module": "Python/3.12", "installed": True}], link=other_link
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            response.data["detail"], "Software catalog association not found."
        )
        self.assertFalse(other_link.availability.exists())

    def test_owner_of_another_organization_who_sees_the_offering_is_forbidden(self):
        other = fixtures.ProjectFixture()
        self.offering.project = self.fixture.project
        self.offering.save()
        self.fixture.project.add_user(other.owner, ProjectRole.ADMIN)

        response = self.set_availability(
            [{"module": "Python/3.12", "installed": True}], user=other.owner
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.link.availability.exists())

    @override_config(PAT_ENABLED=True)
    def test_token_with_the_push_permission_alone_records_installation(self):
        agent = structure_factories.UserFactory(can_use_personal_access_tokens=True)
        self.offering.add_user(agent, OfferingRole.MANAGER)
        OfferingRole.MANAGER.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        url = factories.OfferingFactory.get_url(
            self.offering, "set_software_availability"
        )
        push_scope = PermissionEnum.PUSH_SOFTWARE_CATALOG.value
        other_scope = PermissionEnum.PAUSE_OFFERING.value

        for scopes, allowed in (([other_scope], False), ([push_scope], True)):
            self.client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {create_pat(agent, scopes)}"
            )
            response = self.client.post(
                url,
                {
                    "offering_catalog_uuid": self.link.uuid.hex,
                    "items": [{"module": "Python/3.12", "installed": True}],
                },
                format="json",
            )
            self.assertEqual(
                response.status_code,
                status.HTTP_200_OK if allowed else status.HTTP_403_FORBIDDEN,
                (scopes, response.data),
            )
        self.assertEqual(self.installed_versions(), {self.python.id})

    def test_tracking_switched_back_on_starts_from_nothing_installed(self):
        self.set_availability([{"module": "GROMACS/2023.3", "installed": True}])
        self.client.patch(
            factories.OfferingFactory.get_url(self.offering, "update_software_catalog"),
            {"offering_catalog_uuid": self.link.uuid.hex, "tracks_installation": False},
            format="json",
        )

        response = self.set_availability(
            [{"module": "Python/3.12", "installed": True}], tracks_installation=True
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.installed_versions(), {self.python.id})

    def test_invalid_items_are_rejected(self):
        for item in (
            {"installed": True},
            {"package": "Python", "installed": True},
            {"module": "Python", "installed": True},
            {"module": "Python/3.12", "package": "Python", "installed": True},
            {"module": "Python/3.12"},
        ):
            response = self.set_availability([item])
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, (item, response.data)
            )
        self.assertFalse(self.link.availability.exists())

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_ENTRIES=1)
    def test_items_above_the_limit_are_rejected(self):
        response = self.set_availability(
            [
                {"module": "Python/3.12", "installed": True},
                {"module": "GROMACS/2023.3", "installed": True},
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("items", response.data)


class InstalledFieldAndFilterTest(SoftwareAvailabilityTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.set_availability(
            [
                {"module": "GROMACS/2024.1-foss-2023b", "installed": True},
                {"module": "GROMACS/2024.1-gfbf-2023b", "installed": False},
            ]
        )
        # A second catalog linked without installation tracking.
        self.untracked = factories.SoftwareCatalogFactory(name="Spack")
        spack_package = factories.SoftwarePackageFactory(
            catalog=self.untracked, name="hdf5"
        )
        self.hdf5 = factories.SoftwareVersionFactory(
            package=spack_package, version="1.14"
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.untracked
        )
        self.client.force_authenticate(self.fixture.user)

    def list_versions(self, **params):
        response = self.client.get(
            factories.SoftwareVersionFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex, "page_size": 100, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {version["uuid"]: version["installed"] for version in response.data}

    def test_not_installed_filter_returns_exactly_the_not_installed_versions(self):
        self.assertEqual(
            self.list_versions(installed=False),
            {
                self.gromacs_gfbf.uuid.hex: False,
                self.gromacs_old.uuid.hex: False,
                self.python.uuid.hex: False,
            },
        )

    def test_installed_filter_returns_the_installed_versions(self):
        self.assertEqual(
            self.list_versions(installed=True), {self.gromacs_foss.uuid.hex: True}
        )

    def test_installed_is_null_when_the_link_does_not_track_installation(self):
        versions = self.list_versions()

        self.assertIsNone(versions[self.hdf5.uuid.hex])
        self.assertIsNone(versions[self.numpy.uuid.hex])
        self.assertTrue(versions[self.gromacs_foss.uuid.hex])
        self.assertFalse(versions[self.python.uuid.hex])

    def test_installed_is_null_without_offering_uuid(self):
        response = self.client.get(
            factories.SoftwareVersionFactory.get_url(self.gromacs_foss)
        )

        self.assertIsNone(response.data["installed"])

    def test_retrieve_with_offering_uuid_carries_installed(self):
        response = self.client.get(
            factories.SoftwareVersionFactory.get_url(self.gromacs_foss),
            {"offering_uuid": self.offering.uuid.hex},
        )

        self.assertTrue(response.data["installed"])

    def test_installation_state_belongs_to_the_offering(self):
        other_offering = factories.OfferingFactory(customer=self.fixture.customer)
        factories.OfferingSoftwareCatalogFactory(
            offering=other_offering, catalog=self.catalog, tracks_installation=True
        )

        response = self.client.get(
            factories.SoftwareVersionFactory.get_list_url(),
            {"offering_uuid": other_offering.uuid.hex, "installed": True},
        )

        self.assertEqual(response.data, [])

    def _move_link_to_another_catalog(self):
        # Written directly: the API also drops the rows (tested below), which
        # would hide whether reads ignore rows of another catalog.
        models.OfferingSoftwareCatalog.objects.filter(pk=self.link.pk).update(
            catalog=factories.SoftwareCatalogFactory(name="EESSI", version="2025.06")
        )
        return factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog, tracks_installation=True
        )

    def test_rows_of_a_link_moved_to_another_catalog_are_not_read(self):
        self._move_link_to_another_catalog()

        self.assertFalse(self.list_versions()[self.gromacs_foss.uuid.hex])
        self.assertIn(self.gromacs_foss.uuid.hex, self.list_versions(installed=False))
        self.assertEqual(self.list_versions(installed=True), {})
        packages = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex, "installed": True},
        )
        self.assertEqual(packages.data, [])

    def test_moving_a_link_to_another_catalog_drops_its_installation_state(self):
        other = factories.SoftwareCatalogFactory(name="EESSI", version="2025.06")
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            factories.OfferingFactory.get_url(self.offering, "update_software_catalog"),
            {"offering_catalog_uuid": self.link.uuid.hex, "catalog": other.uuid.hex},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.link.availability.exists())

    def test_updating_a_link_without_moving_it_keeps_its_installation_state(self):
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            factories.OfferingFactory.get_url(self.offering, "update_software_catalog"),
            {
                "offering_catalog_uuid": self.link.uuid.hex,
                "catalog": self.catalog.uuid.hex,
                "enabled_cpu_family": ["x86_64"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.link.availability.count(), 2)

    def test_installed_filter_requires_offering_uuid(self):
        response = self.client.get(
            factories.SoftwareVersionFactory.get_list_url(), {"installed": True}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_packages_carry_installed_and_their_versions_do_too(self):
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex},
        )

        packages = {package["name"]: package for package in response.data}
        self.assertTrue(packages["GROMACS"]["installed"])
        self.assertFalse(packages["Python"]["installed"])
        self.assertIsNone(packages["hdf5"]["installed"])
        self.assertIsNone(packages["numpy"]["installed"])
        self.assertEqual(
            {
                version["module_version"]: version["installed"]
                for version in packages["GROMACS"]["versions"]
            },
            {"2024.1-foss-2023b": True, "2024.1-gfbf-2023b": False, "": False},
        )

    def test_package_installed_filter(self):
        url = factories.SoftwarePackageFactory.get_list_url()
        params = {"offering_uuid": self.offering.uuid.hex}

        installed = self.client.get(url, {**params, "installed": True})
        not_installed = self.client.get(url, {**params, "installed": False})

        self.assertEqual([p["name"] for p in installed.data], ["GROMACS"])
        self.assertEqual([p["name"] for p in not_installed.data], ["Python"])

    def test_package_list_query_count_does_not_grow_with_packages(self):
        url = factories.SoftwarePackageFactory.get_list_url()
        params = {"offering_uuid": self.offering.uuid.hex, "page_size": 100}
        self.client.get(url, params)  # warm up per-process caches

        with CaptureQueriesContext(connection) as before:
            self.client.get(url, params)
        for n in range(10):
            package = factories.SoftwarePackageFactory(
                catalog=self.catalog, name=f"extra-{n}"
            )
            factories.SoftwareTargetFactory(
                version=factories.SoftwareVersionFactory(package=package)
            )
        with CaptureQueriesContext(connection) as after:
            response = self.client.get(url, params)

        self.assertEqual(len(response.data), 14)
        self.assertEqual(len(after), len(before))


class InstallationStateOfAHiddenOfferingTest(
    SoftwareAvailabilityTestMixin, test.APITestCase
):
    """offering_uuid of an offering the caller cannot see reads as an unknown one.

    The catalog is upstream (EESSI), so anyone may read it; only the private
    offering's installation state, and which catalogs it links, are hidden.
    """

    def setUp(self):
        super().setUp()
        self.set_availability(
            [{"module": "GROMACS/2024.1-foss-2023b", "installed": True}]
        )
        self.offering.shared = False
        self.offering.save(update_fields=["shared"])
        self.outsider = structure_factories.UserFactory()

    def get(self, url, user, offering_uuid=None, **params):
        self.client.force_authenticate(user)
        offering_uuid = offering_uuid or self.offering.uuid.hex
        response = self.client.get(url, {"offering_uuid": offering_uuid, **params})
        return response.status_code, response.data

    def assert_reads_as_unknown_offering(self, url, user, **params):
        unknown = self.get(url, user, offering_uuid=uuid.uuid4().hex, **params)
        self.assertEqual(self.get(url, user, **params), unknown)
        self.assertEqual(unknown, (status.HTTP_200_OK, []))

    def test_an_outsider_reads_no_installation_state_of_a_private_offering(self):
        for factory in (
            factories.SoftwarePackageFactory,
            factories.SoftwareVersionFactory,
        ):
            for installed in (True, False):
                with self.subTest(factory=factory.__name__, installed=installed):
                    self.assert_reads_as_unknown_offering(
                        factory.get_list_url(), self.outsider, installed=installed
                    )

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
    def test_an_anonymous_visitor_reads_no_installation_state_either(self):
        self.assert_reads_as_unknown_offering(
            factories.SoftwareVersionFactory.get_list_url(), None, installed=True
        )

    def test_an_outsider_does_not_learn_which_catalogs_the_offering_links(self):
        for factory in (
            factories.SoftwarePackageFactory,
            factories.SoftwareVersionFactory,
            factories.SoftwareTargetFactory,
        ):
            with self.subTest(factory=factory.__name__):
                self.assert_reads_as_unknown_offering(
                    factory.get_list_url(), self.outsider
                )

    def test_an_outsider_retrieving_a_version_of_the_offering_gets_not_found(self):
        url = factories.SoftwareVersionFactory.get_url(self.gromacs_foss)

        hidden_status, _ = self.get(url, self.outsider)
        unknown_status, _ = self.get(url, self.outsider, offering_uuid=uuid.uuid4().hex)

        self.assertEqual(hidden_status, status.HTTP_404_NOT_FOUND)
        self.assertEqual(unknown_status, status.HTTP_404_NOT_FOUND)

    def test_the_offering_manager_still_reads_its_installation_state(self):
        status_code, data = self.get(
            factories.SoftwareVersionFactory.get_list_url(),
            self.fixture.owner,
            installed=True,
        )

        self.assertEqual(status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(row["uuid"], row["installed"]) for row in data],
            [(self.gromacs_foss.uuid.hex, True)],
        )

    def requested_offering_uuid(self, user):
        request: Any = test.APIRequestFactory().get(
            "/", {"offering_uuid": self.offering.uuid.hex}
        )
        request.user = user
        request.query_params = request.GET
        return serializers.get_requested_offering_uuid(request)

    def test_the_installed_field_is_null_for_a_hidden_offering(self):
        self.assertIsNone(self.requested_offering_uuid(self.outsider))
        self.assertEqual(
            self.requested_offering_uuid(self.fixture.owner), self.offering.uuid.hex
        )


class CpuFilterOfUnknownArchitectureTest(test.APITestCase):
    """Versions without CPU targets, as a site agent pushes from its module tree."""

    def setUp(self):
        self.catalog = factories.SoftwareCatalogFactory(pushed=True)
        self.lmod = factories.SoftwarePackageFactory(catalog=self.catalog, name="jq")
        self.lmod_version = factories.SoftwareVersionFactory(package=self.lmod)
        self.arm = factories.SoftwarePackageFactory(catalog=self.catalog, name="arm")
        self.arm_version = factories.SoftwareVersionFactory(package=self.arm)
        factories.SoftwareTargetFactory(
            version=self.arm_version,
            target_type="cpu_architecture",
            target_name="aarch64",
            target_subtype="neoverse_v1",
        )
        self.family = factories.SoftwarePackageFactory(catalog=self.catalog, name="fam")
        self.family_version = factories.SoftwareVersionFactory(package=self.family)
        factories.SoftwareTargetFactory(
            version=self.family_version,
            target_type="cpu_architecture",
            target_name="x86_64",
            target_subtype="",
        )
        # Spack writes no CPU targets, only build details.
        self.spack = factories.SoftwareCatalogFactory(name="Spack", pushed=False)
        spack_package = factories.SoftwarePackageFactory(
            catalog=self.spack, name="hdf5"
        )
        self.spack_version = factories.SoftwareVersionFactory(package=spack_package)
        factories.SoftwareTargetFactory(
            version=self.spack_version,
            target_type="build_variant",
            target_name="+mpi",
            target_subtype="",
        )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def names(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return sorted(
            item.get("name") or item["package_name"] for item in response.data
        )

    def test_packages_of_unknown_architecture_match_every_cpu_family(self):
        url = factories.SoftwarePackageFactory.get_list_url()
        self.assertEqual(self.names(url, cpu_family="x86_64"), ["fam", "jq"])
        self.assertEqual(self.names(url, cpu_family="aarch64"), ["arm", "jq"])

    def test_target_without_microarchitecture_matches_every_microarchitecture(self):
        url = factories.SoftwarePackageFactory.get_list_url()
        self.assertEqual(
            self.names(url, cpu_microarchitecture="amd/zen3"), ["fam", "jq"]
        )

    def test_cpu_family_keeps_a_target_without_microarchitecture_to_its_family(self):
        url = factories.SoftwarePackageFactory.get_list_url()
        self.assertEqual(
            self.names(url, cpu_family="aarch64", cpu_microarchitecture="neoverse_v1"),
            ["arm", "jq"],
        )

    def test_versions_of_unknown_architecture_match_every_cpu_family(self):
        url = factories.SoftwareVersionFactory.get_list_url()
        self.assertEqual(
            sorted(
                version["uuid"]
                for version in self.client.get(url, {"cpu_family": "x86_64"}).data
            ),
            sorted([self.lmod_version.uuid.hex, self.family_version.uuid.hex]),
        )

    def test_upstream_versions_without_cpu_targets_match_no_cpu_filter(self):
        packages = factories.SoftwarePackageFactory.get_list_url()
        versions = factories.SoftwareVersionFactory.get_list_url()
        for params in (
            {"cpu_family": "aarch64"},
            {"cpu_microarchitecture": "neoverse_v1"},
        ):
            with self.subTest(**params):
                self.assertNotIn("hdf5", self.names(packages, **params))
                self.assertNotIn(
                    self.spack_version.uuid.hex,
                    [v["uuid"] for v in self.client.get(versions, params).data],
                )
        self.assertIn("hdf5", self.names(packages))


class PushedCatalogOwnershipTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.publisher = make_publisher(self.offering)
        self.other_offering = factories.OfferingFactory()
        self.other_publisher = make_publisher(self.other_offering)

    def push_for(self, offering, user, **kwargs):
        return self.push_catalog(
            make_payload(offering_uuid=offering.uuid.hex, **kwargs), user=user
        )

    def test_the_first_push_makes_the_offering_organization_the_owner(self):
        response = self.push_for(self.offering, self.publisher)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(self.pushed_catalog().owner, self.fixture.customer)

    def test_a_staff_push_names_the_owner_by_its_offering_too(self):
        self.push_for(self.offering, self.fixture.staff)

        self.assertEqual(self.pushed_catalog().owner, self.fixture.customer)

    def test_a_staff_push_without_an_offering_leaves_the_catalog_unowned(self):
        self.push_catalog(make_payload())

        self.assertIsNone(self.pushed_catalog().owner)

    def test_another_organization_pushing_the_same_name_gets_its_own_catalog(self):
        self.push_for(self.offering, self.publisher)
        catalog = self.pushed_catalog()

        response = self.push_for(
            self.other_offering, self.other_publisher, description="Theirs"
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        theirs = models.SoftwareCatalog.objects.get(uuid=response.data["catalog_uuid"])
        self.assertNotEqual(theirs, catalog)
        self.assertEqual(theirs.owner, self.other_offering.customer)
        self.assertEqual(theirs.description, "Theirs")
        catalog.refresh_from_db()
        self.assertEqual(catalog.owner, self.fixture.customer)
        self.assertEqual(catalog.description, "Modules installed on the cluster")
        self.assertEqual(
            list(catalog.offerings.values_list("offering_id", flat=True)),
            [self.offering.id],
        )

    def test_another_offering_of_the_owner_pushes_to_its_catalog(self):
        self.push_for(self.offering, self.publisher)
        second = factories.OfferingFactory(customer=self.fixture.customer)
        second.add_user(self.publisher, OfferingRole.MANAGER)

        response = self.push_for(second, self.publisher, description="Second")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        catalog = self.pushed_catalog()
        self.assertEqual(catalog.description, "Second")
        self.assertEqual(
            set(catalog.offerings.values_list("offering_id", flat=True)),
            {self.offering.id, second.id},
        )

    def test_a_push_for_an_offering_does_not_reach_the_unowned_catalog(self):
        self.push_catalog(make_payload(description="Staff's"))
        unowned = self.pushed_catalog()

        response = self.push_for(self.offering, self.publisher)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        owned = models.SoftwareCatalog.objects.get(uuid=response.data["catalog_uuid"])
        self.assertEqual(owned.owner, self.fixture.customer)
        unowned.refresh_from_db()
        self.assertIsNone(unowned.owner)
        self.assertEqual(unowned.description, "Staff's")
        self.assertFalse(unowned.offerings.exists())

    def test_a_staff_push_writes_into_the_catalog_of_its_offerings_organization(
        self,
    ):
        self.push_for(self.offering, self.publisher)
        self.push_for(self.other_offering, self.other_publisher)

        response = self.push_for(
            self.offering, self.fixture.staff, description="Refreshed by staff"
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        catalogs = models.SoftwareCatalog.objects.filter(name="Cluster software")
        self.assertEqual(
            catalogs.get(owner=self.fixture.customer).description,
            "Refreshed by staff",
        )
        self.assertEqual(
            catalogs.get(owner=self.other_offering.customer).description,
            "Modules installed on the cluster",
        )

    def test_a_staff_push_without_an_offering_reaches_only_the_unowned_catalog(self):
        self.push_for(self.offering, self.publisher)

        response = self.push_catalog(make_payload(description="Unowned"))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        catalogs = models.SoftwareCatalog.objects.filter(name="Cluster software")
        self.assertEqual(catalogs.get(owner=None).description, "Unowned")
        self.assertEqual(
            catalogs.get(owner=self.fixture.customer).description,
            "Modules installed on the cluster",
        )

    def test_the_name_of_an_upstream_catalog_is_refused_to_an_organization(self):
        upstream = factories.SoftwareCatalogFactory(
            name="Cluster software", version="2026.10", catalog_type="binary_runtime"
        )

        response = self.push_for(self.offering, self.publisher)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)
        self.assertEqual(
            list(models.SoftwareCatalog.objects.filter(name="Cluster software")),
            [upstream],
        )

    def test_deleting_the_organization_deletes_its_catalogs(self):
        self.push_for(self.other_offering, self.other_publisher)
        catalog = models.SoftwareCatalog.objects.get(owner=self.other_offering.customer)
        # An unowned catalog of the same name stays, and does not collide.
        self.push_catalog(make_payload())

        present(self.other_offering.customer).delete()

        self.assertFalse(models.SoftwareCatalog.objects.filter(pk=catalog.pk).exists())
        self.assertTrue(
            models.SoftwareCatalog.objects.filter(
                name="Cluster software", owner=None
            ).exists()
        )


class PushedCatalogLimitTest(SoftwareCatalogPushTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.publisher = make_publisher(self.offering)

    def push_named(self, version, user=None):
        return self.push_catalog(
            make_payload(offering_uuid=self.offering.uuid.hex, version=version),
            user=user or self.publisher,
        )

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_CATALOGS=2)
    def test_a_push_creating_one_catalog_too_many_is_refused(self):
        for version in ("1", "2"):
            response = self.push_named(version)
            self.assertEqual(
                response.status_code, status.HTTP_202_ACCEPTED, response.data
            )

        response = self.push_named("3")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("2 pushed catalogs", str(response.data["name"]))
        self.assertFalse(
            models.SoftwareCatalog.objects.filter(
                name="Cluster software", version="3"
            ).exists()
        )

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_CATALOGS=2)
    def test_pushes_into_existing_catalogs_go_on_at_the_limit(self):
        self.push_named("1")
        self.push_named("2")

        response = self.push_named("2")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_CATALOGS=2)
    def test_the_limit_counts_the_organizations_catalogs_across_offerings(self):
        self.push_named("1")
        second = factories.OfferingFactory(customer=self.fixture.customer)
        second.add_user(self.publisher, OfferingRole.MANAGER)
        self.push_catalog(
            make_payload(offering_uuid=second.uuid.hex, version="2"),
            user=self.publisher,
        )

        response = self.push_named("3")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_CATALOGS=1)
    def test_staff_pushes_are_not_limited(self):
        self.push_named("1")

        response = self.push_named("2", user=self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

    @override_config(SOFTWARE_CATALOG_PUSH_MAX_CATALOGS=0)
    def test_zero_means_no_limit(self):
        for version in ("1", "2", "3"):
            response = self.push_named(version)
            self.assertEqual(
                response.status_code, status.HTTP_202_ACCEPTED, response.data
            )


class DeletingPushedCatalogTest(test.APITestCase):
    def setUp(self):
        # As permissions.yaml ships it.
        for role in (
            CustomerRole.OWNER,
            ServiceProviderRole.MANAGER,
            OfferingRole.MANAGER,
        ):
            role.add_permission(PermissionEnum.PUSH_SOFTWARE_CATALOG)
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.catalog = factories.SoftwareCatalogFactory(
            pushed=True, owner=self.fixture.customer
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )

    def delete(self, catalog, user):
        self.client.force_authenticate(user)
        return self.client.delete(factories.SoftwareCatalogFactory.get_url(catalog))

    def test_the_owning_organization_deletes_its_catalog_and_links(self):
        response = self.delete(self.catalog, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.SoftwareCatalog.objects.filter(pk=self.catalog.pk).exists()
        )
        self.assertFalse(
            models.OfferingSoftwareCatalog.objects.filter(
                offering=self.offering
            ).exists()
        )

    def test_the_delete_locks_the_catalog_first(self):
        # Before the rows it deletes with it, which a load of the catalog
        # holds and deletes too.
        with CaptureQueriesContext(connection) as queries:
            response = self.delete(self.catalog, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        first_write = next(
            query["sql"]
            for query in queries
            if '"marketplace_' in query["sql"]
            and (" FOR UPDATE" in query["sql"] or query["sql"].startswith("DELETE"))
        )
        self.assertIn(f'FROM "{models.SoftwareCatalog._meta.db_table}"', first_write)
        self.assertIn(" FOR UPDATE", first_write)

    def test_a_service_provider_manager_deletes_it(self):
        manager = structure_factories.UserFactory()
        service_provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        service_provider.add_user(manager, ServiceProviderRole.MANAGER)

        response = self.delete(self.catalog, manager)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_an_offering_manager_alone_cannot_delete_it(self):
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)

        response = self.delete(self.catalog, manager)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_organization_cannot_delete_it(self):
        other = fixtures.ProjectFixture()

        response = self.delete(self.catalog, other.owner)

        # It sees the catalog through the public offering, but may not delete it.
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.SoftwareCatalog.objects.filter(pk=self.catalog.pk).exists()
        )

    def test_upstream_and_unowned_catalogs_stay_staff_only(self):
        for catalog in (
            factories.SoftwareCatalogFactory(name="EESSI"),
            factories.SoftwareCatalogFactory(pushed=True),
        ):
            factories.OfferingSoftwareCatalogFactory(
                offering=self.offering, catalog=catalog
            )
            response = self.delete(catalog, self.fixture.owner)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

            response = self.delete(catalog, self.fixture.staff)
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class LinkingPushedCatalogTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.own = factories.SoftwareCatalogFactory(
            pushed=True, owner=self.fixture.customer
        )
        self.foreign = factories.SoftwareCatalogFactory(
            pushed=True, owner=structure_factories.CustomerFactory()
        )
        self.unowned = factories.SoftwareCatalogFactory(pushed=True)
        self.upstream = factories.SoftwareCatalogFactory(name="EESSI")

    def add(self, catalog, user):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.OfferingFactory.get_url(self.offering, "add_software_catalog"),
            {"catalog": catalog.uuid.hex},
            format="json",
        )

    def test_an_organization_links_upstream_catalogs_and_its_own_pushed_ones(self):
        for catalog in (self.upstream, self.own):
            response = self.add(catalog, self.fixture.owner)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )

    def test_a_hidden_pushed_catalog_is_answered_like_an_unknown_uuid(self):
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(self.offering, "add_software_catalog")

        def errors(catalog_uuid, **extra):
            response = self.client.post(
                url, {"catalog": catalog_uuid, **extra}, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            return json.loads(
                json.dumps(response.data).replace(catalog_uuid, "<catalog>")
            )

        unknown_uuid = uuid.uuid4().hex
        for catalog in (self.foreign, self.unowned):
            self.assertEqual(
                errors(catalog.uuid.hex), errors(unknown_uuid), catalog.name
            )
            # Also next to another field's error.
            bogus_partition = {"partition": uuid.uuid4().hex}
            self.assertEqual(
                errors(catalog.uuid.hex, **bogus_partition),
                errors(unknown_uuid, **bogus_partition),
            )
        self.assertFalse(cast(Any, self.offering).software_catalogs.exists())

    def test_a_visible_pushed_catalog_of_another_organization_is_refused(self):
        # Linked to a public offering, so the organization's owner sees it.
        public_offering = factories.OfferingFactory(
            customer=self.foreign.owner,
            state=models.Offering.States.ACTIVE,
            shared=True,
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=public_offering, catalog=self.foreign
        )

        response = self.add(self.foreign, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another organization", str(response.data["catalog"]))
        self.assertFalse(cast(Any, self.offering).software_catalogs.exists())

    def test_staff_links_any_pushed_catalog(self):
        for catalog in (self.foreign, self.unowned):
            response = self.add(catalog, self.fixture.staff)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )

    def test_a_link_cannot_be_moved_to_a_pushed_catalog_of_another_organization(
        self,
    ):
        link = models.OfferingSoftwareCatalog.objects.create(
            offering=self.offering, catalog=self.upstream
        )
        self.client.force_authenticate(self.fixture.owner)
        url = factories.OfferingFactory.get_url(
            self.offering, "update_software_catalog"
        )

        response = self.client.patch(
            url,
            {"offering_catalog_uuid": link.uuid.hex, "catalog": self.foreign.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        unknown_uuid = uuid.uuid4().hex
        unknown = self.client.patch(
            url,
            {"offering_catalog_uuid": link.uuid.hex, "catalog": unknown_uuid},
            format="json",
        )
        # The foreign catalog is hidden: refused as an unknown uuid is.
        self.assertEqual(
            str(response.data["catalog"][0]),
            str(unknown.data["catalog"][0]).replace(
                unknown_uuid, self.foreign.uuid.hex
            ),
        )
        link.refresh_from_db()
        self.assertEqual(link.catalog, self.upstream)

        response = self.client.patch(
            url,
            {"offering_catalog_uuid": link.uuid.hex, "catalog": self.own.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_link_removed_during_an_update_is_not_found(self):
        link = models.OfferingSoftwareCatalog.objects.create(
            offering=self.offering, catalog=self.upstream
        )
        original = serializers.OfferingSoftwareCatalogUpdateSerializer.validate

        def remove_then_validate(serializer, attrs):
            models.OfferingSoftwareCatalog.objects.filter(pk=link.pk).delete()
            return original(serializer, attrs)

        self.client.force_authenticate(self.fixture.owner)
        with mock.patch.object(
            serializers.OfferingSoftwareCatalogUpdateSerializer,
            "validate",
            remove_then_validate,
        ):
            response = self.client.patch(
                factories.OfferingFactory.get_url(
                    self.offering, "update_software_catalog"
                ),
                {"offering_catalog_uuid": link.uuid.hex, "tracks_installation": True},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            response.data["detail"], "Software catalog association not found."
        )

    def test_a_staff_made_link_can_be_edited_without_changing_its_catalog(self):
        link = models.OfferingSoftwareCatalog.objects.create(
            offering=self.offering, catalog=self.foreign
        )
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            factories.OfferingFactory.get_url(self.offering, "update_software_catalog"),
            {"offering_catalog_uuid": link.uuid.hex, "catalog": self.foreign.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class PushedCatalogVisibilityTest(test.APITestCase):
    """A pushed catalog is shown where its offerings are."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.private_offering = factories.OfferingFactory(
            customer=self.fixture.customer, shared=False
        )
        self.public_offering = factories.OfferingFactory(shared=True)

        self.upstream = self.make_catalog("EESSI", pushed=False)
        self.private = self.make_catalog("Private cluster", owner=self.fixture.customer)
        self.public = self.make_catalog(
            "Public cluster", owner=self.public_offering.customer
        )
        self.unlinked = self.make_catalog("Unlinked", owner=self.fixture.customer)
        models.OfferingSoftwareCatalog.objects.create(
            offering=self.private_offering, catalog=self.private
        )
        models.OfferingSoftwareCatalog.objects.create(
            offering=self.public_offering, catalog=self.public
        )
        self.outsider = structure_factories.UserFactory()

    def make_catalog(self, name, pushed=True, owner=None):
        catalog = factories.SoftwareCatalogFactory(
            name=name, pushed=pushed, owner=owner
        )
        version = factories.SoftwareVersionFactory(
            package=factories.SoftwarePackageFactory(catalog=catalog, name=name)
        )
        factories.SoftwareTargetFactory(version=version, location=name)
        return catalog

    def visible(self, user):
        """The catalog names each software endpoint shows ``user``.

        Each catalog's package is named after it, and its target located at it.
        """
        if user is None:
            self.client.force_authenticate(None)
        else:
            self.client.force_authenticate(user)
        lists = (
            (factories.SoftwareCatalogFactory.get_list_url(), "name"),
            (factories.SoftwarePackageFactory.get_list_url(), "name"),
            (factories.SoftwareVersionFactory.get_list_url(), "package_name"),
            (factories.SoftwareTargetFactory.get_list_url(), "location"),
        )
        shown = []
        for url, field in lists:
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK, url)
            shown.append(sorted({row[field] for row in response.data}))
        return shown

    def assert_sees(self, user, names):
        expected = sorted(names)
        self.assertEqual(self.visible(user), [expected] * 4)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
    def test_anonymous_visitors_see_upstream_catalogs_and_those_of_public_offerings(
        self,
    ):
        self.assert_sees(None, ["EESSI", "Public cluster"])

    def test_an_outsider_sees_upstream_catalogs_and_those_of_public_offerings(self):
        self.assert_sees(self.outsider, ["EESSI", "Public cluster"])

    def test_the_owning_organization_sees_its_private_and_unlinked_catalogs(self):
        self.assert_sees(
            self.fixture.owner,
            ["EESSI", "Private cluster", "Public cluster", "Unlinked"],
        )

    def test_staff_and_support_see_every_catalog(self):
        everything = ["EESSI", "Private cluster", "Public cluster", "Unlinked"]
        self.assert_sees(self.fixture.staff, everything)
        self.assert_sees(structure_factories.UserFactory(is_support=True), everything)

    @override_config(RESTRICTED_OFFERING_VISIBILITY_MODE="hide_inaccessible")
    def test_an_offering_restricted_to_an_organization_group_shows_its_catalog_to_it(
        self,
    ):
        group = structure_factories.OrganizationGroupFactory()
        offering = factories.OfferingFactory(shared=True)
        factories.PlanFactory(offering=offering).organization_groups.add(group)
        self.make_catalog("Group cluster", owner=offering.customer)
        models.OfferingSoftwareCatalog.objects.create(
            offering=offering,
            catalog=models.SoftwareCatalog.objects.get(name="Group cluster"),
        )
        member_customer = structure_factories.CustomerFactory()
        member_customer.organization_groups.add(group)
        member = structure_factories.UserFactory()
        member_customer.add_user(member, CustomerRole.OWNER)
        # The public offering has no plan, so this mode hides it from both.
        self.public_offering.delete()

        self.assertEqual(self.visible(member)[0], ["EESSI", "Group cluster"])
        self.assertEqual(self.visible(self.outsider)[0], ["EESSI"])

    def test_an_offering_manager_sees_the_catalog_of_a_private_offering(self):
        # A site agent's account is usually this: it reaches the catalog only
        # through the offering it manages.
        manager = structure_factories.UserFactory()
        self.private_offering.add_user(manager, OfferingRole.MANAGER)

        self.assert_sees(manager, ["EESSI", "Private cluster", "Public cluster"])

    def test_a_service_provider_manager_sees_its_organizations_unlinked_catalog(
        self,
    ):
        service_provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        manager = structure_factories.UserFactory()
        service_provider.add_user(manager, ServiceProviderRole.MANAGER)

        self.assert_sees(
            manager, ["EESSI", "Private cluster", "Public cluster", "Unlinked"]
        )

    def test_package_facets_count_only_visible_catalogs(self):
        def catalog_names(user):
            self.client.force_authenticate(user)
            response = self.client.get(
                factories.SoftwarePackageFactory.get_list_url("facets")
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            facet = next(f for f in response.data if f["name"] == "catalog_name")
            return sorted(value["value"] for value in facet["values"])

        self.assertEqual(catalog_names(self.outsider), ["EESSI", "Public cluster"])
        self.assertEqual(
            catalog_names(self.fixture.owner),
            ["EESSI", "Private cluster", "Public cluster", "Unlinked"],
        )

    def test_a_hidden_catalog_is_not_found_by_uuid(self):
        self.client.force_authenticate(self.outsider)
        for url in (
            factories.SoftwareCatalogFactory.get_url(self.private),
            factories.SoftwareCatalogFactory.get_url(self.private, "cpu_targets"),
            factories.SoftwarePackageFactory.get_url(self.private.packages.get()),
            factories.SoftwareVersionFactory.get_url(
                models.SoftwareVersion.objects.get(package__catalog=self.private)
            ),
            factories.SoftwareTargetFactory.get_url(
                models.SoftwareTarget.objects.get(
                    version__package__catalog=self.private
                )
            ),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, url)

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.SoftwareCatalogFactory.get_url(self.private, "cpu_targets")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
    def test_visitors_see_the_software_of_a_public_offering_before_ordering(self):
        self.client.force_authenticate(None)
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(),
            {"offering_uuid": self.public_offering.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["name"] for row in response.data], ["Public cluster"])

    def test_the_software_of_a_private_offering_is_empty_to_an_outsider(self):
        self.client.force_authenticate(self.outsider)
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(),
            {"offering_uuid": self.private_offering.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_catalog_filters_for_the_add_catalog_dropdown(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.SoftwareCatalogFactory.get_list_url()

        def names(**params):
            response = self.client.get(url, params)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return sorted(row["name"] for row in response.data)

        self.assertEqual(names(pushed="false"), ["EESSI"])
        customer_uuid = self.fixture.customer.uuid.hex
        self.assertEqual(
            names(owner_customer_uuid=customer_uuid), ["Private cluster", "Unlinked"]
        )
        self.assertEqual(
            names(linkable_by_customer_uuid=customer_uuid),
            ["EESSI", "Private cluster", "Unlinked"],
        )

    def test_the_owner_is_shown_on_the_catalog(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.SoftwareCatalogFactory.get_url(self.private)
        )
        self.assertEqual(
            str(response.data["owner_uuid"]), self.fixture.customer.uuid.hex
        )
        self.assertEqual(response.data["owner_name"], self.fixture.customer.name)
