"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from datetime import UTC, datetime, timedelta

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.models import User
from waldur_core.logging.models import UserDataAccessLog
from waldur_core.logging.tests.factories import EventFactory
from waldur_core.structure.tests import factories
from waldur_core.user_actions.models import UserAction
from waldur_core.users.tests import factories as users_factories

HUGE = "99999999999999999999"


class QueryParameterTest(test.APITestCase):
    def setUp(self):
        self.staff = factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)

    def assert_refused(self, url, name, values):
        for value in values:
            with self.subTest(url=url, name=name, value=value):
                response = self.client.get(url, {name: value})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(name, response.data)

    def list_uuids(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {str(item["uuid"]) for item in response.data}


class DueWithinDaysTest(QueryParameterTest):
    url = "/api/user-actions/"

    def create_action(self, days):
        return UserAction.objects.create(
            user=self.staff,
            action_type="test_action",
            title="Test action",
            description="A test action",
            urgency="medium",
            content_type=ContentType.objects.get_for_model(User),
            object_id=self.staff.id,
            due_date=None if days is None else timezone.now() + timedelta(days=days),
        )

    def test_actions_due_within_the_days_and_overdue_ones_are_listed(self):
        for days, listed in ((2, True), (-2, True), (5, False), (None, False)):
            with self.subTest(due_in_days=days):
                action = self.create_action(days)

                self.assertEqual(
                    self.list_uuids(self.url, due_within_days=3),
                    {action.uuid.hex} if listed else set(),
                )
                action.delete()

    def test_bad_query_value_is_refused(self):
        self.assert_refused(
            self.url, "due_within_days", ("garbage", "-1", "10000000", HUGE)
        )


class DataAccessHistoryTest(QueryParameterTest):
    def setUp(self):
        super().setUp()
        self.user = factories.UserFactory()
        self.url = factories.UserFactory.get_url(self.user, "data_access_history")
        for day in (1, 2, 3):
            entry = UserDataAccessLog.objects.create(
                target_user=self.user,
                accessor=self.staff,
                accessor_type="staff",
                accessed_fields=["email"],
            )
            UserDataAccessLog.objects.filter(pk=entry.pk).update(
                timestamp=datetime(2026, 5, day, 12, tzinfo=UTC)
            )

    def test_dates_are_inclusive_and_an_empty_one_is_ignored(self):
        for params, count in (
            ({"start_date": "2026-05-02"}, 2),
            ({"end_date": "2026-05-02"}, 2),
            ({"start_date": "2026-05-02", "end_date": "2026-05-02"}, 1),
            ({"start_date": "", "end_date": ""}, 3),
        ):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(len(response.data), count)

    def test_bad_query_value_is_refused(self):
        for name in ("start_date", "end_date"):
            self.assert_refused(self.url, name, ("garbage", "-1", "2026-02-30", HUGE))


class InvitationScopeTypeTest(QueryParameterTest):
    def test_known_type_filters(self):
        invitation = users_factories.ProjectInvitationFactory()
        users_factories.CustomerInvitationFactory()

        self.assertEqual(
            self.list_uuids(
                users_factories.InvitationBaseFactory.get_list_url(),
                scope_type="project",
            ),
            {invitation.uuid.hex},
        )

    def test_bad_query_value_is_refused(self):
        for factory in (
            users_factories.InvitationBaseFactory,
            users_factories.GroupInvitationBaseFactory,
        ):
            self.assert_refused(
                factory.get_list_url(), "scope_type", ("garbage", "structure.project")
            )


class TimestampTest(QueryParameterTest):
    def test_events_are_filtered_by_timestamp(self):
        event = EventFactory()

        self.assertIn(event.uuid.hex, self.list_uuids("/api/events/", created_from=1))
        self.assertNotIn(event.uuid.hex, self.list_uuids("/api/events/", created_to=1))

    def test_bad_query_value_is_refused(self):
        for route in (
            "events",
            "system-logs",
            "my-notifications",
            "notification-deliveries",
        ):
            for name in ("created_from", "created_to"):
                self.assert_refused(
                    f"/api/{route}/", name, ("garbage", "253402387200", HUGE)
                )


class HistoryTest(QueryParameterTest):
    def setUp(self):
        super().setUp()
        self.customer = factories.CustomerFactory()

    def test_bad_query_value_is_refused(self):
        url = factories.CustomerFactory.get_url(self.customer, "history")
        for name in ("created_before", "created_after"):
            self.assert_refused(url, name, ("garbage", HUGE))
        url = factories.CustomerFactory.get_url(self.customer, "history/at")
        self.assert_refused(url, "timestamp", ("garbage", HUGE))

    def test_first_and_last_moments_are_accepted(self):
        url = factories.CustomerFactory.get_url(self.customer, "history")
        for name in ("created_before", "created_after"):
            for value in (
                "0001-01-01T00:00:00",
                "0001-01-01T00:00:00+14:00",
                "9999-12-31T23:59:59",
                "9999-12-31T23:59:59-12:00",
            ):
                with self.subTest(name=name, value=value):
                    response = self.client.get(url, {name: value})

                    self.assertEqual(response.status_code, status.HTTP_200_OK)
