from unittest import mock

from django.core.cache import cache
from rest_framework import status, test
from rest_framework.throttling import ScopedRateThrottle

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.feedback import models, views
from waldur_mastermind.feedback.tests import factories

Report = factories.FeedbackReportFactory


class InboxTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.client.force_authenticate(self.fixture.staff)

    def list(self, **params):
        response = self.client.get(Report.get_list_url(), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [row["uuid"] for row in response.data]


class InboxOrderingTest(InboxTest):
    def assert_order(self, key, expected):
        uuids = [report.uuid.hex for report in expected]
        self.assertEqual(self.list(o=key), uuids, key)
        self.assertEqual(self.list(o="-" + key), uuids[::-1], "-" + key)

    def test_order_by_sentiment(self):
        reports = [
            Report(sentiment="idea"),
            Report(sentiment="negative"),
            Report(sentiment="positive"),
        ]
        self.assert_order("sentiment", reports)

    def test_order_by_collector_name(self):
        reports = [
            Report(collector=factories.FeedbackCollectorFactory(name=name))
            for name in ("Alpha", "Beta", "Gamma")
        ]
        self.assert_order("collector_name", reports)

    def users(self):
        return [
            structure_factories.UserFactory(first_name=first, last_name="Tamm")
            for first in ("Anna", "Boris", "Clara")
        ]

    def test_order_by_author_name(self):
        reports = [Report(user=user) for user in self.users()]
        self.assert_order("user_full_name", reports)

    def test_order_by_assignee_name(self):
        reports = [Report(assignee=user) for user in self.users()]
        self.assert_order("assignee_full_name", reports)

    def test_order_by_route_name(self):
        reports = [
            Report(context={"route_name": name})
            for name in ("marketplace", "profile", "resources")
        ]
        self.assert_order("route_name", reports)

    def test_order_by_closed_at(self):
        reports = [Report(closed_at="2026-01-0%dT00:00:00Z" % day) for day in (1, 2, 3)]
        self.assert_order("closed_at", reports)

    def test_versions_sort_by_number_and_unparsed_ones_last(self):
        reports = {
            version: Report(backend_version=version)
            for version in ("8.1.10", "develop", "8.1.9", "", "7.9", "10.0.0")
        }
        numbered = [reports[v] for v in ("7.9", "8.1.9", "8.1.10", "10.0.0")]
        ascending = self.list(o="backend_version")
        descending = self.list(o="-backend_version")
        self.assertEqual(ascending[:4], [r.uuid.hex for r in numbered])
        self.assertEqual(descending[:4], [r.uuid.hex for r in numbered[::-1]])
        unparsed = {reports["develop"].uuid.hex, reports[""].uuid.hex}
        self.assertEqual(set(ascending[4:]), unparsed)
        self.assertEqual(set(descending[4:]), unparsed)

    def test_ties_keep_the_newest_first(self):
        reports = [Report(sentiment="idea") for _ in range(3)]
        self.assertEqual(
            self.list(o="sentiment"), [r.uuid.hex for r in reversed(reports)]
        )

    def test_authors_cannot_sort_by_fields_they_do_not_see(self):
        author = self.fixture.admin
        Report(user=author, assignee=self.fixture.staff, backend_version="8.1.9")
        self.client.force_authenticate(author)
        url = Report.get_list_url()
        for key in ("assignee_full_name", "-backend_version"):
            response = self.client.get(url, {"o": key})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, key)
        response = self.client.get(url, {"o": "route_name"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class InboxFilterTest(InboxTest):
    def test_filter_by_several_backend_versions(self):
        first = Report(backend_version="8.1.9")
        second = Report(backend_version="8.1.10")
        Report(backend_version="7.9")
        self.assertCountEqual(
            self.list(backend_version=["8.1.9", "8.1.10"]),
            [first.uuid.hex, second.uuid.hex],
        )

    def test_authors_cannot_filter_by_backend_version(self):
        mine = Report(user=self.fixture.admin, backend_version="8.1.9")
        self.client.force_authenticate(self.fixture.admin)
        self.assertEqual(self.list(backend_version="7.0"), [mine.uuid.hex])

    def test_filter_by_several_frontend_versions(self):
        first = Report(context={"frontend_version": "8.1.9"})
        second = Report(context={"frontend_version": "8.1.10"})
        Report(context={"frontend_version": "7.9"})
        Report()
        self.assertCountEqual(
            self.list(frontend_version=["8.1.9", "8.1.10"]),
            [first.uuid.hex, second.uuid.hex],
        )

    def test_filter_by_several_route_names(self):
        first = Report(context={"route_name": "profile"})
        second = Report(context={"route_name": "marketplace"})
        Report(context={"route_name": "resources"})
        self.assertEqual(self.list(route_name="profile"), [first.uuid.hex])
        self.assertCountEqual(
            self.list(route_name=["profile", "marketplace"]),
            [first.uuid.hex, second.uuid.hex],
        )


class FacetsTest(InboxTest):
    url = Report.get_list_url("facets")

    def facets(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {
            facet["name"]: [(v["value"], v["count"]) for v in facet["values"]]
            for facet in response.data
        }

    def test_staff_and_support_see_distinct_values_with_counts(self):
        Report(
            backend_version="8.1.9",
            context={
                "route_name": "profile",
                "micro_app": "ai-inference",
                "frontend_version": "8.1.9",
            },
        )
        Report(backend_version="8.1.9", context={"route_name": "profile"})
        Report(backend_version="8.1.10", context={"route_name": "marketplace"})
        Report(context={"route_name": ""})

        support = structure_factories.UserFactory(is_support=True)
        for user in (self.fixture.staff, support):
            self.client.force_authenticate(user)
            self.assertEqual(
                self.facets(),
                {
                    "route_name": [("profile", 2), ("marketplace", 1)],
                    "micro_app": [("ai-inference", 1)],
                    "backend_version": [("8.1.9", 2), ("8.1.10", 1)],
                    "frontend_version": [("8.1.9", 1)],
                },
            )

    def test_each_facet_is_counted_under_the_other_filters(self):
        Report(backend_version="8.1.9", context={"route_name": "profile"})
        Report(backend_version="8.1.10", context={"route_name": "profile"})
        Report(backend_version="8.1.10", context={"route_name": "marketplace"})

        facets = self.facets(route_name="profile")
        self.assertEqual(facets["route_name"], [("profile", 2), ("marketplace", 1)])
        self.assertEqual(facets["backend_version"], [("8.1.10", 1), ("8.1.9", 1)])

    def test_other_users_are_refused(self):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ThrottleTest(InboxTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.collector = factories.FeedbackCollectorFactory()
        rule = models.FeedbackAudienceRule.objects.create(collector=self.collector)
        rule.users.set([self.fixture.admin])

    def send(self):
        return self.client.post(
            Report.get_list_url(),
            {
                "collector": self.collector.uuid.hex,
                "sentiment": "idea",
                "comment": "More filters.",
            },
        )

    def test_only_sending_is_throttled(self):
        report = Report()
        # Test settings turn the default throttles off; production has these.
        with (
            mock.patch.object(
                views.FeedbackReportViewSet, "throttle_classes", [ScopedRateThrottle]
            ),
            mock.patch.dict(
                ScopedRateThrottle.THROTTLE_RATES, {"feedback_report": "2/hour"}
            ),
        ):
            for _ in range(3):
                self.assertEqual(
                    self.client.get(Report.get_list_url()).status_code, 200
                )
                self.assertEqual(
                    self.client.get(Report.get_list_url("facets")).status_code, 200
                )
                response = self.client.patch(
                    Report.get_url(report), {"state": "triaged"}, format="json"
                )
                self.assertEqual(response.status_code, 200, response.data)

            self.client.force_authenticate(self.fixture.admin)
            codes = [self.send().status_code for _ in range(3)]
        self.assertEqual(codes, [201, 201, status.HTTP_429_TOO_MANY_REQUESTS])
