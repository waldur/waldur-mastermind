from unittest.mock import patch

from ddt import data, ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models, tasks
from waldur_mastermind.marketplace.software_catalog.loaders.eessi import (
    cpu_targets_for_catalog,
    split_eessi_cpu_arch,
)

from . import factories


class SoftwareCatalogModelTest(test.APITestCase):
    def setUp(self):
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            source_url="https://software.eessi.io/",
            description="European Environment for Scientific Software Installations",
        )

    def test_catalog_str_representation(self):
        self.assertEqual(str(self.catalog), "EESSI 2023.06 (Binary Runtime (EESSI))")

    def test_catalog_has_uuid(self):
        self.assertIsNotNone(self.catalog.uuid)

    def test_catalog_has_timestamps(self):
        self.assertIsNotNone(self.catalog.created)
        self.assertIsNotNone(self.catalog.modified)


class SoftwarePackageModelTest(test.APITestCase):
    def setUp(self):
        self.catalog = factories.SoftwareCatalogFactory()
        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="Python",
            description="Python is a programming language",
            homepage="https://www.python.org/",
        )

    def test_package_str_representation(self):
        expected = f"Python ({self.catalog})"
        self.assertEqual(str(self.package), expected)

    def test_package_belongs_to_catalog(self):
        self.assertEqual(self.package.catalog, self.catalog)

    def test_package_has_uuid(self):
        self.assertIsNotNone(self.package.uuid)


class SoftwareVersionModelTest(test.APITestCase):
    def setUp(self):
        self.catalog = factories.SoftwareCatalogFactory()
        self.package = factories.SoftwarePackageFactory(catalog=self.catalog)
        self.version = factories.SoftwareVersionFactory(
            package=self.package, version="3.9.6"
        )

    def test_version_str_representation(self):
        self.assertEqual(str(self.version), f"{self.package.name} 3.9.6")

    def test_version_belongs_to_package(self):
        self.assertEqual(self.version.package, self.package)

    def test_version_has_uuid(self):
        self.assertIsNotNone(self.version.uuid)


class SoftwareTargetModelTest(test.APITestCase):
    def setUp(self):
        self.catalog = factories.SoftwareCatalogFactory()
        self.package = factories.SoftwarePackageFactory(catalog=self.catalog)
        self.version = factories.SoftwareVersionFactory(package=self.package)
        self.target = factories.SoftwareTargetFactory(
            version=self.version,
            target_type="cpu_architecture",
            target_name="x86_64",
            target_subtype="generic",
            location="/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/generic",
        )

    def test_target_str_representation(self):
        expected = f"{self.version} - {self.target.target_type}:{self.target.target_name}/{self.target.target_subtype}"
        self.assertEqual(str(self.target), expected)

    def test_target_belongs_to_version(self):
        self.assertEqual(self.target.version, self.version)

    def test_target_has_uuid(self):
        self.assertIsNotNone(self.target.uuid)


class OfferingSoftwareCatalogModelTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory()
        self.catalog = factories.SoftwareCatalogFactory()
        self.offering_catalog = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=self.catalog,
            enabled_cpu_family=["x86_64", "aarch64"],
            enabled_cpu_microarchitectures=["generic"],
        )

    def test_offering_catalog_str_representation(self):
        expected = f"{self.offering.name} - {self.catalog}"
        self.assertEqual(str(self.offering_catalog), expected)

    def test_offering_catalog_relationships(self):
        self.assertEqual(self.offering_catalog.offering, self.offering)
        self.assertEqual(self.offering_catalog.catalog, self.catalog)

    def test_offering_catalog_has_uuid(self):
        self.assertIsNotNone(self.offering_catalog.uuid)

    def test_enabled_targets_stored_as_list(self):
        self.assertIsInstance(self.offering_catalog.enabled_cpu_family, list)
        self.assertEqual(len(self.offering_catalog.enabled_cpu_family), 2)
        self.assertIsInstance(
            self.offering_catalog.enabled_cpu_microarchitectures, list
        )
        self.assertEqual(len(self.offering_catalog.enabled_cpu_microarchitectures), 1)


@ddt
class SoftwareCatalogViewSetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        self.url = factories.SoftwareCatalogFactory.get_list_url()

    @data("staff", "owner", "user", "customer_support", "admin", "manager")
    def test_catalog_list_visible_to_all_authenticated_users(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_anonymous_user_can_see_catalog_list(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_catalog_detail_includes_package_count(self):
        # Add some packages to test the count
        factories.SoftwarePackageFactory.create_batch(3, catalog=self.catalog)

        self.client.force_authenticate(self.fixture.staff)
        detail_url = factories.SoftwareCatalogFactory.get_url(self.catalog)
        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["package_count"], 3)
        self.assertTrue(response.data["supports_cpu_target_restrictions"])

    def test_list_reports_cpu_target_restriction_support(self):
        factories.SoftwareCatalogFactory(
            name="Spack", version="2026.09.30", catalog_type="source_package"
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_name = {row["name"]: row for row in response.data}
        self.assertTrue(by_name["EESSI"]["supports_cpu_target_restrictions"])
        self.assertFalse(by_name["Spack"]["supports_cpu_target_restrictions"])

    def test_filter_by_name(self):
        factories.SoftwareCatalogFactory(name="Other", version="1.0")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?name=EESSI")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "EESSI")

    def test_filter_by_version(self):
        factories.SoftwareCatalogFactory(name="EESSI", version="2024.01")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?version=2023.06")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["version"], "2023.06")

    @data("staff")
    def test_authorized_user_can_create_catalog(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "name": "New Catalog",
            "version": "1.0",
            "source_url": "https://example.com",
            "description": "Test catalog",
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.SoftwareCatalog.objects.filter(name="New Catalog").exists()
        )

    @data("owner", "user", "customer_support", "admin", "manager")
    def test_unauthorized_user_cannot_create_catalog(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {"name": "New Catalog", "version": "1.0"}

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@ddt
class SoftwarePackageViewSetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(version="0.5")
        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="Python",
            description="Python programming language",
        )
        self.url = factories.SoftwarePackageFactory.get_list_url()

    @data("staff", "owner", "user", "customer_support", "admin", "manager")
    def test_package_list_visible_to_all_authenticated_users(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_package_detail_includes_version_count(self):
        # Add some versions to test the count
        factories.SoftwareVersionFactory.create_batch(2, package=self.package)

        self.client.force_authenticate(self.fixture.staff)
        detail_url = factories.SoftwarePackageFactory.get_url(self.package)
        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["version_count"], 2)

    def test_filter_by_catalog(self):
        other_catalog = factories.SoftwareCatalogFactory()
        factories.SoftwarePackageFactory(catalog=other_catalog, name="Other Package")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + f"?catalog_uuid={self.catalog.uuid}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "Python")

    def test_search_by_name(self):
        factories.SoftwarePackageFactory(catalog=self.catalog, name="Java")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?name=Python")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "Python")

    def test_filter_by_exact_name(self):
        """Test that name_exact filter returns only exact name matches."""
        factories.SoftwarePackageFactory(catalog=self.catalog, name="R")
        factories.SoftwarePackageFactory(catalog=self.catalog, name="Ruby")
        factories.SoftwarePackageFactory(catalog=self.catalog, name="Rust")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?name_exact=R")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "R")

    def test_filter_by_offering_uuid(self):
        # Create offering with software catalog
        offering = factories.OfferingFactory()
        factories.OfferingSoftwareCatalogFactory(
            offering=offering, catalog=self.catalog
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + f"?offering_uuid={offering.uuid}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    @data("staff")
    def test_authorized_user_can_create_package(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "catalog": factories.SoftwareCatalogFactory.get_url(self.catalog),
            "name": "New Package",
            "description": "Test package",
            "homepage": "https://example.com",
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @data("owner", "user", "customer_support", "admin", "manager")
    def test_unauthorized_user_cannot_create_package(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "catalog": factories.SoftwareCatalogFactory.get_url(self.catalog),
            "name": "New Package",
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_query_filter_by_name(self):
        """Test the new query filter searching by package name."""
        factories.SoftwarePackageFactory(catalog=self.catalog, name="Java")
        factories.SoftwarePackageFactory(catalog=self.catalog, name="Ruby")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?query=Python")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "Python")

    def test_query_filter_by_description(self):
        """Test the new query filter searching by description."""
        factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="Java",
            description="Object-oriented programming language",
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?query=programming")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            len(response.data), 2
        )  # Python and Java both have "programming" in description
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"Python", "Java"})

    def test_query_filter_by_version(self):
        """Test the new query filter searching by version."""
        package2 = factories.SoftwarePackageFactory(catalog=self.catalog, name="Java")
        factories.SoftwareVersionFactory(package=self.package, version="3.9.0")
        factories.SoftwareVersionFactory(package=self.package, version="3.10.0")
        factories.SoftwareVersionFactory(package=package2, version="17.0.2")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?query=3.9")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "Python")

    def test_nested_versions_in_package_detail(self):
        """Test that package detail includes nested versions with targets."""
        version1 = factories.SoftwareVersionFactory(
            package=self.package, version="3.9.0", release_date="2020-10-05"
        )
        version2 = factories.SoftwareVersionFactory(
            package=self.package, version="3.10.0", release_date="2021-10-04"
        )

        # Add targets to versions
        factories.SoftwareTargetFactory(
            version=version1, target_name="x86_64", target_subtype="generic"
        )
        factories.SoftwareTargetFactory(
            version=version1, target_name="aarch64", target_subtype="generic"
        )
        factories.SoftwareTargetFactory(
            version=version2, target_name="x86_64", target_subtype="generic"
        )

        self.client.force_authenticate(self.fixture.staff)
        detail_url = factories.SoftwarePackageFactory.get_url(self.package)
        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("versions", response.data)
        self.assertEqual(len(response.data["versions"]), 2)

        # Check version structure
        version_data = response.data["versions"][0]
        self.assertIn("uuid", version_data)
        self.assertIn("version", version_data)
        self.assertIn("release_date", version_data)
        self.assertIn("targets", version_data)

        # Check targets structure (find version1 which has 2 targets)
        version1_data = next(
            v for v in response.data["versions"] if v["version"] == "3.9.0"
        )
        self.assertEqual(len(version1_data["targets"]), 2)
        target_data = version_data["targets"][0]
        self.assertIn("uuid", target_data)
        self.assertIn("target_name", target_data)
        self.assertIn("target_subtype", target_data)
        self.assertIn("location", target_data)

    def test_filter_by_catalog_version(self):
        """Test filtering packages by catalog version."""
        catalog2 = factories.SoftwareCatalogFactory(name="EESSI", version="2024.01")
        factories.SoftwarePackageFactory(catalog=catalog2, name="NewPackage")

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?catalog_version=2024")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "NewPackage")

    def test_ordering_by_catalog_version(self):
        """Test ordering packages by catalog version."""
        catalog1 = factories.SoftwareCatalogFactory(name="Cat1", version="1.0")
        catalog2 = factories.SoftwareCatalogFactory(name="Cat2", version="2.0")
        catalog3 = factories.SoftwareCatalogFactory(name="Cat3", version="3.0")

        factories.SoftwarePackageFactory(catalog=catalog2, name="Pkg2")
        factories.SoftwarePackageFactory(catalog=catalog1, name="Pkg1")
        factories.SoftwarePackageFactory(catalog=catalog3, name="Pkg3")

        self.client.force_authenticate(self.fixture.staff)

        # Ascending order
        response = self.client.get(self.url + "?o=catalog_version")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = [pkg["name"] for pkg in response.data]
        # First one is from setUp, then ordered by version
        self.assertEqual(names[1:], ["Pkg1", "Pkg2", "Pkg3"])

        # Descending order
        response = self.client.get(self.url + "?o=-catalog_version")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = [pkg["name"] for pkg in response.data]
        self.assertEqual(names[:3], ["Pkg3", "Pkg2", "Pkg1"])


@ddt
class OfferingSoftwareCatalogActionsTest(test.APITestCase):
    """Test offering software catalog management actions."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        # Create some packages for the catalog
        self.package1 = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="Python"
        )
        self.package2 = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="Java"
        )

        self.base_url = factories.OfferingFactory.get_url(self.offering)

    @data("staff", "owner")
    def test_authorized_user_can_add_software_catalog(self, user):
        """Test adding a software catalog to an offering."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "catalog": str(self.catalog.uuid),
            "enabled_cpu_family": ["x86_64", "aarch64"],
            "enabled_cpu_microarchitectures": ["generic", "a64fx"],
        }

        url = self.base_url + "add_software_catalog/"
        response = self.client.post(url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertIn("uuid", response.data)

        # Verify in database
        self.assertTrue(
            models.OfferingSoftwareCatalog.objects.filter(
                offering=self.offering, catalog=self.catalog
            ).exists()
        )

    @data("user", "admin", "manager")
    def test_unauthorized_project_user_cannot_add_software_catalog(self, user):
        """Test that unauthorized users cannot add software catalogs."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "catalog": str(self.catalog.uuid),
            "enabled_cpu_family": ["x86_64"],
        }

        url = self.base_url + "add_software_catalog/"
        response = self.client.post(url, payload)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("customer_support")
    def test_unauthorized_organization_user_cannot_add_software_catalog(self, user):
        """Test that unauthorized users cannot add software catalogs."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "catalog": str(self.catalog.uuid),
            "enabled_cpu_family": ["x86_64"],
        }

        url = self.base_url + "add_software_catalog/"
        response = self.client.post(url, payload)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_software_catalog_configuration(self):
        """Test updating software catalog configuration."""
        # First create the association
        offering_catalog = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=self.catalog,
            enabled_cpu_family=["x86_64"],
            enabled_cpu_microarchitectures=["generic"],
        )

        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "enabled_cpu_family": ["x86_64", "aarch64", "arm64"],
            "enabled_cpu_microarchitectures": ["generic", "a64fx", "neoverse_n1"],
            "offering_catalog_uuid": offering_catalog.uuid.hex,
        }

        url = self.base_url + "update_software_catalog/"
        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data["enabled_cpu_family"], ["x86_64", "aarch64", "arm64"]
        )
        self.assertEqual(
            response.data["enabled_cpu_microarchitectures"],
            ["generic", "a64fx", "neoverse_n1"],
        )

        # Verify in database
        offering_catalog.refresh_from_db()
        self.assertEqual(
            offering_catalog.enabled_cpu_family, ["x86_64", "aarch64", "arm64"]
        )
        self.assertEqual(
            offering_catalog.enabled_cpu_microarchitectures,
            ["generic", "a64fx", "neoverse_n1"],
        )

    def test_remove_software_catalog(self):
        """Test removing software catalog from offering."""
        # First create the association
        offering_catalog = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )

        payload = {
            "offering_catalog_uuid": offering_catalog.uuid.hex,
        }
        self.client.force_authenticate(self.fixture.staff)

        url = self.base_url + "remove_software_catalog/"
        response = self.client.post(url, payload)

        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, response.data
        )

        # Verify removed from database
        self.assertFalse(
            models.OfferingSoftwareCatalog.objects.filter(
                uuid=offering_catalog.uuid
            ).exists()
        )

    def test_remove_software_catalog_of_another_offering_is_not_found(self):
        foreign_link = factories.OfferingSoftwareCatalogFactory(catalog=self.catalog)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            self.base_url + "remove_software_catalog/",
            {"offering_catalog_uuid": foreign_link.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(
            models.OfferingSoftwareCatalog.objects.filter(pk=foreign_link.pk).exists()
        )

    def test_add_software_catalog_with_own_partition(self):
        partition = factories.OfferingPartitionFactory(offering=self.offering)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            self.base_url + "add_software_catalog/",
            {"catalog": self.catalog.uuid.hex, "partition": partition.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        link = models.OfferingSoftwareCatalog.objects.get(uuid=response.data["uuid"])
        self.assertEqual(link.partition, partition)

    def test_add_software_catalog_with_partition_of_another_offering_is_rejected(
        self,
    ):
        foreign_partition = factories.OfferingPartitionFactory()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            self.base_url + "add_software_catalog/",
            {"catalog": self.catalog.uuid.hex, "partition": foreign_partition.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("partition", response.data)
        self.assertFalse(
            models.OfferingSoftwareCatalog.objects.filter(
                offering=self.offering
            ).exists()
        )

    def test_update_software_catalog_with_partition_of_another_offering_is_rejected(
        self,
    ):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )
        foreign_partition = factories.OfferingPartitionFactory()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            self.base_url + "update_software_catalog/",
            {
                "offering_catalog_uuid": link.uuid.hex,
                "partition": foreign_partition.uuid.hex,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("partition", response.data)
        link.refresh_from_db()
        self.assertIsNone(link.partition)

    def test_update_software_catalog_with_own_partition(self):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )
        partition = factories.OfferingPartitionFactory(offering=self.offering)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            self.base_url + "update_software_catalog/",
            {"offering_catalog_uuid": link.uuid.hex, "partition": partition.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["partition"], partition.uuid)
        link.refresh_from_db()
        self.assertEqual(link.partition, partition)

    def test_update_software_catalog_to_already_linked_catalog_is_rejected(self):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )
        other_catalog = factories.SoftwareCatalogFactory()
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=other_catalog
        )
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            self.base_url + "update_software_catalog/",
            {"offering_catalog_uuid": link.uuid.hex, "catalog": other_catalog.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("catalog", response.data)
        link.refresh_from_db()
        self.assertEqual(link.catalog, self.catalog)

    def test_update_software_catalog_keeping_its_catalog(self):
        link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.patch(
            self.base_url + "update_software_catalog/",
            {
                "offering_catalog_uuid": link.uuid.hex,
                "catalog": self.catalog.uuid.hex,
                "enabled_cpu_family": ["aarch64"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        link.refresh_from_db()
        self.assertEqual(link.enabled_cpu_family, ["aarch64"])

    def test_offering_detail_includes_software_catalogs(self):
        """Test that offering detail includes associated software catalogs."""
        # Create associations
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=self.catalog,
            enabled_cpu_family=["x86_64"],
            enabled_cpu_microarchitectures=["generic"],
        )

        catalog2 = factories.SoftwareCatalogFactory(
            name="Spack", version="2026.09.30", catalog_type="source_package"
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=catalog2,
            enabled_cpu_family=["aarch64"],
            enabled_cpu_microarchitectures=["a64fx"],
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.base_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("software_catalogs", response.data)
        self.assertEqual(len(response.data["software_catalogs"]), 2)

        nested_by_name = {
            row["catalog"]["name"]: row["catalog"]
            for row in response.data["software_catalogs"]
        }
        self.assertTrue(nested_by_name["EESSI"]["supports_cpu_target_restrictions"])
        self.assertFalse(nested_by_name["Spack"]["supports_cpu_target_restrictions"])

        # Check structure
        catalog_data = response.data["software_catalogs"][0]
        self.assertIn("uuid", catalog_data)
        self.assertIn("catalog", catalog_data)
        self.assertIn("enabled_cpu_family", catalog_data)
        self.assertIn("enabled_cpu_microarchitectures", catalog_data)

        # Check nested catalog info
        nested_catalog = catalog_data["catalog"]
        self.assertIn("uuid", nested_catalog)
        self.assertIn("name", nested_catalog)
        self.assertIn("version", nested_catalog)
        self.assertIn("description", nested_catalog)


class SoftwareVersionNewFieldsTest(test.APITestCase):
    """Test new fields in software version serializers (module, extensions, etc.)."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="TestPackage",
            description="Test package with EESSI metadata",
        )
        self.version = factories.SoftwareVersionFactory(
            package=self.package,
            version="1.0.0",
            metadata={
                "module": {
                    "full_module_name": "TestPackage/1.0.0-foss-2023b",
                    "module_name": "TestPackage",
                    "module_version": "1.0.0-foss-2023b",
                },
                "required_modules": [
                    {
                        "full_module_name": "EESSI/2023.06",
                        "module_name": "EESSI",
                        "module_version": "2023.06",
                    },
                    {
                        "full_module_name": "GCCcore/13.2.0",
                        "module_name": "GCCcore",
                        "module_version": "13.2.0",
                    },
                ],
                "extensions": [
                    {"type": "python", "name": "numpy", "version": "1.26.0"},
                    {"type": "python", "name": "scipy", "version": "1.11.0"},
                ],
                "toolchain": {"name": "foss", "version": "2023b"},
                "toolchain_families_compatibility": ["2023b_foss"],
            },
        )
        self.package_url = factories.SoftwarePackageFactory.get_url(self.package)
        self.version_list_url = factories.SoftwareVersionFactory.get_list_url()

    def test_nested_version_includes_module_field(self):
        """Test that nested version serializer includes module dict."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.package_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("versions", response.data)
        self.assertEqual(len(response.data["versions"]), 1)

        version_data = response.data["versions"][0]
        self.assertIn("module", version_data)
        self.assertIsInstance(version_data["module"], dict)
        self.assertEqual(
            version_data["module"]["full_module_name"], "TestPackage/1.0.0-foss-2023b"
        )
        self.assertEqual(version_data["module"]["module_name"], "TestPackage")
        self.assertEqual(version_data["module"]["module_version"], "1.0.0-foss-2023b")

    def test_nested_version_includes_required_modules_field(self):
        """Test that nested version serializer includes structured required_modules."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.package_url)

        version_data = response.data["versions"][0]
        self.assertIn("required_modules", version_data)
        self.assertIsInstance(version_data["required_modules"], list)
        self.assertEqual(len(version_data["required_modules"]), 2)

        # Check structure of required modules
        eessi_rm = next(
            rm
            for rm in version_data["required_modules"]
            if rm.get("module_name") == "EESSI"
        )
        self.assertEqual(eessi_rm["full_module_name"], "EESSI/2023.06")
        self.assertEqual(eessi_rm["module_version"], "2023.06")

    def test_nested_version_includes_extensions_field(self):
        """Test that nested version serializer includes extensions list."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.package_url)

        version_data = response.data["versions"][0]
        self.assertIn("extensions", version_data)
        self.assertIsInstance(version_data["extensions"], list)
        self.assertEqual(len(version_data["extensions"]), 2)

        # Verify extension structure
        ext_names = {ext.get("name") for ext in version_data["extensions"]}
        self.assertEqual(ext_names, {"numpy", "scipy"})

    def test_nested_version_includes_toolchain_field(self):
        """Test that nested version serializer includes toolchain dict."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.package_url)

        version_data = response.data["versions"][0]
        self.assertIn("toolchain", version_data)
        self.assertIsInstance(version_data["toolchain"], dict)
        self.assertEqual(version_data["toolchain"]["name"], "foss")
        self.assertEqual(version_data["toolchain"]["version"], "2023b")

    def test_nested_version_includes_toolchain_families_compatibility(self):
        """Test that nested version serializer includes toolchain_families_compatibility."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.package_url)

        version_data = response.data["versions"][0]
        self.assertIn("toolchain_families_compatibility", version_data)
        self.assertIsInstance(version_data["toolchain_families_compatibility"], list)
        self.assertIn("2023b_foss", version_data["toolchain_families_compatibility"])

    def test_version_detail_includes_new_fields(self):
        """Test that version detail serializer includes new EESSI fields."""
        self.client.force_authenticate(self.fixture.staff)
        version_url = factories.SoftwareVersionFactory.get_url(self.version)
        response = self.client.get(version_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check all new fields are present
        self.assertIn("module", response.data)
        self.assertIn("required_modules", response.data)
        self.assertIn("extensions", response.data)
        self.assertIn("toolchain", response.data)
        self.assertIn("toolchain_families_compatibility", response.data)

        # Verify values
        self.assertEqual(response.data["module"]["module_name"], "TestPackage")
        self.assertEqual(len(response.data["extensions"]), 2)

    def test_empty_extensions_field(self):
        """Test that versions without extensions return empty list."""
        # Create version without extensions
        version_no_ext = factories.SoftwareVersionFactory(
            package=self.package,
            version="2.0.0",
            metadata={
                "module": {},
                "extensions": [],
                "required_modules": [],
            },
        )

        self.client.force_authenticate(self.fixture.staff)
        version_url = factories.SoftwareVersionFactory.get_url(version_no_ext)
        response = self.client.get(version_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["extensions"], [])

    def test_missing_metadata_fields_return_empty(self):
        """Test that versions with missing metadata fields return empty values."""
        # Create version with minimal metadata
        version_minimal = factories.SoftwareVersionFactory(
            package=self.package,
            version="3.0.0",
            metadata={},  # Empty metadata
        )

        self.client.force_authenticate(self.fixture.staff)
        version_url = factories.SoftwareVersionFactory.get_url(version_minimal)
        response = self.client.get(version_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["module"], {})
        self.assertEqual(response.data["required_modules"], [])
        self.assertEqual(response.data["extensions"], [])
        self.assertEqual(response.data["toolchain"], {})
        self.assertEqual(response.data["toolchain_families_compatibility"], [])


class SoftwarePackageExtensionFilterTest(test.APITestCase):
    """Test extension filtering for software packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        # Package with Python extensions
        self.pkg_with_python_ext = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageWithPython",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_with_python_ext,
            version="1.0.0",
            metadata={
                "extensions": [
                    {"type": "python", "name": "numpy", "version": "1.26.0"},
                    {"type": "python", "name": "scipy", "version": "1.11.0"},
                ],
            },
        )

        # Package with component extensions
        self.pkg_with_component_ext = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageWithComponent",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_with_component_ext,
            version="2.0.0",
            metadata={
                "extensions": [
                    {"type": "component", "name": "cuda-bindings", "version": "12.0"},
                ],
            },
        )

        # Package without extensions
        self.pkg_no_extensions = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageNoExtensions",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_no_extensions,
            version="1.0.0",
            metadata={"extensions": []},
        )

        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_by_extension_type_python(self):
        """Test filtering packages by extension type 'python'."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_type=python")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageWithPython"})

    def test_filter_by_extension_type_component(self):
        """Test filtering packages by extension type 'component'."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_type=component")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageWithComponent"})

    def test_filter_by_extension_name(self):
        """Test filtering packages by extension name."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_name=numpy")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageWithPython"})

    def test_filter_by_extension_name_cuda(self):
        """Test filtering packages by extension name 'cuda-bindings'."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_name=cuda-bindings")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageWithComponent"})

    def test_filter_by_nonexistent_extension_type(self):
        """Test filtering by non-existent extension type returns empty result."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_type=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_by_nonexistent_extension_name(self):
        """Test filtering by non-existent extension name returns empty result."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?extension_name=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class SoftwarePackageIsExtensionFilterTest(test.APITestCase):
    """Test is_extension filtering for software packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        self.parent_package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="ParentPackage",
            is_extension=False,
        )
        self.extension_package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="ExtensionPackage",
            is_extension=True,
            parent_software=self.parent_package,
        )
        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_extensions_only(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?is_extension=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"ExtensionPackage"})

    def test_filter_non_extensions_only(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?is_extension=false")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"ParentPackage"})

    def test_no_filter_returns_all(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"ParentPackage", "ExtensionPackage"})


class SoftwarePackageToolchainFamiliesFilterTest(test.APITestCase):
    """Test toolchain_families_compatibility filtering for software packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        # Package with foss_2022b compatibility
        self.pkg_foss = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageFoss",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_foss,
            version="1.0.0",
            metadata={
                "toolchain_families_compatibility": ["foss_2022b"],
            },
        )

        # Package with intel_2023a compatibility
        self.pkg_intel = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageIntel",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_intel,
            version="2.0.0",
            metadata={
                "toolchain_families_compatibility": ["intel_2023a", "foss_2023a"],
            },
        )

        # Package without toolchain compatibility
        self.pkg_no_toolchain = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="PackageNoToolchain",
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_no_toolchain,
            version="1.0.0",
            metadata={
                "toolchain_families_compatibility": [],
            },
        )

        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_by_toolchain_family(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=foss_2022b"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageFoss"})

    def test_filter_by_toolchain_family_multiple_matches(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=foss_2023a"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        package_names = {pkg["name"] for pkg in response.data}
        self.assertEqual(package_names, {"PackageIntel"})

    def test_filter_by_nonexistent_toolchain_family(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=nonexistent"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class SoftwareVersionToolchainFamiliesFilterTest(test.APITestCase):
    """Test toolchain_families_compatibility filtering for software versions."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="TestPackage",
        )

        self.version_foss = factories.SoftwareVersionFactory(
            package=self.package,
            version="1.0.0",
            metadata={
                "toolchain_families_compatibility": ["foss_2022b"],
            },
        )
        self.version_intel = factories.SoftwareVersionFactory(
            package=self.package,
            version="2.0.0",
            metadata={
                "toolchain_families_compatibility": ["intel_2023a", "foss_2023a"],
            },
        )
        self.version_no_toolchain = factories.SoftwareVersionFactory(
            package=self.package,
            version="3.0.0",
            metadata={
                "toolchain_families_compatibility": [],
            },
        )

        self.url = factories.SoftwareVersionFactory.get_list_url()

    def test_filter_by_toolchain_family(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=foss_2022b"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0"})

    def test_filter_by_toolchain_family_with_multiple_compat(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=intel_2023a"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"2.0.0"})

    def test_filter_by_nonexistent_toolchain_family(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?toolchain_families_compatibility=nonexistent"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class SoftwareCatalogFilterTest(test.APITestCase):
    """Test filtering and ordering for software catalogs."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog_binary = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
            description="Binary runtime catalog",
            auto_update_enabled=True,
        )
        self.catalog_source = factories.SoftwareCatalogFactory(
            name="Spack",
            version="0.21.0",
            catalog_type="source_package",
            description="Source package manager",
            auto_update_enabled=False,
        )
        self.url = factories.SoftwareCatalogFactory.get_list_url()

    def test_filter_by_catalog_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?catalog_type=binary_runtime")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {c["name"] for c in response.data}
        self.assertEqual(names, {"EESSI"})

    def test_filter_by_description(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?description=source")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {c["name"] for c in response.data}
        self.assertEqual(names, {"Spack"})

    def test_filter_by_auto_update_enabled(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?auto_update_enabled=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {c["name"] for c in response.data}
        self.assertEqual(names, {"EESSI"})

    def test_order_by_catalog_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?o=catalog_type")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        types = [c["catalog_type"] for c in response.data]
        self.assertEqual(types, ["binary_runtime", "source_package"])


class SoftwarePackageCategoryFilterTest(test.APITestCase):
    """Test category and license filtering for software packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )

        self.pkg_bio = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="GROMACS",
            categories=["bio", "chemistry"],
            licenses=["GPL-3.0"],
        )
        self.pkg_hpc = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="OpenMPI",
            categories=["hpc", "mpi"],
            licenses=["BSD-3-Clause"],
        )
        self.pkg_no_category = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="GenericTool",
            categories=[],
            licenses=[],
        )
        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_by_category(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?category=bio")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"GROMACS"})

    def test_filter_by_category_shared(self):
        """Both packages can match if they share a category."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?category=hpc")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"OpenMPI"})

    def test_filter_by_nonexistent_category(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?category=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_by_license(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?license=GPL-3.0")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"GROMACS"})

    def test_filter_by_license_bsd(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?license=BSD-3-Clause")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"OpenMPI"})

    def test_filter_by_nonexistent_license(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?license=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class SoftwarePackageParentFilterTest(test.APITestCase):
    """Test parent_software_uuid and catalog_type filtering for packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )
        self.source_catalog = factories.SoftwareCatalogFactory(
            name="Spack",
            version="0.21.0",
            catalog_type="source_package",
        )

        self.parent = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="Python",
            is_extension=False,
        )
        self.extension1 = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="numpy",
            is_extension=True,
            parent_software=self.parent,
        )
        self.extension2 = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="scipy",
            is_extension=True,
            parent_software=self.parent,
        )
        self.other_pkg = factories.SoftwarePackageFactory(
            catalog=self.source_catalog,
            name="cmake",
            is_extension=False,
        )
        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_by_parent_software_uuid(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + f"?parent_software_uuid={self.parent.uuid.hex}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"numpy", "scipy"})

    def test_filter_by_catalog_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?catalog_type=source_package")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"cmake"})


class SoftwarePackageToolchainNameFilterTest(test.APITestCase):
    """Test toolchain_name filtering for software packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        self.pkg_foss = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="FossPackage"
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_foss,
            version="1.0.0",
            metadata={"toolchain": {"name": "foss", "version": "2023b"}},
        )

        self.pkg_gfbf = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GfbfPackage"
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_gfbf,
            version="2.0.0",
            metadata={"toolchain": {"name": "gfbf", "version": "2022b"}},
        )

        self.pkg_no_toolchain = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="NoToolchainPackage"
        )
        factories.SoftwareVersionFactory(
            package=self.pkg_no_toolchain,
            version="1.0.0",
            metadata={},
        )

        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_filter_by_toolchain_name(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?toolchain_name=foss")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"FossPackage"})

    def test_filter_by_toolchain_name_gfbf(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?toolchain_name=gfbf")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"GfbfPackage"})

    def test_filter_by_nonexistent_toolchain_name(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?toolchain_name=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class SoftwareVersionExtraFiltersTest(test.APITestCase):
    """Test additional filters for software versions."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )
        self.source_catalog = factories.SoftwareCatalogFactory(
            name="Spack",
            version="0.21.0",
            catalog_type="source_package",
        )

        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="TestPkg"
        )
        self.source_package = factories.SoftwarePackageFactory(
            catalog=self.source_catalog, name="SourcePkg"
        )

        self.v1 = factories.SoftwareVersionFactory(
            package=self.package,
            version="1.0.0",
            release_date="2023-06-01",
            metadata={
                "toolchain": {"name": "foss", "version": "2023b"},
            },
        )
        self.v2 = factories.SoftwareVersionFactory(
            package=self.package,
            version="1.0.0-beta",
            release_date="2024-01-15",
            metadata={
                "toolchain": {"name": "gfbf", "version": "2022b"},
            },
        )
        self.v3 = factories.SoftwareVersionFactory(
            package=self.source_package,
            version="2.0.0",
            release_date="2024-06-01",
            metadata={},
        )

        self.url = factories.SoftwareVersionFactory.get_list_url()

    def test_filter_by_version_exact(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?version_exact=1.0.0")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0"})

    def test_filter_by_version_icontains(self):
        """The default version filter is icontains, matching both '1.0.0' and '1.0.0-beta'."""
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?version=1.0.0")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0", "1.0.0-beta"})

    def test_filter_by_toolchain_name(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?toolchain_name=foss")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0"})

    def test_filter_by_toolchain_version(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?toolchain_version=2022b")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0-beta"})

    def test_filter_by_release_date_range(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url + "?release_date_after=2024-01-01&release_date_before=2024-02-01"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0-beta"})

    def test_filter_by_release_date_after_only(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?release_date_after=2024-01-01")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"1.0.0-beta", "2.0.0"})

    def test_filter_by_catalog_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?catalog_type=source_package")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"2.0.0"})


class SoftwareTargetExtraFiltersTest(test.APITestCase):
    """Test target_type, target_name, target_subtype filtering for software targets."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        self.package = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="TestPkg"
        )
        self.version = factories.SoftwareVersionFactory(
            package=self.package, version="1.0.0"
        )

        self.target_arch = factories.SoftwareTargetFactory(
            version=self.version,
            target_type="cpu_architecture",
            target_name="x86_64",
            target_subtype="zen2",
        )
        self.target_platform = factories.SoftwareTargetFactory(
            version=self.version,
            target_type="platform",
            target_name="linux",
            target_subtype="ubuntu22",
        )

        self.url = factories.SoftwareTargetFactory.get_list_url()

    def test_filter_by_target_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?target_type=cpu_architecture")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {t["target_name"] for t in response.data}
        self.assertEqual(names, {"x86_64"})

    def test_filter_by_target_name(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?target_name=linux")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        types = {t["target_type"] for t in response.data}
        self.assertEqual(types, {"platform"})

    def test_filter_by_target_subtype(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?target_subtype=zen2")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {t["target_name"] for t in response.data}
        self.assertEqual(names, {"x86_64"})

    def test_filter_by_nonexistent_target_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?target_type=nonexistent")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_order_by_target_type(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?o=target_type")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        types = [t["target_type"] for t in response.data]
        self.assertEqual(types, ["cpu_architecture", "platform"])

    def test_order_by_target_name(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url + "?o=target_name")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = [t["target_name"] for t in response.data]
        self.assertEqual(names, ["linux", "x86_64"])


class SoftwareCpuTargetFilterTest(test.APITestCase):
    """cpu_family and cpu_microarchitecture accept several values (OR)."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2025.06")
        self.versions = {}
        for name, family, subtype in (
            ("Zen3Pkg", "x86_64", "amd/zen3"),
            ("SapphirePkg", "x86_64", "intel/sapphirerapids"),
            ("NeoversePkg", "aarch64", "neoverse_n1"),
        ):
            package = factories.SoftwarePackageFactory(catalog=catalog, name=name)
            version = factories.SoftwareVersionFactory(package=package)
            factories.SoftwareTargetFactory(
                version=version, target_name=family, target_subtype=subtype
            )
            self.versions[name] = version
        self.client.force_authenticate(self.fixture.staff)

    def _package_names(self, query):
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url(), query
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return sorted(row["name"] for row in response.data)

    def test_single_microarchitecture(self):
        self.assertEqual(
            self._package_names({"cpu_microarchitecture": "amd/zen3"}), ["Zen3Pkg"]
        )

    def test_several_microarchitectures_match_any(self):
        self.assertEqual(
            self._package_names(
                {"cpu_microarchitecture": ["amd/zen3", "intel/sapphirerapids"]}
            ),
            ["SapphirePkg", "Zen3Pkg"],
        )

    def test_several_families_match_any(self):
        self.assertEqual(
            self._package_names({"cpu_family": ["x86_64", "aarch64"]}),
            ["NeoversePkg", "SapphirePkg", "Zen3Pkg"],
        )

    def test_version_list_accepts_several_microarchitectures(self):
        response = self.client.get(
            factories.SoftwareVersionFactory.get_list_url(),
            {"cpu_microarchitecture": ["amd/zen3", "neoverse_n1"]},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(row["uuid"] for row in response.data),
            sorted(self.versions[name].uuid.hex for name in ("NeoversePkg", "Zen3Pkg")),
        )

    def test_target_list_matches_any_value_case_insensitively(self):
        response = self.client.get(
            factories.SoftwareTargetFactory.get_list_url(),
            {"cpu_microarchitecture": ["AMD/Zen3", "neoverse_n1"]},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(row["target_subtype"] for row in response.data),
            ["amd/zen3", "neoverse_n1"],
        )


class OfferingLinkCpuRestrictionTest(test.APITestCase):
    """offering_uuid applies each catalog link's CPU restriction to its own catalog."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory()
        self.eessi = factories.SoftwareCatalogFactory(
            name="EESSI", catalog_type="binary_runtime"
        )
        self.spack = factories.SoftwareCatalogFactory(
            name="Spack", catalog_type="source_package"
        )
        self.versions = {}
        for name, family, subtype in (
            ("Zen3Pkg", "x86_64", "amd/zen3"),
            ("SapphirePkg", "x86_64", "intel/sapphirerapids"),
            ("NeoversePkg", "aarch64", "neoverse_n1"),
        ):
            self.add_version(self.eessi, name, (family, subtype))
        # Upstream EESSI versions without CPU targets run on no known CPU.
        self.add_version(self.eessi, "TargetlessPkg")
        # Spack versions carry no CPU targets.
        self.add_version(self.spack, "zlib")
        self.eessi_link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=self.eessi,
            enabled_cpu_family=["x86_64"],
            enabled_cpu_microarchitectures=[],
        )
        self.spack_link = factories.OfferingSoftwareCatalogFactory(
            offering=self.offering,
            catalog=self.spack,
            enabled_cpu_family=[],
            enabled_cpu_microarchitectures=[],
        )
        self.client.force_authenticate(self.fixture.staff)

    def add_version(self, catalog, package_name, target=None, version="1.0"):
        package, _ = models.SoftwarePackage.objects.get_or_create(
            catalog=catalog, name=package_name
        )
        software_version = factories.SoftwareVersionFactory(
            package=package, version=version
        )
        if target:
            family, subtype = target
            factories.SoftwareTargetFactory(
                version=software_version, target_name=family, target_subtype=subtype
            )
        self.versions[(package_name, version)] = software_version
        return software_version

    def list(self, url, **params):
        response = self.client.get(
            url, {"offering_uuid": self.offering.uuid.hex, "page_size": 100, **params}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def package_names(self, **params):
        rows = self.list(factories.SoftwarePackageFactory.get_list_url(), **params)
        return sorted(row["name"] for row in rows)

    def test_restriction_applies_to_its_own_catalog_only(self):
        self.assertEqual(self.package_names(), ["SapphirePkg", "Zen3Pkg", "zlib"])

    def test_link_without_restriction_allows_every_version(self):
        self.eessi_link.enabled_cpu_family = []
        self.eessi_link.save()
        self.assertEqual(
            self.package_names(),
            ["NeoversePkg", "SapphirePkg", "TargetlessPkg", "Zen3Pkg", "zlib"],
        )

    def test_restriction_on_catalog_without_cpu_targets_is_ignored(self):
        self.spack_link.enabled_cpu_family = ["aarch64"]
        self.spack_link.enabled_cpu_microarchitectures = ["neoverse_n1"]
        self.spack_link.save()
        self.assertIn("zlib", self.package_names())

    def test_family_and_microarchitecture_both_apply(self):
        self.eessi_link.enabled_cpu_microarchitectures = ["amd/zen3", "neoverse_n1"]
        self.eessi_link.save()
        self.assertEqual(self.package_names(), ["Zen3Pkg", "zlib"])

    def test_microarchitecture_alone_applies(self):
        self.eessi_link.enabled_cpu_family = []
        self.eessi_link.enabled_cpu_microarchitectures = ["neoverse_n1"]
        self.eessi_link.save()
        self.assertEqual(self.package_names(), ["NeoversePkg", "zlib"])

    def test_targetless_version_of_pushed_catalog_is_allowed(self):
        self.eessi.pushed = True
        self.eessi.owner = self.fixture.customer
        self.eessi.save()
        self.assertEqual(
            self.package_names(),
            ["SapphirePkg", "TargetlessPkg", "Zen3Pkg", "zlib"],
        )

    def test_catalogs_the_offering_does_not_link_are_left_out(self):
        other = factories.SoftwareCatalogFactory(catalog_type="source_package")
        self.add_version(other, "Unlinked")
        self.assertNotIn("Unlinked", self.package_names())

    def test_package_without_versions_needs_an_unrestricted_link(self):
        models.SoftwarePackage.objects.create(catalog=self.spack, name="empty-spack")
        models.SoftwarePackage.objects.create(catalog=self.eessi, name="empty-eessi")
        names = self.package_names()
        self.assertIn("empty-spack", names)
        self.assertNotIn("empty-eessi", names)

    def test_offering_without_links_lists_nothing(self):
        models.OfferingSoftwareCatalog.objects.filter(offering=self.offering).delete()
        self.assertEqual(self.package_names(), [])

    def test_explicit_cpu_family_still_narrows_every_catalog(self):
        self.assertEqual(
            self.package_names(cpu_family="x86_64"), ["SapphirePkg", "Zen3Pkg"]
        )

    def test_nested_versions_and_count_are_narrowed(self):
        self.add_version(self.eessi, "Zen3Pkg", ("aarch64", "neoverse_n1"), "2.0")
        row = next(
            row
            for row in self.list(factories.SoftwarePackageFactory.get_list_url())
            if row["name"] == "Zen3Pkg"
        )
        self.assertEqual([v["version"] for v in row["versions"]], ["1.0"])
        self.assertEqual(row["version_count"], 1)

        package = self.versions[("Zen3Pkg", "1.0")].package
        response = self.client.get(
            factories.SoftwarePackageFactory.get_url(package),
            {"offering_uuid": self.offering.uuid.hex},
        )
        self.assertEqual(response.data["version_count"], 1)

    def test_nested_versions_are_whole_without_offering_uuid(self):
        self.add_version(self.eessi, "Zen3Pkg", ("aarch64", "neoverse_n1"), "2.0")
        package = self.versions[("Zen3Pkg", "1.0")].package
        response = self.client.get(factories.SoftwarePackageFactory.get_url(package))
        self.assertEqual(response.data["version_count"], 2)

    def test_version_list_is_narrowed(self):
        rows = self.list(factories.SoftwareVersionFactory.get_list_url())
        self.assertEqual(
            sorted(row["uuid"] for row in rows),
            sorted(
                self.versions[(name, "1.0")].uuid.hex
                for name in ("SapphirePkg", "Zen3Pkg", "zlib")
            ),
        )

    def test_version_list_follows_a_microarchitecture_restriction(self):
        # A CPU target without a microarchitecture matches any microarchitecture.
        familywide = self.add_version(self.eessi, "FamilywidePkg", ("x86_64", ""))
        self.eessi_link.enabled_cpu_microarchitectures = ["amd/zen3"]
        self.eessi_link.save()
        rows = self.list(factories.SoftwareVersionFactory.get_list_url())
        self.assertEqual(
            sorted(row["uuid"] for row in rows),
            sorted(
                [
                    familywide.uuid.hex,
                    self.versions[("Zen3Pkg", "1.0")].uuid.hex,
                    self.versions[("zlib", "1.0")].uuid.hex,
                ]
            ),
        )

    def test_target_list_is_not_narrowed(self):
        rows = self.list(factories.SoftwareTargetFactory.get_list_url())
        self.assertEqual(
            sorted(row["target_subtype"] for row in rows),
            ["amd/zen3", "intel/sapphirerapids", "neoverse_n1"],
        )

    def test_facets_count_what_the_list_shows(self):
        response = self.client.get(
            factories.SoftwarePackageFactory.get_list_url("facets"),
            {"offering_uuid": self.offering.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        facet = next(f for f in response.data if f["name"] == "catalog_name")
        self.assertEqual(
            {value["value"]: value["count"] for value in facet["values"]},
            {"EESSI": 2, "Spack": 1},
        )


class SoftwareCatalogCpuTargetsTest(test.APITestCase):
    """CPU choices derived from architectures_map for the catalog version."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2025.06",
            catalog_type="binary_runtime",
            metadata={
                "architectures_map": {
                    "2023.06": {
                        "x86_64/intel/haswell": "x86_64/intel/haswell",
                    },
                    "2025.06": {
                        "x86_64/generic": "x86_64/generic",
                        "x86_64/amd/zen3": "x86_64/amd/zen3",
                        "x86_64/intel/sapphirerapids": "x86_64/intel/sapphirerapids",
                        "x86_64/intel/icelake": "x86_64/intel/icelake",
                        "aarch64/neoverse_n1": "aarch64/neoverse_n1",
                        "x86_64/intel/graniterapids": "x86_64/intel/skylake_avx512",
                    },
                }
            },
        )
        self.url = factories.SoftwareCatalogFactory.get_url(
            self.catalog, action="cpu_targets"
        )

    def test_split_keeps_vendor_prefix_in_subtype(self):
        self.assertEqual(
            split_eessi_cpu_arch("x86_64/intel/sapphirerapids"),
            ("x86_64", "intel/sapphirerapids"),
        )
        self.assertEqual(split_eessi_cpu_arch("x86_64/generic"), ("x86_64", "generic"))
        self.assertEqual(split_eessi_cpu_arch("x86_64"), ("x86_64", "generic"))

    def test_returns_only_the_catalog_version(self):
        targets = cpu_targets_for_catalog(self.catalog)
        full_arches = [target["full_arch"] for target in targets]
        self.assertNotIn("x86_64/intel/haswell", full_arches)
        self.assertIn("x86_64/intel/sapphirerapids", full_arches)

    def test_subtype_matches_loader_not_short_token(self):
        by_arch = {
            target["full_arch"]: target
            for target in cpu_targets_for_catalog(self.catalog)
        }
        sapphire = by_arch["x86_64/intel/sapphirerapids"]
        self.assertEqual(sapphire["cpu_family"], "x86_64")
        self.assertEqual(sapphire["cpu_microarchitecture"], "intel/sapphirerapids")

        zen3 = by_arch["x86_64/amd/zen3"]
        self.assertEqual(zen3["cpu_microarchitecture"], "amd/zen3")

        neoverse = by_arch["aarch64/neoverse_n1"]
        self.assertEqual(neoverse["cpu_family"], "aarch64")
        self.assertEqual(neoverse["cpu_microarchitecture"], "neoverse_n1")

    def test_remap_uses_compatible_build_as_filter_token(self):
        by_arch = {
            target["full_arch"]: target
            for target in cpu_targets_for_catalog(self.catalog)
        }
        granite = by_arch["x86_64/intel/graniterapids"]
        self.assertEqual(granite["full_arch"], "x86_64/intel/graniterapids")
        self.assertEqual(granite["cpu_microarchitecture"], "intel/skylake_avx512")

    def test_spack_catalog_returns_empty_list(self):
        spack = factories.SoftwareCatalogFactory(
            name="Spack",
            version="2026.09.30",
            catalog_type="source_package",
            metadata={"format": "repology.json"},
        )
        self.assertEqual(cpu_targets_for_catalog(spack), [])

    def test_spack_http_returns_empty_list(self):
        spack = factories.SoftwareCatalogFactory(
            name="Spack",
            version="2026.09.30",
            catalog_type="source_package",
            metadata={"format": "repology.json"},
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.SoftwareCatalogFactory.get_url(spack, action="cpu_targets")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_missing_architectures_map_returns_empty_list(self):
        self.catalog.metadata = {}
        self.catalog.save(update_fields=["metadata"])
        self.assertEqual(cpu_targets_for_catalog(self.catalog), [])

    def test_list_shaped_map_is_supported(self):
        self.catalog.metadata = {
            "architectures_map": {
                "2025.06": ["x86_64/generic", "x86_64/amd/zen3"],
            }
        }
        self.catalog.save(update_fields=["metadata"])
        subtypes = [
            target["cpu_microarchitecture"]
            for target in cpu_targets_for_catalog(self.catalog)
        ]
        self.assertEqual(subtypes, ["amd/zen3", "generic"])

    def test_authenticated_user_can_list_cpu_targets(self):
        self.client.force_authenticate(self.fixture.owner)
        # Constance and the request transaction add queries around the catalog
        # read. The CPU list itself must not touch package, version, or target rows.
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        catalog_reads = [
            query
            for query in queries.captured_queries
            if "marketplace_softwarecatalog" in query["sql"]
        ]
        scanned_tables = [
            query
            for query in queries.captured_queries
            if any(
                table in query["sql"]
                for table in (
                    "marketplace_softwarepackage",
                    "marketplace_softwareversion",
                    "marketplace_softwaretarget",
                )
            )
        ]
        # One read collects the catalogs the caller may see, one reads this one.
        self.assertEqual(len(catalog_reads), 2)
        self.assertEqual(scanned_tables, [])
        sapphire = next(
            row
            for row in response.data
            if row["full_arch"] == "x86_64/intel/sapphirerapids"
        )
        self.assertEqual(sapphire["cpu_family"], "x86_64")
        self.assertEqual(sapphire["cpu_microarchitecture"], "intel/sapphirerapids")
        self.assertNotIn(
            "x86_64/intel/haswell",
            [row["full_arch"] for row in response.data],
        )

    def test_anonymous_can_list_cpu_targets_when_offerings_are_public(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=False)
    def test_anonymous_cannot_list_cpu_targets_when_offerings_are_private(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@ddt
class SoftwareCatalogDiscoverTest(test.APITestCase):
    """Tests for the discover endpoint on SoftwareCatalogViewSet."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.url = factories.SoftwareCatalogFactory.get_list_url() + "discover/"

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2025.06",
    )
    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_spack_version",
        return_value="2026.01.15",
    )
    def test_staff_can_discover_versions(self, mock_spack, mock_eessi):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        eessi = next(e for e in response.data if e["name"] == "EESSI")
        spack = next(e for e in response.data if e["name"] == "Spack")

        self.assertEqual(eessi["latest_version"], "2025.06")
        self.assertFalse(eessi["existing"])
        self.assertIsNone(eessi["existing_version"])
        self.assertFalse(eessi["update_available"])

        self.assertEqual(spack["latest_version"], "2026.01.15")
        self.assertFalse(spack["existing"])

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2025.06",
    )
    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_spack_version",
        return_value="2026.01.15",
    )
    def test_discover_shows_existing_catalog_info(self, mock_spack, mock_eessi):
        # Create an existing EESSI catalog with an older version
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2024.01", catalog_type="binary_runtime"
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        eessi = next(e for e in response.data if e["name"] == "EESSI")
        self.assertTrue(eessi["existing"])
        self.assertEqual(eessi["existing_version"], "2024.01")
        self.assertTrue(eessi["update_available"])

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2025.06",
    )
    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_spack_version",
        return_value="2026.01.15",
    )
    def test_discover_update_available_false_when_latest_already_stored(
        self, mock_spack, mock_eessi
    ):
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2025.06", catalog_type="binary_runtime"
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        eessi = next(e for e in response.data if e["name"] == "EESSI")
        self.assertTrue(eessi["existing"])
        self.assertFalse(eessi["update_available"])

    @data("owner", "user", "customer_support", "admin", "manager")
    def test_non_staff_cannot_discover(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_cannot_discover(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        side_effect=Exception("Network error"),
    )
    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_spack_version",
        return_value="2026.01.15",
    )
    def test_discover_handles_detection_failure_gracefully(
        self, mock_spack, mock_eessi
    ):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        eessi = next(e for e in response.data if e["name"] == "EESSI")
        self.assertIsNone(eessi["latest_version"])
        self.assertFalse(eessi["update_available"])

        spack = next(e for e in response.data if e["name"] == "Spack")
        self.assertEqual(spack["latest_version"], "2026.01.15")


@ddt
class SoftwareCatalogImportTest(test.APITestCase):
    """Tests for the import_catalog action on SoftwareCatalogViewSet."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.url = factories.SoftwareCatalogFactory.get_list_url() + "import_catalog/"

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2026.06",
    )
    @patch.object(tasks.import_software_catalog, "delay")
    def test_staff_can_import_catalog(self, mock_delay, mock_detect):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, {"name": "EESSI"})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "importing")
        self.assertEqual(response.data["name"], "EESSI")
        self.assertEqual(response.data["version"], "2026.06")
        mock_delay.assert_called_once_with("EESSI", "binary_runtime")

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2026.06",
    )
    @patch.object(tasks.import_software_catalog, "delay")
    def test_import_same_version_fails(self, mock_delay, mock_detect):
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2026.06", catalog_type="binary_runtime"
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, {"name": "EESSI"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("2026.06", str(response.data))
        mock_delay.assert_not_called()

    @patch(
        "waldur_mastermind.marketplace.software_catalog.views.detect_eessi_version",
        return_value="2026.06",
    )
    @patch.object(tasks.import_software_catalog, "delay")
    def test_import_new_version_allowed_when_other_versions_exist(
        self, mock_delay, mock_detect
    ):
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )
        factories.SoftwareCatalogFactory(
            name="EESSI", version="2025.06", catalog_type="binary_runtime"
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, {"name": "EESSI"})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(response.data["version"], "2026.06")
        mock_delay.assert_called_once_with("EESSI", "binary_runtime")

    def test_import_unknown_catalog_fails(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, {"name": "Unknown"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data("owner", "user", "customer_support", "admin", "manager")
    def test_non_staff_cannot_import(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url, {"name": "EESSI"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_cannot_import(self):
        response = self.client.post(self.url, {"name": "EESSI"})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@ddt
class SoftwareCatalogUpdateTest(test.APITestCase):
    """Tests for the update_catalog action on SoftwareCatalogViewSet."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )
        self.url = (
            factories.SoftwareCatalogFactory.get_url(self.catalog) + "update_catalog/"
        )

    @patch.object(tasks.update_single_software_catalog, "delay")
    def test_staff_can_update_catalog(self, mock_delay):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "updating")
        self.assertEqual(response.data["catalog_uuid"], str(self.catalog.uuid))
        mock_delay.assert_called_once_with(self.catalog.uuid.hex)

    @patch.object(tasks.update_single_software_catalog, "delay")
    def test_update_unknown_loader_fails(self, mock_delay):
        catalog = factories.SoftwareCatalogFactory(
            name="CustomCatalog", version="1.0", catalog_type="binary_runtime"
        )
        url = factories.SoftwareCatalogFactory.get_url(catalog) + "update_catalog/"

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_delay.assert_not_called()

    @data("owner", "user", "customer_support", "admin", "manager")
    def test_non_staff_cannot_update(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_cannot_update(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class SoftwarePackageMultipleParentsTest(test.APITestCase):
    """Test that software packages can have multiple parent packages."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        self.parent_gtk3 = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GTK3", is_extension=False
        )
        self.parent_gtk4 = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GTK4", is_extension=False
        )
        self.extension = factories.SoftwarePackageFactory(
            catalog=self.catalog,
            name="adwaita-icon-theme",
            is_extension=True,
            parent_softwares=[self.parent_gtk3, self.parent_gtk4],
        )
        self.url = factories.SoftwarePackageFactory.get_list_url()

    def test_extension_has_two_parents(self):
        self.assertEqual(self.extension.parent_softwares.count(), 2)
        parent_names = set(
            self.extension.parent_softwares.values_list("name", flat=True)
        )
        self.assertEqual(parent_names, {"GTK3", "GTK4"})

    def test_filter_by_either_parent_returns_extension(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(
            self.url + f"?parent_software_uuid={self.parent_gtk3.uuid.hex}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertIn("adwaita-icon-theme", names)

        response = self.client.get(
            self.url + f"?parent_software_uuid={self.parent_gtk4.uuid.hex}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertIn("adwaita-icon-theme", names)

    def test_api_response_contains_parent_list(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.SoftwarePackageFactory.get_url(self.extension)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        parent_softwares = response.data["parent_softwares"]
        self.assertEqual(len(parent_softwares), 2)
        parent_names = {p["name"] for p in parent_softwares}
        self.assertEqual(parent_names, {"GTK3", "GTK4"})

    def test_both_parents_show_extension_count(self):
        self.client.force_authenticate(self.fixture.staff)

        url = factories.SoftwarePackageFactory.get_url(self.parent_gtk3)
        response = self.client.get(url)
        self.assertEqual(response.data["extension_count"], 1)

        url = factories.SoftwarePackageFactory.get_url(self.parent_gtk4)
        response = self.client.get(url)
        self.assertEqual(response.data["extension_count"], 1)


class SoftwarePackageGPUFilterTest(test.APITestCase):
    """Test GPU-related filters for software packages, versions, and targets."""

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")

        # Package with GPU support
        self.gpu_package = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GROMACS"
        )
        gpu_version = factories.SoftwareVersionFactory(
            package=self.gpu_package, version="2024.4"
        )
        factories.SoftwareTargetFactory(
            version=gpu_version,
            target_name="x86_64",
            target_subtype="generic",
            metadata={
                "full_arch": "x86_64/generic",
                "gpu_arch": {
                    "x86_64/generic": ["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"],
                },
            },
            gpu_architectures=["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"],
        )

        # Package without GPU support
        self.cpu_package = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="OpenBLAS"
        )
        cpu_version = factories.SoftwareVersionFactory(
            package=self.cpu_package, version="0.3.24"
        )
        factories.SoftwareTargetFactory(
            version=cpu_version,
            target_name="x86_64",
            target_subtype="generic",
            metadata={"full_arch": "x86_64/generic", "gpu_arch": {}},
            gpu_architectures=[],
        )

        self.pkg_url = factories.SoftwarePackageFactory.get_list_url()
        self.ver_url = factories.SoftwareVersionFactory.get_list_url()
        self.tgt_url = factories.SoftwareTargetFactory.get_list_url()

    def test_filter_packages_has_gpu_true(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.pkg_url + "?has_gpu=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"GROMACS"})

    def test_filter_packages_has_gpu_false(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.pkg_url + "?has_gpu=false")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"OpenBLAS"})

    def test_filter_packages_by_gpu_arch(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.pkg_url + "?gpu_arch=nvidia/cc90")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertEqual(names, {"GROMACS"})

    def test_filter_packages_by_nonexistent_gpu_arch(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.pkg_url + "?gpu_arch=amd/gfx900")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_versions_has_gpu_true(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.ver_url + "?has_gpu=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"2024.4"})

    def test_filter_versions_by_gpu_arch(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.ver_url + "?gpu_arch=nvidia/cc70")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        versions = {v["version"] for v in response.data}
        self.assertEqual(versions, {"2024.4"})

    def test_filter_targets_has_gpu_true(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.tgt_url + "?has_gpu=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_filter_targets_by_gpu_arch(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.tgt_url + "?gpu_arch=nvidia/cc80")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)


class SoftwarePackageMixedGPUFilterTest(test.APITestCase):
    """Regression tests for has_gpu filter with mixed CPU and CUDA builds.

    EESSI packages like GROMACS expose multiple module_version rows per package:
    several CPU-only versions (empty gpu_architectures) and one CUDA build.
    has_gpu=true must match when *any* target has GPU, not only when *all* do.
    """

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        self.pkg_url = factories.SoftwarePackageFactory.get_list_url()
        self.ver_url = factories.SoftwareVersionFactory.get_list_url()

        self.mixed_package = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GROMACS"
        )
        cpu_version = factories.SoftwareVersionFactory(
            package=self.mixed_package,
            version="2024.4",
            module_version="2024.4-foss-2023b",
        )
        factories.SoftwareTargetFactory(
            version=cpu_version,
            target_name="x86_64",
            target_subtype="generic",
            gpu_architectures=[],
        )
        cuda_version = factories.SoftwareVersionFactory(
            package=self.mixed_package,
            version="2024.4",
            module_version="2024.4-foss-2023b-CUDA-12.4.0",
        )
        factories.SoftwareTargetFactory(
            version=cuda_version,
            target_name="x86_64",
            target_subtype="generic",
            gpu_architectures=["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"],
        )

    def test_filter_packages_has_gpu_true_includes_mixed_cpu_and_cuda_builds(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.pkg_url + "?has_gpu=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = {pkg["name"] for pkg in response.data}
        self.assertIn("GROMACS", names)

    def test_filter_versions_has_gpu_true_includes_only_cuda_build(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.ver_url + f"?package_uuid={self.mixed_package.uuid.hex}&has_gpu=true"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        module_versions = {v["module_version"] for v in response.data}
        self.assertEqual(module_versions, {"2024.4-foss-2023b-CUDA-12.4.0"})
