from ddt import data, ddt
from rest_framework import status, test

from waldur_core.core.models import NAME_LENGTH
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure import models
from waldur_core.structure.presets import SCIENCE_DOMAIN_PRESETS
from waldur_core.structure.tests import factories, fixtures

PRESETS_URL = factories.ScienceDomainFactory.get_list_url() + "presets/"
LOAD_PRESET_URL = factories.ScienceDomainFactory.get_list_url() + "load_preset/"


@ddt
class ScienceDomainListTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.url = factories.ScienceDomainFactory.get_list_url()
        self.initial_count = models.ScienceDomain.objects.count()
        self.domain1 = factories.ScienceDomainFactory(name="Test Domain A")
        self.domain2 = factories.ScienceDomainFactory(name="Test Domain B")

    @data("staff", "user", None)
    def test_user_can_list_science_domains(self, user):
        if user:
            self.client.force_authenticate(user=getattr(self.fixture, user))

        response = self.client.get(self.url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), self.initial_count + 2)

    def test_filter_by_name(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.get(self.url, data={"name": "Test Domain A"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.domain1.uuid.hex)

    def test_subdomains_count_is_returned(self):
        self.client.force_authenticate(user=self.fixture.staff)
        factories.ScienceSubDomainFactory(domain=self.domain1)
        factories.ScienceSubDomainFactory(domain=self.domain1)
        response = self.client.get(self.url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        domain_data = next(
            item for item in response.data if item["uuid"] == self.domain1.uuid.hex
        )
        self.assertEqual(domain_data["subdomains_count"], 2)


@ddt
class ScienceDomainCRUDTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.url = factories.ScienceDomainFactory.get_list_url()

    def test_staff_can_create(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(self.url, {"name": "New Domain"})
        self.assertEqual(status.HTTP_201_CREATED, response.status_code)
        self.assertTrue(models.ScienceDomain.objects.filter(name="New Domain").exists())

    def test_non_staff_cannot_create(self):
        self.client.force_authenticate(user=self.fixture.owner)
        response = self.client.post(self.url, {"name": "New Domain"})
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)

    def test_staff_can_update(self):
        self.client.force_authenticate(user=self.fixture.staff)
        domain = factories.ScienceDomainFactory()
        url = factories.ScienceDomainFactory.get_url(domain)
        response = self.client.patch(url, {"name": "Updated Name"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        domain.refresh_from_db()
        self.assertEqual(domain.name, "Updated Name")

    def test_staff_can_describe_a_domain(self):
        self.client.force_authenticate(user=self.fixture.staff)
        domain = factories.ScienceDomainFactory()
        url = factories.ScienceDomainFactory.get_url(domain)
        response = self.client.patch(url, {"description": "Stars and galaxies"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["description"], "Stars and galaxies")
        domain.refresh_from_db()
        self.assertEqual(domain.description, "Stars and galaxies")

    def test_non_staff_cannot_describe_a_domain(self):
        self.client.force_authenticate(user=self.fixture.owner)
        domain = factories.ScienceDomainFactory()
        url = factories.ScienceDomainFactory.get_url(domain)
        response = self.client.patch(url, {"description": "Stars and galaxies"})
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)
        domain.refresh_from_db()
        self.assertEqual(domain.description, "")

    def test_staff_can_delete(self):
        self.client.force_authenticate(user=self.fixture.staff)
        domain = factories.ScienceDomainFactory()
        url = factories.ScienceDomainFactory.get_url(domain)
        response = self.client.delete(url)
        self.assertEqual(status.HTTP_204_NO_CONTENT, response.status_code)
        self.assertFalse(models.ScienceDomain.objects.filter(pk=domain.pk).exists())

    def test_non_staff_cannot_delete(self):
        self.client.force_authenticate(user=self.fixture.owner)
        domain = factories.ScienceDomainFactory()
        url = factories.ScienceDomainFactory.get_url(domain)
        response = self.client.delete(url)
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)


class ScienceSubDomainQueryTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.client.force_authenticate(user=self.fixture.user)
        self.url = factories.ScienceSubDomainFactory.get_list_url()
        self.physics = factories.ScienceDomainFactory(
            code="PX",
            name="Matter",
            description="Particle, nuclear and plasma physics",
        )
        self.biology = factories.ScienceDomainFactory(
            code="BX", name="Life", description="Molecules and cells"
        )
        self.lattice = factories.ScienceSubDomainFactory(
            code="PX_1", name="Lattice dynamics", domain=self.physics
        )
        self.optics = factories.ScienceSubDomainFactory(
            code="PX_2", name="Quantum optics", domain=self.physics
        )
        self.cells = factories.ScienceSubDomainFactory(
            code="BX_1", name="Cell biology", domain=self.biology
        )

    def found(self, query):
        response = self.client.get(self.url, {"query": query})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        return {row["code"] for row in response.data}

    def test_query_matches_the_sub_domain_name(self):
        self.assertEqual(self.found("LATTICE"), {"PX_1"})

    def test_query_matches_the_sub_domain_code(self):
        self.assertEqual(self.found("px_2"), {"PX_2"})

    def test_query_matches_the_domain_description(self):
        self.assertEqual(self.found("plasma"), {"PX_1", "PX_2"})

    def test_query_matches_the_domain_code_and_name(self):
        self.assertEqual(self.found("BX"), {"BX_1"})
        self.assertEqual(self.found("life"), {"BX_1"})

    def test_every_word_of_the_query_must_match(self):
        self.assertEqual(self.found("plasma optics"), {"PX_2"})
        self.assertEqual(self.found("plasma cell"), set())

    def test_blank_query_filters_nothing(self):
        self.assertEqual(self.found(" "), {"PX_1", "PX_2", "BX_1"})


@ddt
class ScienceSubDomainListTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.domain = factories.ScienceDomainFactory(name="Test Physics")
        self.sub1 = factories.ScienceSubDomainFactory(
            name="Astrophysics", domain=self.domain
        )
        self.sub2 = factories.ScienceSubDomainFactory(
            name="Plasma Physics", domain=self.domain
        )
        self.url = factories.ScienceSubDomainFactory.get_list_url()

    @data("staff", "user", None)
    def test_user_can_list_science_sub_domains(self, user):
        if user:
            self.client.force_authenticate(user=getattr(self.fixture, user))

        response = self.client.get(self.url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 2)

    def test_filter_by_domain_uuid(self):
        other_domain = factories.ScienceDomainFactory(name="Other Test")
        factories.ScienceSubDomainFactory(name="Others", domain=other_domain)
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.get(self.url, data={"domain_uuid": self.domain.uuid.hex})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 2)

    def test_filter_by_domain_name(self):
        other_domain = factories.ScienceDomainFactory(name="Life Science Test")
        factories.ScienceSubDomainFactory(name="Biology", domain=other_domain)
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.get(self.url, data={"domain_name": "Test Physics"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 2)

    def test_order_by_domain_name(self):
        other_domain = factories.ScienceDomainFactory(name="Astronomy Test")
        other = factories.ScienceSubDomainFactory(name="Zodiacal", domain=other_domain)
        self.client.force_authenticate(user=self.fixture.staff)
        for o, first in (("domain_name", other), ("-domain_name", None)):
            response = self.client.get(self.url, data={"o": o})
            self.assertEqual(status.HTTP_200_OK, response.status_code)
            uuids = [row["uuid"] for row in response.data]
            if first:
                self.assertEqual(uuids[0], first.uuid.hex)
            else:
                self.assertEqual(uuids[-1], other.uuid.hex)

    def test_domain_info_in_response(self):
        self.client.force_authenticate(user=self.fixture.staff)
        url = factories.ScienceSubDomainFactory.get_url(self.sub1)
        response = self.client.get(url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(str(response.data["domain_uuid"]), self.domain.uuid.hex)
        self.assertEqual(response.data["domain_name"], "Test Physics")


@ddt
class ScienceSubDomainCRUDTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.domain = factories.ScienceDomainFactory()
        self.url = factories.ScienceSubDomainFactory.get_list_url()

    def test_staff_can_create(self):
        self.client.force_authenticate(user=self.fixture.staff)
        domain_url = factories.ScienceDomainFactory.get_url(self.domain)
        response = self.client.post(
            self.url, {"name": "New SubDomain", "domain": domain_url}
        )
        self.assertEqual(status.HTTP_201_CREATED, response.status_code)
        self.assertTrue(
            models.ScienceSubDomain.objects.filter(name="New SubDomain").exists()
        )

    def test_non_staff_cannot_create(self):
        self.client.force_authenticate(user=self.fixture.owner)
        domain_url = factories.ScienceDomainFactory.get_url(self.domain)
        response = self.client.post(
            self.url, {"name": "New SubDomain", "domain": domain_url}
        )
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)

    def test_staff_can_delete(self):
        self.client.force_authenticate(user=self.fixture.staff)
        sub = factories.ScienceSubDomainFactory(domain=self.domain)
        url = factories.ScienceSubDomainFactory.get_url(sub)
        response = self.client.delete(url)
        self.assertEqual(status.HTTP_204_NO_CONTENT, response.status_code)
        self.assertFalse(models.ScienceSubDomain.objects.filter(pk=sub.pk).exists())

    def test_cascade_delete_removes_subdomains(self):
        sub = factories.ScienceSubDomainFactory(domain=self.domain)
        self.domain.delete()
        self.assertFalse(models.ScienceSubDomain.objects.filter(pk=sub.pk).exists())


class ProjectScienceSubDomainTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_PROJECT)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT)
        self.domain = factories.ScienceDomainFactory(name="Physics")
        self.sub_domain = factories.ScienceSubDomainFactory(
            name="Astrophysics", domain=self.domain
        )

    def test_assign_science_sub_domain_on_project_create(self):
        self.client.force_authenticate(user=self.fixture.owner)
        url = factories.ProjectFactory.get_list_url()
        response = self.client.post(
            url,
            {
                "name": "Test Project",
                "customer": factories.CustomerFactory.get_url(self.fixture.customer),
                "science_sub_domain": self.sub_domain.uuid.hex,
            },
        )
        self.assertEqual(status.HTTP_201_CREATED, response.status_code)
        self.assertEqual(
            str(response.data["science_sub_domain"]), self.sub_domain.uuid.hex
        )
        self.assertEqual(response.data["science_sub_domain_name"], "Astrophysics")
        self.assertEqual(
            str(response.data["science_domain_uuid"]), self.domain.uuid.hex
        )
        self.assertEqual(response.data["science_domain_name"], "Physics")

    def test_update_science_sub_domain_on_project(self):
        self.client.force_authenticate(user=self.fixture.owner)
        url = factories.ProjectFactory.get_url(self.fixture.project)
        response = self.client.patch(
            url, {"science_sub_domain": self.sub_domain.uuid.hex}
        )
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.fixture.project.refresh_from_db()
        self.assertEqual(self.fixture.project.science_sub_domain, self.sub_domain)

    def test_clear_science_sub_domain(self):
        self.fixture.project.science_sub_domain = self.sub_domain
        self.fixture.project.save()
        self.client.force_authenticate(user=self.fixture.owner)
        url = factories.ProjectFactory.get_url(self.fixture.project)
        response = self.client.patch(url, {"science_sub_domain": None})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.fixture.project.refresh_from_db()
        self.assertIsNone(self.fixture.project.science_sub_domain)

    def test_filter_projects_by_science_domain(self):
        self.fixture.project.science_sub_domain = self.sub_domain
        self.fixture.project.save()
        self.client.force_authenticate(user=self.fixture.staff)
        url = factories.ProjectFactory.get_list_url()
        response = self.client.get(
            url, data={"science_domain_uuid": self.domain.uuid.hex}
        )
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.fixture.project.uuid.hex)

    def test_filter_projects_by_science_sub_domain(self):
        self.fixture.project.science_sub_domain = self.sub_domain
        self.fixture.project.save()
        self.client.force_authenticate(user=self.fixture.staff)
        url = factories.ProjectFactory.get_list_url()
        response = self.client.get(
            url, data={"science_sub_domain_uuid": self.sub_domain.uuid.hex}
        )
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(len(response.data), 1)

    def test_set_null_on_subdomain_delete(self):
        self.fixture.project.science_sub_domain = self.sub_domain
        self.fixture.project.save()
        self.sub_domain.delete()
        self.fixture.project.refresh_from_db()
        self.assertIsNone(self.fixture.project.science_sub_domain)


class ScienceDomainPresetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()

    def test_staff_can_list_presets(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.get(PRESETS_URL)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        names = [p["name"] for p in response.data]
        self.assertIn("cscs", names)
        self.assertIn("oecd_fos_2007", names)
        self.assertIn("erc", names)

    def test_staff_can_load_cscs_preset(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 7)
        self.assertEqual(response.data["created_subdomains"], 24)
        self.assertEqual(models.ScienceDomain.objects.count(), 7)
        self.assertEqual(models.ScienceSubDomain.objects.count(), 24)

    def test_staff_can_load_oecd_preset(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "oecd_fos_2007"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 6)
        self.assertEqual(response.data["created_subdomains"], 43)

    def test_load_preset_is_idempotent(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 0)
        self.assertEqual(response.data["created_subdomains"], 0)
        self.assertEqual(response.data["skipped_domains"], 7)
        self.assertEqual(response.data["skipped_subdomains"], 24)
        self.assertEqual(response.data["conflicts"], [])

    def test_oecd_preset_adds_nothing_under_cscs_domains(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        before = set(
            models.ScienceSubDomain.objects.values_list("uuid", "name", "domain_id")
        )
        response = self.client.post(LOAD_PRESET_URL, {"preset": "oecd_fos_2007"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            set(
                models.ScienceSubDomain.objects.values_list("uuid", "name", "domain_id")
            ),
            before,
        )
        self.assertEqual(response.data["created_domains"], 0)
        self.assertEqual(response.data["created_subdomains"], 0)
        self.assertEqual(response.data["skipped_domains"], 6)
        self.assertEqual(response.data["skipped_subdomains"], 43)

    def test_domains_whose_code_has_another_name_are_reported(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        response = self.client.post(LOAD_PRESET_URL, {"preset": "oecd_fos_2007"})
        self.assertEqual(
            [conflict["code"] for conflict in response.data["conflicts"]],
            ["1", "2", "3", "4", "5", "6"],
        )
        self.assertEqual(
            response.data["conflicts"][0],
            {
                "code": "1",
                "existing_name": "Physics",
                "existing_domain_code": None,
                "existing_domain_name": None,
                "preset_name": "Natural Sciences",
            },
        )

    def test_domains_already_loaded_are_listed_apart_from_the_conflicts(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        models.ScienceDomain.objects.filter(code="1").update(name="Ours")
        models.ScienceSubDomain.objects.filter(code="2.1").delete()
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            [conflict["code"] for conflict in response.data["conflicts"]], ["1"]
        )
        self.assertEqual(
            [domain["code"] for domain in response.data["already_loaded"]],
            ["2", "3", "4", "5", "6", "7"],
        )
        self.assertEqual(
            response.data["already_loaded"][0],
            {
                "code": "2",
                "name": "Chemistry & Materials",
                "loaded_subdomains_count": 4,
            },
        )

    def test_new_domains_are_not_listed_as_already_loaded(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["already_loaded"], [])

    def test_conflicting_sub_domain_is_not_counted_as_already_loaded(self):
        factories.ScienceDomainFactory(code="1", name="Physics")
        other = factories.ScienceDomainFactory(code="X", name="Other")
        factories.ScienceSubDomainFactory(domain=other, code="1.1", name="Theirs")
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            response.data["already_loaded"],
            [{"code": "1", "name": "Physics", "loaded_subdomains_count": 0}],
        )

    def test_domain_with_the_same_code_and_name_gets_its_missing_sub_domains(self):
        own = factories.ScienceDomainFactory(code="1", name=" physics")
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["conflicts"], [])
        self.assertEqual(response.data["created_domains"], 6)
        self.assertEqual(
            set(own.subdomains.values_list("code", flat=True)), {"1.1", "1.2", "1.3"}
        )

    def test_domain_is_matched_by_name_among_several_with_its_code(self):
        other = factories.ScienceDomainFactory(code="1", name="Natural Sciences")
        own = factories.ScienceDomainFactory(code="1", name="Physics")
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["conflicts"], [])
        self.assertEqual(own.subdomains.count(), 3)
        self.assertEqual(other.subdomains.count(), 0)

    def test_cscs_preset_after_oecd_adds_only_the_domain_with_a_free_code(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "oecd_fos_2007"})
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 1)
        self.assertEqual(response.data["created_subdomains"], 1)
        self.assertEqual(
            [conflict["code"] for conflict in response.data["conflicts"]],
            ["1", "2", "3", "4", "5", "6"],
        )

    def test_sub_domains_whose_code_is_under_another_domain_are_reported(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        models.ScienceDomain.objects.filter(code="1").update(code="P1")
        own = factories.ScienceDomainFactory(code="1", name="Natural Sciences")
        response = self.client.post(LOAD_PRESET_URL, {"preset": "oecd_fos_2007"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            set(own.subdomains.values_list("code", flat=True)),
            {"1.4", "1.5", "1.6", "1.7"},
        )
        self.assertEqual(
            [conflict["code"] for conflict in response.data["conflicts"]],
            ["1.1", "1.2", "1.3", "2", "3", "4", "5", "6"],
        )
        self.assertEqual(
            response.data["conflicts"][0],
            {
                "code": "1.1",
                "existing_name": models.ScienceSubDomain.objects.get(code="1.1").name,
                "existing_domain_code": "P1",
                "existing_domain_name": "Physics",
                "preset_name": "Mathematics",
            },
        )
        self.assertEqual(response.data["created_subdomains"], 4)
        self.assertEqual(response.data["skipped_subdomains"], 39)

    def test_sub_domain_code_held_several_times_is_reported_once(self):
        other = factories.ScienceDomainFactory(code="X", name="Other")
        for name in ("First", "Second"):
            factories.ScienceSubDomainFactory(domain=other, code="1.1", name=name)
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            [conflict["code"] for conflict in response.data["conflicts"]], ["1.1"]
        )

    def test_sub_domain_of_the_preset_domain_is_no_conflict_if_held_elsewhere_too(self):
        other = factories.ScienceDomainFactory(code="X", name="Other")
        factories.ScienceSubDomainFactory(domain=other, code="1.1", name="A first")
        own = factories.ScienceDomainFactory(code="1", name="Physics")
        factories.ScienceSubDomainFactory(domain=own, code="1.1", name="Z last")
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["conflicts"], [])
        self.assertEqual(
            response.data["already_loaded"][0]["loaded_subdomains_count"], 1
        )

    def test_sub_domains_already_under_another_presets_domain_are_left_there(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        physics = models.ScienceDomain.objects.get(code="1")
        factories.ScienceSubDomainFactory(
            domain=physics, code="1.4", name="Chemical sciences"
        )
        before = set(
            models.ScienceSubDomain.objects.values_list("uuid", "name", "domain_id")
        )
        for preset in ("oecd_fos_2007", "cscs"):
            response = self.client.post(LOAD_PRESET_URL, {"preset": preset})
            self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(
            set(
                models.ScienceSubDomain.objects.values_list("uuid", "name", "domain_id")
            ),
            before,
        )

    def test_renamed_sub_domain_of_a_preset_domain_is_kept(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        models.ScienceSubDomain.objects.filter(code="1.1").update(name="Ours")
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(response.data["conflicts"], [])
        self.assertEqual(response.data["created_subdomains"], 0)
        self.assertEqual(
            response.data["already_loaded"][0]["loaded_subdomains_count"], 3
        )
        self.assertEqual(models.ScienceSubDomain.objects.get(code="1.1").name, "Ours")

    def test_staff_can_load_erc_preset(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 28)
        self.assertEqual(response.data["created_subdomains"], 403)
        # The ERC codes are kept: panels as domains, keywords as sub-domains.
        domains = models.ScienceDomain.objects
        self.assertEqual(
            sorted(domains.values_list("code", flat=True)),
            sorted(
                [f"PE{i}" for i in range(1, 12)]
                + [f"LS{i}" for i in range(1, 10)]
                + [f"SH{i}" for i in range(1, 9)]
            ),
        )
        self.assertEqual(domains.get(code="PE1").name, "Mathematics")
        self.assertEqual(domains.get(code="SH8").name, "Arts, Cultures and Societies")
        sub = models.ScienceSubDomain.objects.get(code="PE1_1")
        self.assertEqual(sub.name, "Logic and foundations")
        self.assertEqual(sub.domain.code, "PE1")
        self.assertEqual(
            models.ScienceSubDomain.objects.get(code="LS9_12").name,
            "Ecotoxicology, biohazards and biosafety",
        )
        for sub in models.ScienceSubDomain.objects.select_related("domain"):
            self.assertTrue(sub.code.startswith(f"{sub.domain.code}_"), sub.code)

    def test_erc_preset_is_described_by_its_counts_and_year(self):
        preset = SCIENCE_DOMAIN_PRESETS["erc"]
        domains = preset["domains"]
        subdomains = [sub for _, subs in domains.values() for sub in subs]
        self.assertIn(
            f"{len(domains)} domains, {len(subdomains)} sub-domains",
            preset["description"],
        )
        self.assertIn("2027", preset["description"])
        for code, name in subdomains:
            self.assertLessEqual(len(name), NAME_LENGTH, code)
        self.assertEqual(
            len({code for code, _ in subdomains}), len(subdomains), "codes are unique"
        )

    def test_erc_preset_load_is_idempotent(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        response = self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 0)
        self.assertEqual(response.data["created_subdomains"], 0)
        self.assertEqual(response.data["skipped_domains"], 28)
        self.assertEqual(response.data["skipped_subdomains"], 403)
        self.assertEqual(models.ScienceDomain.objects.count(), 28)
        self.assertEqual(models.ScienceSubDomain.objects.count(), 403)

    def test_erc_preset_loads_next_to_existing_domains(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        before = {d.code: (d.uuid, d.name) for d in models.ScienceDomain.objects.all()}
        before_subs = {
            s.code: (s.uuid, s.name, s.domain_id)
            for s in models.ScienceSubDomain.objects.all()
        }
        response = self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 28)
        self.assertEqual(response.data["created_subdomains"], 403)
        self.assertEqual(models.ScienceDomain.objects.count(), 7 + 28)
        self.assertEqual(models.ScienceSubDomain.objects.count(), 24 + 403)
        for code, values in before.items():
            domain = models.ScienceDomain.objects.get(code=code)
            self.assertEqual((domain.uuid, domain.name), values)
        for code, values in before_subs.items():
            sub = models.ScienceSubDomain.objects.get(code=code)
            self.assertEqual((sub.uuid, sub.name, sub.domain_id), values)

    def test_erc_preset_keeps_a_domain_already_under_its_code(self):
        own = factories.ScienceDomainFactory(code="PE1", name="Our mathematics")
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        self.assertEqual(response.data["created_domains"], 27)
        self.assertEqual(response.data["skipped_domains"], 1)
        own.refresh_from_db()
        self.assertEqual(own.name, "Our mathematics")
        self.assertEqual(own.description, "")
        self.assertEqual(own.subdomains.count(), 0)
        self.assertEqual(
            response.data["conflicts"],
            [
                {
                    "code": "PE1",
                    "existing_name": "Our mathematics",
                    "existing_domain_code": None,
                    "existing_domain_name": None,
                    "preset_name": "Mathematics",
                }
            ],
        )

    def test_erc_preset_describes_each_panel_by_its_scope(self):
        preset = SCIENCE_DOMAIN_PRESETS["erc"]
        self.assertEqual(set(preset["domain_descriptions"]), set(preset["domains"]))
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(
            models.ScienceDomain.objects.get(code="PE2").description,
            "Particle, nuclear, plasma, atomic, molecular, gas, and optical physics",
        )
        self.assertFalse(models.ScienceDomain.objects.filter(description="").exists())

    def test_erc_preset_reload_describes_domains_loaded_without_a_description(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        models.ScienceDomain.objects.update(description="")
        response = self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(response.data["created_domains"], 0)
        self.assertEqual(models.ScienceDomain.objects.count(), 28)
        self.assertFalse(models.ScienceDomain.objects.filter(description="").exists())

    def test_erc_preset_reload_keeps_a_description_an_admin_wrote(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        models.ScienceDomain.objects.filter(code="PE2").update(description="Ours")
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        self.assertEqual(
            models.ScienceDomain.objects.get(code="PE2").description, "Ours"
        )

    def test_presets_without_descriptions_leave_domains_undescribed(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertFalse(models.ScienceDomain.objects.exclude(description="").exists())

    def test_erc_sub_domains_are_found_by_their_panel_scope(self):
        self.client.force_authenticate(user=self.fixture.staff)
        self.client.post(LOAD_PRESET_URL, {"preset": "erc"})
        url = factories.ScienceSubDomainFactory.get_list_url()

        def found(query):
            response = self.client.get(url, {"query": query, "page_size": 500})
            self.assertEqual(status.HTTP_200_OK, response.status_code)
            return {row["code"] for row in response.data}

        pe2 = {f"PE2_{i}" for i in range(1, 19)}
        self.assertLessEqual(pe2, found("plasma"))
        self.assertEqual(found("nuclear plasma"), pe2)
        self.assertEqual(found("lattice"), {"PE3_2"})
        self.assertEqual(found("PE2_6"), {"PE2_6"})

    def test_non_staff_cannot_load_preset(self):
        self.client.force_authenticate(user=self.fixture.owner)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "cscs"})
        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code)

    def test_invalid_preset_name(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(LOAD_PRESET_URL, {"preset": "nonexistent"})
        self.assertEqual(status.HTTP_400_BAD_REQUEST, response.status_code)


class ScienceDomainNaturalOrderingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.url = factories.ScienceDomainFactory.get_list_url()
        # Create domains with codes that break under naive string sort
        factories.ScienceDomainFactory(name="Domain 1", code="1")
        factories.ScienceDomainFactory(name="Domain 2", code="2")
        factories.ScienceDomainFactory(name="Domain 10", code="10")
        factories.ScienceDomainFactory(name="Domain 3", code="3")

    def test_default_ordering_is_natural(self):
        self.client.force_authenticate(user=self.fixture.user)
        response = self.client.get(self.url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        codes = [d["code"] for d in response.data]
        self.assertEqual(codes, ["1", "2", "3", "10"])

    def test_ordering_by_code_ascending_is_natural(self):
        self.client.force_authenticate(user=self.fixture.user)
        response = self.client.get(self.url, {"o": "code"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        codes = [d["code"] for d in response.data]
        self.assertEqual(codes, ["1", "2", "3", "10"])

    def test_ordering_by_code_descending_is_natural(self):
        self.client.force_authenticate(user=self.fixture.user)
        response = self.client.get(self.url, {"o": "-code"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        codes = [d["code"] for d in response.data]
        self.assertEqual(codes, ["10", "3", "2", "1"])


class ScienceSubDomainNaturalOrderingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.url = factories.ScienceSubDomainFactory.get_list_url()
        domain = factories.ScienceDomainFactory(name="Physics", code="1")
        factories.ScienceSubDomainFactory(name="Sub 1", code="1.1", domain=domain)
        factories.ScienceSubDomainFactory(name="Sub 2", code="1.2", domain=domain)
        factories.ScienceSubDomainFactory(name="Sub 10", code="1.10", domain=domain)
        factories.ScienceSubDomainFactory(name="Sub 3", code="1.3", domain=domain)

    def test_default_ordering_is_natural(self):
        self.client.force_authenticate(user=self.fixture.user)
        response = self.client.get(self.url)
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        codes = [d["code"] for d in response.data]
        self.assertEqual(codes, ["1.1", "1.2", "1.3", "1.10"])

    def test_ordering_by_code_ascending_is_natural(self):
        self.client.force_authenticate(user=self.fixture.user)
        response = self.client.get(self.url, {"o": "code"})
        self.assertEqual(status.HTTP_200_OK, response.status_code)
        codes = [d["code"] for d in response.data]
        self.assertEqual(codes, ["1.1", "1.2", "1.3", "1.10"])
