from rest_framework import status

from waldur_core.core.tests.helpers import present
from waldur_mastermind.infosystem import analysis, models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_component_details import ComponentDetailsBase

HIDDEN = (
    "live_bindings",
    "count",
    "expected_min",
    "expected_max",
    "drift",
    "single_point_of_failure",
    "held_elsewhere",
    "declared",
)


class AnalysisDetailsTest(ComponentDetailsBase):
    """The analysis names a limited component only, and none of its
    resources' sites or offerings reach the infosystem's findings."""

    def setUp(self):
        super().setUp()
        for resource, site, offering_name in (
            (self.resource_a, "SITE-A", "Offering A"),
            (self.resource_b, "SITE-B", "Offering B"),
            (self.mixed_a, "SITE-A", "Offering A2"),
            (self.mixed_b, "SITE-B2", "Offering B2"),
        ):
            resource.offering.name = offering_name
            # Only OpenStack offerings span sites.
            resource.offering.type = "OpenStack.Instance"
            resource.offering.save()
            models.OfferingSite.objects.create(offering=resource.offering, site=site)
        present(self.planned.intended_plan).offering.name = "Planned offering"
        present(self.planned.intended_plan).offering.save()

    def analyse(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_project_level_user_is_told_about_their_projects_only(self):
        data = self.analyse(self.user)
        components = {c["name"]: c for c in data["components"]}
        self.assertEqual(len(components), 6)
        for name in ("in B", "mixed"):
            component = components[name]
            self.assertTrue(component["details_hidden"], name)
            for field in HIDDEN:
                self.assertIsNone(component[field], (name, field))
            self.assertEqual(component["kind"], "bound")
        for name in ("in A", "not bound yet", "planned", "external"):
            self.assertFalse(components[name]["details_hidden"], name)
        self.assertEqual(components["in A"]["count"], 1)
        self.assertEqual(
            [b["resource_name"] for b in components["in A"]["live_bindings"]],
            ["web-a"],
        )
        self.assertEqual(
            components["not bound yet"]["drift"], ["none_bound", "below_min"]
        )
        self.assertEqual(components["external"]["declared"], {"availability": "99.9"})

        self.assertEqual(data["sites"], ["SITE-A"])
        self.assertEqual(data["components_without_site"], [])
        # The hidden components are on the path, unknown: no single point
        # of failure is told about them.
        self.assertEqual(
            data["single_points_of_failure"],
            [
                {"name": "in A", "reason": "single-copy"},
                {"name": "not bound yet", "reason": "single-copy"},
            ],
        )
        self.assertEqual(
            data["availability"]["missing_promises"],
            [
                {
                    "offering": "Offering A",
                    "offering_uuid": self.resource_a.offering.uuid.hex,
                    "customer_uuid": present(
                        self.resource_a.offering.customer
                    ).uuid.hex,
                    "components": ["in A"],
                },
                {
                    "offering": "Planned offering",
                    "offering_uuid": present(
                        self.planned.intended_plan
                    ).offering.uuid.hex,
                    "customer_uuid": (
                        present(
                            present(self.planned.intended_plan).offering.customer
                        ).uuid.hex
                    ),
                    "components": ["planned"],
                },
            ],
        )
        self.assertEqual(data["availability"]["status"], "partial")
        self.assertEqual(
            [e for e in data["availability"]["excluded"] if e["reason"] == "hidden"],
            [
                {"name": "in B", "reason": "hidden"},
                {"name": "mixed", "reason": "hidden"},
            ],
        )
        text = str(data)
        for hidden in (
            "SITE-B",
            "Offering B",
            "Offering A2",
            self.project_b.uuid.hex,
            self.resource_b.name,
            self.mixed_a.name,
            self.mixed_b.name,
            self.resource_b.uuid.hex,
        ):
            self.assertNotIn(hidden, text)

    def test_owner_sees_everything(self):
        data = self.analyse(self.fixture.owner)
        components = {c["name"]: c for c in data["components"]}
        for component in components.values():
            self.assertFalse(component["details_hidden"], component["name"])
        self.assertEqual(components["mixed"]["count"], 2)
        self.assertEqual(components["in B"]["count"], 1)
        self.assertEqual(data["sites"], ["SITE-A", "SITE-B", "SITE-B2"])
        # mixed has two copies in two sites.
        self.assertEqual(
            data["single_points_of_failure"],
            [
                {"name": "in A", "reason": "single-copy"},
                {"name": "in B", "reason": "single-copy"},
                {"name": "not bound yet", "reason": "single-copy"},
            ],
        )
        self.assertEqual(
            [item["offering"] for item in data["availability"]["missing_promises"]],
            [
                "Offering A",
                "Offering A2",
                "Offering B",
                "Offering B2",
                "Planned offering",
            ],
        )

    def test_two_sites_with_one_name_are_listed_once(self):
        offering = self.resource_b.offering
        models.OfferingSite.objects.filter(offering=offering).delete()
        offering.name = "SITE-A"
        offering.save()
        self.assertEqual(
            self.analyse(self.fixture.owner)["sites"], ["SITE-A", "SITE-B2"]
        )

    def test_an_unmapped_offering_is_its_own_site_listed_only_when_shown(self):
        for resource in (self.resource_b, self.resource_a):
            models.OfferingSite.objects.filter(offering=resource.offering).delete()
        data = self.analyse(self.user)
        self.assertEqual(data["sites"], ["Offering A"])
        self.assertEqual(data["components_without_site"], [])
        self.assertEqual(
            self.analyse(self.fixture.owner)["sites"],
            ["Offering A", "Offering B", "SITE-A", "SITE-B2"],
        )

    def test_component_limited_to_their_project_without_bindings_is_shown(self):
        data = self.analyse(self.user)
        component = next(c for c in data["components"] if c["name"] == "not bound yet")
        self.assertFalse(component["details_hidden"])
        self.assertEqual(component["count"], 0)
        self.assertEqual(component["expected_min"], 1)

    def test_analysis_without_a_user_sees_everything(self):
        data = analysis.analyse(self.environment)
        self.assertFalse(any(c["details_hidden"] for c in data["components"]))

    def test_holders_of_limited_components_are_not_reported(self):
        # Another infosystem's component holds a resource the mixed selector
        # picks; the member is not told about it.
        other = marketplace_factories.ResourceFactory(
            project=self.project_b, name="cache-c"
        )
        # Updated in the database, so that no handler binds it.
        type(other).objects.filter(pk=other.pk).update(state=ResourceStates.OK)
        holder = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer),
            selector={"type": "manual"},
        )
        factories.BindingFactory(
            component=holder, resource=other, resource_uuid=other.uuid.hex
        )
        self.assertNotIn("cache-c", str(self.analyse(self.user)))
        mixed = next(
            c
            for c in self.analyse(self.fixture.owner)["components"]
            if c["name"] == "mixed"
        )
        self.assertEqual(
            [h["resource_name"] for h in mixed["held_elsewhere"]], ["cache-c"]
        )
