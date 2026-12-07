"""The event list counts its matches only up to a cap.

An exact count has to visit every matching event, and a large organisation
has hundreds of thousands, so counting them took longer than the worker
timeout. Past the cap the total is reported as the cap and flagged, so a
client can show "10,000+" instead of a number that is not the total: the
`last` link says `capped="true"`.

A page is picked out of the matches by key, and only its rows are loaded:
sorting whole rows read every match in full.
"""

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.pagination import (
    RESULT_COUNT_HEADER,
    CappedCountPaginator,
    DeferredRowsPaginator,
    LargeTablePaginator,
)
from waldur_core.logging import models
from waldur_core.logging.tests import factories
from waldur_core.structure.tests import factories as structure_factories


def link_to(response, rel):
    """The entry of the Link header with relation ``rel``, as sent."""
    for entry in response["Link"].split(", "):
        if f'; rel="{rel}"' in entry:
            return entry
    return None


@mock.patch.object(CappedCountPaginator, "count_cap", 3)
class EventListCountTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.url = factories.EventFactory.get_list_url()
        # Creating the staff user logs an event of its own.
        models.Event.objects.all().delete()

    def test_total_up_to_the_cap_is_exact(self):
        factories.EventFactory.create_batch(3)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response[RESULT_COUNT_HEADER], "3")
        self.assertNotIn("capped", response["Link"])

    def test_total_past_the_cap_is_the_cap_and_flagged(self):
        factories.EventFactory.create_batch(5)

        response = self.client.get(self.url, {"page_size": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response[RESULT_COUNT_HEADER], "3")
        self.assertTrue(
            link_to(response, "last").endswith('; rel="last"; capped="true"')
        )
        # Only the last link carries it: "next" is still a plain RFC 8288 link.
        self.assertTrue(link_to(response, "next").endswith('; rel="next"'))
        self.assertEqual(len(response.data), 2)

    def test_count_stops_after_the_cap(self):
        factories.EventFactory.create_batch(5)

        with CaptureQueriesContext(connection) as queries:
            self.client.get(self.url)

        # The matches are counted by collecting their keys, unordered, up to
        # one past the cap.
        events = [q["sql"] for q in queries if '"logging_event"' in q["sql"]]
        counting = [sql for sql in events if "LIMIT 4" in sql]
        self.assertEqual(len(counting), 1, events)
        self.assertNotIn("ORDER BY", counting[0])

    def test_count_only_request_reports_the_capped_total(self):
        # HEAD is the count-only request: no rows, the same headers.
        factories.EventFactory.create_batch(5)

        response = self.client.head(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response[RESULT_COUNT_HEADER], "3")
        self.assertTrue(link_to(response, "last").endswith('capped="true"'))

    def test_pages_past_the_cap_are_not_served(self):
        # Reading past ten thousand events means narrowing the filter, not
        # paging: the total those pages would need is the one not counted.
        factories.EventFactory.create_batch(5)

        response = self.client.get(self.url, {"page_size": 2, "page": 3})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class EventListPagingTest(test.APITestCase):
    """A page is picked by key, in the list's order, then its rows loaded."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)
        self.url = factories.EventFactory.get_list_url()
        models.Event.objects.all().delete()
        now = timezone.now()
        # Two share a timestamp: the id breaks the tie, as the ordering says.
        offsets = [5, 1, 3, 3, 0, 4, 2]
        self.events = []
        for minutes in offsets:
            event = factories.EventFactory()
            models.Event.objects.filter(pk=event.pk).update(
                created=now - timedelta(minutes=minutes)
            )
            self.events.append(event)
        self.expected = self.ordered("-created", "id")

    def ordered(self, *ordering):
        return [
            e.uuid.hex
            for e in models.Event.objects.filter(
                pk__in=[e.pk for e in self.events]
            ).order_by(*ordering)
        ]

    def pages(self, page_size, **params):
        uuids = []
        for page in range(1, len(self.events) // page_size + 2):
            response = self.client.get(
                self.url, {"page_size": page_size, "page": page, **params}
            )
            if response.status_code == status.HTTP_404_NOT_FOUND:
                break
            uuids += [row["uuid"] for row in response.data]
        return uuids

    def test_pages_follow_the_list_order(self):
        self.assertEqual(self.pages(3), self.expected)

    def test_pages_follow_a_requested_order(self):
        # The id still breaks ties ascending: ?o= replaces the order, and
        # the pager appends the primary key to it.
        self.assertEqual(self.pages(3, o="created"), self.ordered("created", "id"))

    def test_few_matches_are_filtered_once_then_sorted_and_loaded(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url, {"page_size": 3})

        self.assertEqual(len(response.data), 3)
        events = [q["sql"] for q in queries if '"logging_event"' in q["sql"]]
        # Their keys, unordered: the only query that applies the filters.
        collected = [sql for sql in events if "LIMIT 10001" in sql]
        self.assertEqual(len(collected), 1, events)
        self.assertNotIn("ORDER BY", collected[0])
        # Those keys, sorted and sliced to the page.
        picked = [sql for sql in events if "ORDER BY" in sql]
        self.assertEqual(len(picked), 1, events)
        self.assertIn("LIMIT 3", picked[0])
        # The page's rows, by key.
        loaded = [sql for sql in events if '"logging_event"."message"' in sql]
        self.assertEqual(len(loaded), 1, events)
        self.assertNotIn("LIMIT", loaded[0])
        self.assertEqual(len(events), 3, events)

    @mock.patch.object(CappedCountPaginator, "count_cap", 3)
    def test_many_matches_are_picked_in_order_from_the_filtered_list(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url, {"page_size": 2})

        self.assertEqual([row["uuid"] for row in response.data], self.expected[:2])
        events = [q["sql"] for q in queries if '"logging_event"' in q["sql"]]
        picked = [sql for sql in events if 'AS "pk"' in sql and "ORDER BY" in sql]
        self.assertEqual(len(picked), 1, events)
        self.assertIn("LIMIT 2", picked[0])

    def test_related_user_listing_pages_in_order(self):
        # ?related_user_uuid= matches through several relations, joined with
        # UNION; its pages must still come out whole and in order.
        user = structure_factories.UserFactory()
        # Creating the user logs events about the user, which match too.
        models.Event.objects.exclude(pk__in=[e.pk for e in self.events]).delete()
        for event in self.events:
            models.Event.objects.filter(pk=event.pk).update(
                context={"user_uuid": user.uuid.hex}
            )

        self.assertEqual(self.pages(3, related_user_uuid=user.uuid.hex), self.expected)


class DeferredRowsPaginatorTest(test.APITestCase):
    def test_a_plain_list_is_sliced(self):
        paginator = DeferredRowsPaginator(list(range(7)), 3)

        self.assertEqual(list(paginator.page(3)), [6])

    def test_a_values_queryset_is_sliced(self):
        factories.EventFactory.create_batch(3)
        rows = models.Event.objects.order_by("id").values("id")
        paginator = DeferredRowsPaginator(rows, 2)

        self.assertEqual(list(paginator.page(1)), list(rows[:2]))


class RelatedUserEventsTest(test.APITestCase):
    """?related_user_uuid= lists every event related to the user, once."""

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.client.force_authenticate(self.user)
        self.url = factories.EventFactory.get_list_url()
        models.Event.objects.all().delete()
        uuid_hex = self.user.uuid.hex
        self.filed = factories.EventFactory(context={})
        factories.FeedFactory(event=self.filed, scope=self.user)
        self.acting = factories.EventFactory(context={"user_uuid": uuid_hex})
        self.affected = factories.EventFactory(context={"affected_user_uuid": uuid_hex})
        # Related twice over: listed once.
        self.both = factories.EventFactory(
            context={"user_uuid": uuid_hex, "affected_user_uuid": uuid_hex}
        )
        factories.FeedFactory(event=self.both, scope=self.user)
        self.unrelated = factories.EventFactory(
            context={"user_uuid": structure_factories.UserFactory().uuid.hex}
        )

    def test_each_relation_is_listed_once(self):
        response = self.client.get(
            self.url, {"related_user_uuid": self.user.uuid.hex, "page_size": 50}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = [row["uuid"] for row in response.data]
        self.assertEqual(len(uuids), len(set(uuids)), uuids)
        self.assertEqual(
            set(uuids),
            {e.uuid.hex for e in (self.filed, self.acting, self.affected, self.both)},
        )
        self.assertEqual(response[RESULT_COUNT_HEADER], "4")


class JoinedFilterCountTest(test.APITestCase):
    """A filter joining the feed can name an event once per matching feed
    (an event filed on a scope and on its parent); it is counted once."""

    def test_an_event_matched_twice_is_counted_and_paged_once(self):
        models.Event.objects.all().delete()
        first = structure_factories.CustomerFactory()
        second = structure_factories.CustomerFactory()
        models.Event.objects.all().delete()
        events = factories.EventFactory.create_batch(3)
        for event in events:
            factories.FeedFactory(event=event, scope=first)
            factories.FeedFactory(event=event, scope=second)
        joined = models.Event.objects.filter(
            Q(feed__object_id=first.id) | Q(feed__object_id=second.id)
        )
        self.assertEqual(joined.count(), 6)

        paginator = LargeTablePaginator(joined, 2)

        self.assertEqual(paginator.count, 3)
        self.assertFalse(paginator.is_capped)
        listed = [e.pk for n in paginator.page_range for e in paginator.page(n)]
        self.assertEqual(sorted(listed), sorted(e.pk for e in events))
