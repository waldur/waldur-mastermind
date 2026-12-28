from django.test import SimpleTestCase

from waldur_mastermind.infosystem import availability as av
from waldur_mastermind.infosystem import enums

ROLES = enums.ComponentRoles


def vm(name, value=0.999, site="A", site_value=0.9995, offering="VM", missing=()):
    return av.Resource(
        name=name,
        offering=offering,
        value=value,
        site_key=f"site:{site}",
        site=site,
        site_value=site_value,
        missing=missing,
    )


def component(name, *resources, **kwargs):
    return av.Component(name=name, resources=list(resources), **kwargs)


def calc(components, edges=(), target=None):
    return av.calculate(list(components), list(edges), target)


def edge(source, target, hard=True):
    return av.Edge(source, target, hard)


class AtLeastTest(SimpleTestCase):
    def test_one_of_two(self):
        self.assertAlmostEqual(av.at_least([0.9, 0.9], 1), 0.99)

    def test_two_of_three(self):
        # 3p²(1−p) + p³
        p = 0.99
        self.assertAlmostEqual(av.at_least([p, p, p], 2), 3 * p * p * (1 - p) + p**3)

    def test_more_needed_than_there_are(self):
        self.assertEqual(av.at_least([0.9], 2), 0.0)


class ComponentValueTest(SimpleTestCase):
    def value(self, *resources, required_count=1):
        result = calc([component("c", *resources, required_count=required_count)])
        return result["availability"]["components"][0]

    def test_one_copy(self):
        row = self.value(vm("c-1"))
        self.assertAlmostEqual(row["value"], 0.9995 * 0.999)

    def test_two_copies_in_one_site_share_its_failures(self):
        row = self.value(vm("c-1"), vm("c-2"))
        self.assertAlmostEqual(row["value"], 0.9995 * (1 - 0.001**2))
        [site] = row["sites"]
        self.assertEqual(site["site"], "A")
        self.assertAlmostEqual(site["site_value"], 0.9995)
        self.assertAlmostEqual(site["pool_value"], 1 - 0.001**2)
        self.assertEqual([r["name"] for r in site["resources"]], ["c-1", "c-2"])

    def test_two_copies_in_two_sites(self):
        row = self.value(vm("c-1", site="A"), vm("c-2", site="B"))
        one = 0.9995 * 0.999
        self.assertAlmostEqual(row["value"], 1 - (1 - one) ** 2)
        self.assertEqual(len(row["sites"]), 2)

    def test_two_of_three_in_one_site(self):
        row = self.value(vm("c-1"), vm("c-2"), vm("c-3"), required_count=2)
        p = 0.999
        self.assertAlmostEqual(row["value"], 0.9995 * (3 * p * p * (1 - p) + p**3))

    def test_two_of_three_over_three_sites_is_exact(self):
        row = self.value(
            vm("c-1", site="A"),
            vm("c-2", site="B"),
            vm("c-3", site="C"),
            required_count=2,
        )
        # Each copy is up with its site: three independent copies at s × a.
        q = 0.9995 * 0.999
        self.assertAlmostEqual(row["value"], 3 * q * q * (1 - q) + q**3)

    def test_quorum_held_in_one_site_is_capped_by_it(self):
        # Two of three copies in site A, two needed: losing A breaks it.
        row = self.value(
            vm("c-1", site="A"),
            vm("c-2", site="A"),
            vm("c-3", site="B"),
            required_count=2,
        )
        self.assertLess(row["value"], 0.9995)


class ServicePathTest(SimpleTestCase):
    def test_unknown_promise_gives_partial_with_at_most(self):
        result = calc(
            [
                component("web", vm("web-1"), vm("web-2"), role=ROLES.WEB),
                component(
                    "db",
                    vm("db-1", value=None, offering="DB", missing=("DB",)),
                    role=ROLES.DATABASE,
                ),
            ],
            [edge("web", "db")],
        )["availability"]
        self.assertEqual(result["status"], enums.AvailabilityStatuses.PARTIAL)
        self.assertIsNone(result["value"])
        self.assertAlmostEqual(result["at_most"], 0.9995 * (1 - 0.001**2))
        self.assertEqual(
            result["missing_promises"],
            [
                {
                    "offering": "DB",
                    "offering_uuid": "",
                    "customer_uuid": "",
                    "components": ["db"],
                }
            ],
        )
        self.assertIsNone(result["downtime"])
        self.assertEqual(result["limiting_component"], "web")

    def test_nothing_known_is_unknown(self):
        result = calc([component("db", vm("db-1", value=None))])["availability"]
        self.assertEqual(result["status"], enums.AvailabilityStatuses.UNKNOWN)
        self.assertIsNone(result["at_most"])

    def test_soft_dependency_and_non_critical_are_excluded(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                component("cache", vm("cache-1", value=0.5)),
                component("search", vm("search-1", value=0.5), critical=False),
            ],
            [edge("web", "cache", hard=False), edge("web", "search")],
        )["availability"]
        self.assertEqual(result["path"], ["web"])
        self.assertEqual(
            result["excluded"],
            [
                {
                    "name": "cache",
                    "reason": enums.AvailabilityExclusionReasons.SOFT_DEPENDENCY,
                },
                {
                    "name": "search",
                    "reason": enums.AvailabilityExclusionReasons.NOT_CRITICAL,
                },
            ],
        )
        self.assertAlmostEqual(result["value"], 0.9995 * 0.999)

    def test_a_shared_component_counts_once(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                component("api", vm("api-1"), role=ROLES.WEB),
                component("db", vm("db-1")),
            ],
            [edge("web", "db"), edge("api", "db")],
        )["availability"]
        self.assertEqual(sorted(result["path"]), ["api", "db", "web"])
        # One site under all three: its factor counts once.
        self.assertAlmostEqual(result["value"], 0.9995 * 0.999**3)
        self.assertEqual(result["sites"], [{"site": "A", "value": 0.9995}])
        self.assertEqual(result["method"], enums.AvailabilityMethods.EXACT)

    def test_components_in_two_sites(self):
        # web in A and B, db in A only: losing B leaves web in A; losing A
        # takes db down.
        result = calc(
            [
                component("web", vm("web-1", site="A"), vm("web-2", site="B")),
                component("db", vm("db-1", site="A")),
            ],
            [edge("web", "db")],
        )["availability"]
        a, s = 0.999, 0.9995
        both_up = s * s * (1 - (1 - a) ** 2) * a
        only_a = s * (1 - s) * a * a
        self.assertAlmostEqual(result["value"], both_up + only_a)
        self.assertEqual(
            result["sites"], [{"site": "A", "value": s}, {"site": "B", "value": s}]
        )
        rows = {row["name"]: row for row in result["components"]}
        self.assertAlmostEqual(rows["web"]["pool_value"], 1 - (1 - a) ** 2)
        # The table keeps each component's own value, with its sites.
        self.assertAlmostEqual(rows["web"]["value"], 1 - (1 - s * a) ** 2)

    def test_quorum_across_sites_in_the_service(self):
        # Two of three copies needed over A, A, B; the app sits in A too.
        result = calc(
            [
                component(
                    "db",
                    vm("db-1", site="A"),
                    vm("db-2", site="A"),
                    vm("db-3", site="B"),
                    required_count=2,
                ),
                component("app", vm("app-1", site="A"), entry_point=True),
            ],
            [edge("app", "db")],
        )["availability"]
        a, s = 0.999, 0.9995
        both_up = s * s * av.at_least([a, a, a], 2) * a
        # B down: both copies in A needed; A down: the app is down anyway.
        only_a = s * (1 - s) * a * a * a
        self.assertAlmostEqual(result["value"], both_up + only_a)

    def test_a_site_lower_than_every_pool_is_limiting(self):
        result = calc([component("web", vm("web-1"), vm("web-2"), role=ROLES.WEB)])[
            "availability"
        ]
        self.assertEqual(result["limiting_component"], "web")
        self.assertEqual(result["limiting_site"], "A")
        result = calc(
            [component("web", vm("web-1", site_value=0.99999), role=ROLES.WEB)]
        )["availability"]
        self.assertIsNone(result["limiting_site"])

    def test_beyond_the_enumerated_sites_it_is_approximate(self):
        count = av.MAX_ENUMERATED_SITES + 1
        result = calc(
            [component(f"c{n}", vm(f"c{n}-1", site=f"S{n}")) for n in range(count)]
        )["availability"]
        self.assertEqual(result["method"], enums.AvailabilityMethods.APPROXIMATE)
        self.assertAlmostEqual(result["value"], (0.9995 * 0.999) ** count)
        self.assertEqual(len(result["sites"]), count)

    def test_derived_entry_points_are_web_components(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                component("worker", vm("worker-1")),
            ]
        )["availability"]
        self.assertEqual(result["entry_points"], ["web"])
        self.assertTrue(result["entry_points_derived"])
        self.assertEqual(
            result["excluded"],
            [{"name": "worker", "reason": enums.AvailabilityExclusionReasons.OFF_PATH}],
        )

    def test_without_web_the_entry_points_are_what_nothing_depends_on(self):
        result = calc(
            [
                component("app", vm("app-1")),
                component("db", vm("db-1")),
                component("monitor", vm("monitor-1"), role=ROLES.MONITORING),
            ],
            [edge("app", "db")],
        )["availability"]
        self.assertEqual(result["entry_points"], ["app"])
        self.assertEqual(result["path"], ["app", "db"])

    def test_explicit_entry_points_win(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                component("api", vm("api-1"), entry_point=True),
            ]
        )["availability"]
        self.assertEqual(result["entry_points"], ["api"])
        self.assertFalse(result["entry_points_derived"])
        self.assertEqual(result["path"], ["api"])

    def test_operator_access_is_reported_apart(self):
        result = calc(
            [
                component("web", vm("web-1"), vm("web-2"), role=ROLES.WEB),
                component("bastion", vm("bastion-1", value=0.9), role=ROLES.ACCESS),
            ]
        )["availability"]
        self.assertEqual(result["path"], ["web"])
        self.assertAlmostEqual(result["value"], 0.9995 * (1 - 0.001**2))
        self.assertEqual(
            result["excluded"],
            [
                {
                    "name": "bastion",
                    "reason": enums.AvailabilityExclusionReasons.OPERATOR_ACCESS,
                }
            ],
        )
        self.assertEqual(result["operator_access"]["components"], ["bastion"])
        self.assertAlmostEqual(result["operator_access"]["value"], 0.9995 * 0.9)

    def test_hidden_component_contributes_unknown_and_no_numbers(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                component(
                    "db",
                    vm("db-1", offering="Secret", missing=("Secret",)),
                    hidden=True,
                ),
            ],
            [edge("web", "db")],
        )
        availability = result["availability"]
        self.assertEqual(availability["status"], enums.AvailabilityStatuses.PARTIAL)
        row = availability["components"][1]
        self.assertIsNone(row["value"])
        self.assertEqual(row["sites"], [])
        self.assertEqual(
            row["exclusion_reason"], enums.AvailabilityExclusionReasons.HIDDEN
        )
        self.assertIn(
            {"name": "db", "reason": enums.AvailabilityExclusionReasons.HIDDEN},
            availability["excluded"],
        )
        self.assertEqual(availability["missing_promises"], [])
        self.assertNotIn("Secret", str(result))
        self.assertIsNone(result["single_site"])

    def test_reference_value_is_its_owners(self):
        # analysis gives a reference its owner's resources.
        owner = [vm("lb-1"), vm("lb-2", site="B")]
        result = calc(
            [component("lb", *owner, role=ROLES.LOAD_BALANCER, entry_point=True)]
        )["availability"]
        one = 0.9995 * 0.999
        self.assertAlmostEqual(result["value"], 1 - (1 - one) ** 2)

    def test_planned_and_declared(self):
        result = calc(
            [
                component("web", vm("web-1"), role=ROLES.WEB),
                av.Component(
                    name="db",
                    source=av.FROM_PLAN,
                    planned=av.Planned("DB", 0.99, "site:A", "A", 1.0),
                ),
                av.Component(name="dns", source=av.DECLARED, declared=0.9999),
            ],
            [edge("web", "db"), edge("web", "dns")],
        )["availability"]
        self.assertAlmostEqual(result["value"], 0.9995 * 0.999 * 0.99 * 0.9999)
        self.assertEqual(result["limiting_component"], "db")

    def test_target_and_downtime(self):
        result = calc([component("web", vm("web-1"), role=ROLES.WEB)], target=0.999)
        availability = result["availability"]
        value = 0.9995 * 0.999
        self.assertFalse(availability["meets_target"])
        self.assertAlmostEqual(
            availability["downtime"]["year_minutes"], (1 - value) * 525600, places=0
        )
        self.assertAlmostEqual(
            availability["downtime"]["month_minutes"], (1 - value) * 43800, places=0
        )
        result = calc([component("web", vm("web-1"), role=ROLES.WEB)], target=0.99)
        self.assertTrue(result["availability"]["meets_target"])


class SinglePointsOfFailureTest(SimpleTestCase):
    def test_lab_shape(self):
        result = calc(
            [
                component("is-web", vm("is-web-1"), vm("is-web-2"), role=ROLES.WEB),
                component(
                    "is-app", vm("is-app-1"), vm("is-app-2"), role=ROLES.APPLICATION
                ),
                component("is-db", vm("is-db-1"), role=ROLES.DATABASE),
                component("is-bastion", vm("is-bastion-1"), role=ROLES.ACCESS),
            ],
            [edge("is-web", "is-app"), edge("is-app", "is-db")],
        )
        self.assertEqual(
            result["single_points_of_failure"],
            [
                {
                    "name": "is-app",
                    "reason": enums.SinglePointOfFailureReasons.SINGLE_SITE,
                },
                {
                    "name": "is-db",
                    "reason": enums.SinglePointOfFailureReasons.SINGLE_COPY,
                },
                {
                    "name": "is-web",
                    "reason": enums.SinglePointOfFailureReasons.SINGLE_SITE,
                },
            ],
        )
        self.assertEqual(result["single_site"], "A")
        availability = result["availability"]
        pool = 1 - 0.001**2
        self.assertAlmostEqual(availability["value"], 0.9995 * pool * pool * 0.999)
        self.assertAlmostEqual(availability["value"], 0.99850, places=5)
        self.assertEqual(availability["limiting_component"], "is-db")
        self.assertIsNone(availability["limiting_site"])

    def test_off_path_component_is_no_single_point(self):
        result = calc(
            [
                component("web", vm("web-1"), vm("web-2", site="B"), role=ROLES.WEB),
                component("report", vm("report-1")),
            ]
        )
        self.assertEqual(result["single_points_of_failure"], [])
        self.assertIsNone(result["single_site"])

    def test_quorum_needs_one_spare(self):
        result = calc(
            [
                component(
                    "db",
                    vm("db-1", site="A"),
                    vm("db-2", site="B"),
                    required_count=2,
                )
            ]
        )
        self.assertEqual(
            result["single_points_of_failure"],
            [{"name": "db", "reason": enums.SinglePointOfFailureReasons.SINGLE_COPY}],
        )

    def test_replicas_with_one_name_are_two_copies(self):
        result = calc(
            [
                component(
                    "db",
                    vm("db", site="A"),
                    vm("db", site="B"),
                )
            ]
        )
        self.assertEqual(result["single_points_of_failure"], [])
        self.assertIsNone(result["single_site"])
