from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.software_catalog import software_modules

from . import factories

ZEN3 = "/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/amd/zen3"
GENERIC = "/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/generic"


class VersionSortKeyTest(test.APITestCase):
    def test_numbers_compare_numerically(self):
        self.assertGreater(
            software_modules.version_sort_key("2024.10"),
            software_modules.version_sort_key("2024.9"),
        )

    def test_non_pep440_versions_are_ordered(self):
        self.assertGreater(
            software_modules.version_sort_key("2023b"),
            software_modules.version_sort_key("2023a"),
        )


class SoftwareModuleResolveTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory()
        self.catalog = factories.SoftwareCatalogFactory(name="EESSI", version="2023.06")
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=self.catalog
        )
        self.gromacs = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="GROMACS"
        )
        self.version = factories.SoftwareVersionFactory(
            package=self.gromacs,
            version="2024.1",
            module_version="2024.1-foss-2023b",
            metadata={
                "toolchain": {"name": "foss", "version": "2023b"},
                "required_modules": [
                    {"module_name": "foss", "module_version": "2023b"},
                ],
            },
        )
        self.zen3_target = factories.SoftwareTargetFactory(
            version=self.version,
            target_name="x86_64",
            target_subtype="amd/zen3",
            location=ZEN3,
        )
        factories.SoftwareTargetFactory(
            version=self.version,
            target_name="x86_64",
            target_subtype="generic",
            location=GENERIC,
        )
        self.url = factories.SoftwareVersionFactory.get_list_url("resolve")
        self.client.force_authenticate(self.fixture.user)

    def resolve(self, *modules, **params):
        return self.client.post(
            self.url,
            {"offering_uuid": self.offering.uuid.hex, "modules": modules, **params},
            format="json",
        )

    def test_module_is_matched_on_package_name_and_module_version(self):
        response = self.resolve("GROMACS/2024.1-foss-2023b")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [item] = response.data
        self.assertEqual(item["module"], "GROMACS/2024.1-foss-2023b")
        version = item["version"]
        self.assertEqual(version["uuid"], self.version.uuid.hex)
        self.assertEqual(version["package_name"], "GROMACS")
        self.assertEqual(version["package_uuid"], self.gromacs.uuid.hex)
        self.assertEqual(version["catalog_name"], "EESSI")
        self.assertEqual(version["catalog_version"], "2023.06")
        self.assertEqual(version["toolchain"], {"name": "foss", "version": "2023b"})
        self.assertEqual(
            version["required_modules"],
            [{"module_name": "foss", "module_version": "2023b"}],
        )
        self.assertIsNone(version["target"])
        self.assertFalse(version["has_gpu_build"])
        self.assertEqual(version["newer_versions"], [])

    def test_module_falls_back_to_version(self):
        spack_version = factories.SoftwareVersionFactory(
            package=self.gromacs, version="2023.3", module_version=""
        )

        [item] = self.resolve("GROMACS/2023.3").data

        self.assertEqual(item["version"]["uuid"], spack_version.uuid.hex)

    def test_version_fallback_prefers_version_without_module_version(self):
        factories.SoftwareVersionFactory(
            package=self.gromacs,
            version="2023.3",
            module_version="2023.3-CUDA-12.1.1",
        )
        plain = factories.SoftwareVersionFactory(
            package=self.gromacs, version="2023.3", module_version=""
        )

        [item] = self.resolve("GROMACS/2023.3").data

        self.assertEqual(item["version"]["uuid"], plain.uuid.hex)

    def test_module_version_match_beats_version_match(self):
        factories.SoftwareVersionFactory(
            package=self.gromacs, version="2024.1-foss-2023b", module_version="other"
        )

        [item] = self.resolve("GROMACS/2024.1-foss-2023b").data

        self.assertEqual(item["version"]["uuid"], self.version.uuid.hex)

    def test_newest_linked_catalog_wins(self):
        newer_catalog = factories.SoftwareCatalogFactory(
            name="EESSI", version="2025.06"
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=newer_catalog
        )
        newer_version = factories.SoftwareVersionFactory(
            package=factories.SoftwarePackageFactory(
                catalog=newer_catalog, name="GROMACS"
            ),
            version="2024.1",
            module_version="2024.1-foss-2023b",
        )

        [item] = self.resolve("GROMACS/2024.1-foss-2023b").data

        self.assertEqual(item["version"]["uuid"], newer_version.uuid.hex)
        self.assertEqual(item["version"]["catalog_version"], "2025.06")

    def test_build_selects_the_catalog_it_belongs_to(self):
        newer_catalog = factories.SoftwareCatalogFactory(
            name="EESSI", version="2025.06"
        )
        factories.OfferingSoftwareCatalogFactory(
            offering=self.offering, catalog=newer_catalog
        )
        newer_version = factories.SoftwareVersionFactory(
            package=factories.SoftwarePackageFactory(
                catalog=newer_catalog, name="GROMACS"
            ),
            version="2024.1",
            module_version="2024.1-foss-2023b",
        )
        factories.SoftwareTargetFactory(
            version=newer_version,
            target_name="x86_64",
            target_subtype="amd/zen4",
            location="/cvmfs/software.eessi.io/versions/2025.06/software/linux/x86_64/amd/zen4",
        )

        [item] = self.resolve("GROMACS/2024.1-foss-2023b", build=ZEN3).data

        self.assertEqual(item["version"]["uuid"], self.version.uuid.hex)
        self.assertEqual(item["version"]["catalog_version"], "2023.06")
        self.assertEqual(item["version"]["target"]["uuid"], self.zen3_target.uuid.hex)

    def test_unknown_and_malformed_names_are_returned_unmatched(self):
        response = self.resolve(
            "Unknown/1.0",
            "GROMACS/2024.1-foss-2023b",
            "GROMACS",
            "GROMACS/9.9",
            "",
            "X/" + "1" * 400,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(item["module"], item["version"] is None) for item in response.data],
            [
                ("Unknown/1.0", True),
                ("GROMACS/2024.1-foss-2023b", False),
                ("GROMACS", True),
                ("GROMACS/9.9", True),
                ("", True),
                ("X/" + "1" * 400, True),
            ],
        )

    def test_duplicates_are_returned_once(self):
        response = self.resolve(
            "GROMACS/2024.1-foss-2023b", "GROMACS/2024.1-foss-2023b"
        )

        self.assertEqual(len(response.data), 1)

    def test_catalogs_not_linked_to_offering_are_not_searched(self):
        other_catalog = factories.SoftwareCatalogFactory(name="Spack", version="1.0")
        factories.SoftwareVersionFactory(
            package=factories.SoftwarePackageFactory(
                catalog=other_catalog, name="LAMMPS"
            ),
            version="2Aug2023",
            module_version="2Aug2023-foss-2023a-kokkos",
        )

        [item] = self.resolve("LAMMPS/2Aug2023-foss-2023a-kokkos").data

        self.assertIsNone(item["version"])

    def test_offering_without_linked_catalogs_matches_nothing(self):
        other_offering = factories.OfferingFactory()

        response = self.client.post(
            self.url,
            {
                "offering_uuid": other_offering.uuid.hex,
                "modules": ["GROMACS/2024.1-foss-2023b"],
            },
            format="json",
        )

        self.assertIsNone(response.data[0]["version"])

    def test_extension_packages_are_not_matched(self):
        extension = factories.SoftwarePackageFactory(
            catalog=self.catalog, name="numpy", is_extension=True
        )
        factories.SoftwareVersionFactory(
            package=extension, version="1.26.0", module_version="1.26.0"
        )

        [item] = self.resolve("numpy/1.26.0").data

        self.assertIsNone(item["version"])

    def test_target_matches_build_subdirectory(self):
        [item] = self.resolve("GROMACS/2024.1-foss-2023b", build="x86_64/amd/zen3").data

        self.assertEqual(item["version"]["target"]["uuid"], self.zen3_target.uuid.hex)
        self.assertEqual(item["version"]["target"]["location"], ZEN3)

    def test_target_matches_full_build_location(self):
        [item] = self.resolve("GROMACS/2024.1-foss-2023b", build=ZEN3).data

        self.assertEqual(item["version"]["target"]["uuid"], self.zen3_target.uuid.hex)

    def test_target_is_null_when_build_has_no_target(self):
        [item] = self.resolve(
            "GROMACS/2024.1-foss-2023b", build="aarch64/neoverse_v1"
        ).data

        self.assertIsNotNone(item["version"])
        self.assertIsNone(item["version"]["target"])

    def test_partial_path_segment_does_not_match_build(self):
        # A build matches whole trailing path segments, never part of one.
        [item] = self.resolve("GROMACS/2024.1-foss-2023b", build="en3").data

        self.assertIsNone(item["version"]["target"])

    def test_gpu_build_of_another_version_is_reported(self):
        cuda_version = factories.SoftwareVersionFactory(
            package=self.gromacs,
            version="2024.1",
            module_version="2024.1-foss-2023b-CUDA-12.4.0",
        )
        factories.SoftwareTargetFactory(
            version=cuda_version, gpu_architectures=["nvidia/cc90"]
        )

        [item] = self.resolve("GROMACS/2024.1-foss-2023b").data

        self.assertTrue(item["version"]["has_gpu_build"])

    def test_newer_versions_are_listed_newest_first(self):
        factories.SoftwareVersionFactory(
            package=self.gromacs, version="2023.3", module_version="2023.3-foss-2023a"
        )
        factories.SoftwareVersionFactory(
            package=self.gromacs, version="2024.1", module_version="2024.1-foss-2023a"
        )
        factories.SoftwareVersionFactory(
            package=self.gromacs, version="2024.4", module_version="2024.4-foss-2023b"
        )
        factories.SoftwareVersionFactory(
            package=self.gromacs, version="2024.10", module_version="2024.10-foss-2024a"
        )

        [item] = self.resolve("GROMACS/2024.1-foss-2023b").data

        self.assertEqual(
            [entry["module_version"] for entry in item["version"]["newer_versions"]],
            ["2024.10-foss-2024a", "2024.4-foss-2023b"],
        )

    def test_number_of_queries_does_not_grow_with_modules(self):
        def count_queries(count):
            modules = []
            for index in range(count):
                package = factories.SoftwarePackageFactory(catalog=self.catalog)
                version = factories.SoftwareVersionFactory(
                    package=package, version="1.0", module_version=f"1.0-{index}"
                )
                factories.SoftwareTargetFactory(
                    version=version,
                    target_name="x86_64",
                    target_subtype="amd/zen3",
                    gpu_architectures=["nvidia/cc90"],
                )
                modules.append(f"{package.name}/1.0-{index}")
            modules.append("Unknown/1.0")
            with CaptureQueriesContext(connection) as queries:
                response = self.resolve(*modules, build="x86_64/amd/zen3")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertTrue(all(item["version"] for item in response.data[:-1]))
            self.assertTrue(
                all(item["version"]["target"] for item in response.data[:-1])
            )
            return len(queries)

        # The first request also pays for one-off lookups (user, configuration).
        self.resolve("GROMACS/2024.1-foss-2023b")
        self.assertEqual(count_queries(2), count_queries(20))

    def test_200_modules_resolve_in_one_request(self):
        modules = ["GROMACS/2024.1-foss-2023b"] + [
            f"Unknown/{index}" for index in range(199)
        ]

        response = self.resolve(*modules)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 200)

    def test_more_than_200_modules_are_rejected(self):
        response = self.resolve(*[f"Unknown/{index}" for index in range(201)])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_module_is_required(self):
        response = self.client.post(
            self.url, {"offering_uuid": self.offering.uuid.hex}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_offering_is_rejected(self):
        response = self.client.post(
            self.url,
            {
                "offering_uuid": factories.OfferingFactory.build().uuid.hex,
                "modules": ["GROMACS/2024.1-foss-2023b"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _make_offering_private(self):
        self.offering.shared = False
        self.offering.state = models.Offering.States.DRAFT
        self.offering.save()

    def test_private_offering_reads_like_an_unknown_one(self):
        self._make_offering_private()
        unknown = factories.OfferingFactory.build().uuid.hex

        response = self.resolve("GROMACS/2024.1-foss-2023b")
        unknown_response = self.client.post(
            self.url,
            {"offering_uuid": unknown, "modules": ["GROMACS/2024.1-foss-2023b"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(response.data["offering_uuid"][0]),
            str(unknown_response.data["offering_uuid"][0]).replace(
                unknown, self.offering.uuid.hex
            ),
        )

    def test_private_offering_resolves_for_its_organization_and_managers(self):
        self._make_offering_private()
        owner = fixtures.CustomerFixture()
        self.offering.customer = owner.customer
        self.offering.save()
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)

        for user in (owner.owner, manager, self.fixture.staff):
            self.client.force_authenticate(user)
            response = self.resolve("GROMACS/2024.1-foss-2023b")
            self.assertEqual(response.status_code, status.HTTP_200_OK, user)
            self.assertEqual(response.data[0]["version"]["uuid"], self.version.uuid.hex)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=False)
    def test_non_staff_user_can_resolve_when_offerings_are_private(self):
        # resolve is a POST, which the viewset otherwise limits to staff.
        response = self.resolve("GROMACS/2024.1-foss-2023b")

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
    def test_anonymous_can_resolve_when_offerings_are_public(self):
        self.client.force_authenticate(None)

        response = self.resolve("GROMACS/2024.1-foss-2023b")

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=False)
    def test_anonymous_cannot_resolve_when_offerings_are_private(self):
        self.client.force_authenticate(None)

        response = self.resolve("GROMACS/2024.1-foss-2023b")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
