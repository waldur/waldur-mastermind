from unittest import mock

from django.urls import reverse
from rest_framework import status, test

from waldur_core.logging import models, tasks, utils
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

from . import factories

GUARDED = "guarded_event"
EVENTS_URL = "http://testserver" + reverse("event-list")


class EventTypeGuardTest(test.APITestCase):
    """An event type may be withheld from some readers of the feed it is on."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.customer = self.fixture.customer
        self.owner = self.fixture.owner
        self.guarded = factories.EventFactory(event_type=GUARDED)
        self.plain = factories.EventFactory(event_type="plain_event")
        for event in (self.guarded, self.plain):
            factories.FeedFactory(scope=self.customer, event=event)
        self.hidden = True
        patcher = mock.patch.dict(utils._event_type_guards, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        utils.register_event_type_guard(GUARDED, self.hidden_customers)

    def hidden_customers(self, user):
        if user.is_staff or not self.hidden:
            return None
        return Customer.objects.filter(id=self.customer.id)

    def listed(self, user, path="", event_type=(GUARDED, "plain_event")):
        self.client.force_authenticate(user)
        response = self.client.get(
            EVENTS_URL + path,
            {
                "scope": structure_factories.CustomerFactory.get_url(self.customer),
                "event_type": list(event_type),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def hook_matches(self, user, event):
        hook = factories.WebHookFactory(user=user, event_types=[event.event_type])
        return tasks.check_event(event, hook)

    def test_hidden_event_is_left_out_of_the_feed_and_its_count(self):
        self.assertEqual(
            [e["uuid"] for e in self.listed(self.owner)], [self.plain.uuid.hex]
        )
        self.assertEqual(self.listed(self.owner, event_type=[GUARDED]), [])
        self.assertEqual(self.listed(self.owner, "count/")["count"], 1)

    def test_hidden_event_does_not_reach_the_reader_by_hook(self):
        self.assertFalse(self.hook_matches(self.owner, self.guarded))
        self.assertTrue(self.hook_matches(self.owner, self.plain))

    def test_event_is_shown_once_the_guard_lets_it_through(self):
        self.hidden = False

        self.assertEqual(len(self.listed(self.owner)), 2)
        self.assertTrue(self.hook_matches(self.owner, self.guarded))

    def test_reader_the_guard_does_not_restrict_sees_it(self):
        staff = structure_factories.UserFactory(is_staff=True)

        self.assertEqual(len(self.listed(staff, event_type=[GUARDED])), 1)
        self.assertTrue(self.hook_matches(staff, self.guarded))


class EventTypesSharingAGuardTest(test.APITestCase):
    """Event types guarded by one rule are excluded together: the rule is
    asked once per listing, not once per type."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.customer = self.fixture.customer
        self.owner = self.fixture.owner
        self.events = {
            event_type: factories.EventFactory(event_type=event_type)
            for event_type in ("guarded_one", "guarded_two", "plain_event")
        }
        for event in self.events.values():
            factories.FeedFactory(scope=self.customer, event=event)
        self.guard_calls = 0
        patcher = mock.patch.dict(utils._event_type_guards, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        utils.register_event_type_guard("guarded_one", self.hidden_customers)
        utils.register_event_type_guard("guarded_two", self.hidden_customers)

    def hidden_customers(self, user):
        self.guard_calls += 1
        return Customer.objects.filter(id=self.customer.id)

    def test_both_types_are_hidden_and_the_rule_is_asked_once(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get(
            EVENTS_URL,
            {
                "scope": structure_factories.CustomerFactory.get_url(self.customer),
                "event_type": list(self.events),
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [e["uuid"] for e in response.data],
            [self.events["plain_event"].uuid.hex],
        )
        self.assertEqual(self.guard_calls, 1)

    def test_exclusion_tests_the_event_type_before_the_feed(self):
        # "Of these types, and on a hidden feed": the type test is what keeps
        # the planner from expecting the exclusion to drop half the events.
        queryset = utils.exclude_hidden_events(self.owner, models.Event.objects.all())
        sql = str(queryset.query)

        self.assertEqual(sql.count("NOT ("), 1, sql)
        self.assertLess(sql.index('"event_type" IN'), sql.index("logging_feed"))
