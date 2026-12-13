"""The ``section`` filter of a user's notifications
(waldur/waldur-mastermind#1655)."""

from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase
from django.urls import include, path
from django.utils import timezone
from drf_spectacular.settings import spectacular_settings
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import hooks as core_hooks
from waldur_core.core.models import User
from waldur_core.core.openapi_generators import WaldurSchemaGenerator
from waldur_core.core.routers import SortedDefaultRouter
from waldur_core.logging import views
from waldur_core.logging.models import EmailLog, NotificationDelivery
from waldur_core.structure.tests import factories as structure_factories

MY_NOTIFICATIONS = "/api/my-notifications/"
DELIVERIES = "/api/notification-deliveries/"
ADDRESS = "alice@example.com"


def make_delivery(user=None, email=ADDRESS, key="app.event"):
    return NotificationDelivery.objects.create(
        user=user,
        email=email,
        notification_key=key,
        subject="Subject",
        body_text="Text",
        status=NotificationDelivery.Status.SENT,
    )


class SectionFilterTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        self.proposal = make_delivery(self.user, key="proposal.review_assigned")
        self.invoice = make_delivery(self.user, key="invoices.notification")
        self.marketplace = make_delivery(self.user, key="marketplace.notify_consumer")
        # A key that only starts like a section is not in it.
        self.lookalike = make_delivery(
            self.user, key="marketplace_remote.notification_about_project_details"
        )
        make_delivery(structure_factories.UserFactory(), key="proposal.other")
        self.client.force_authenticate(self.user)

    def uuids(self, url=MY_NOTIFICATIONS, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["uuid"] for row in response.data}

    def test_a_section_lists_only_its_own_rows(self):
        self.assertEqual(self.uuids(section="proposal"), {self.proposal.uuid.hex})
        self.assertEqual(self.uuids(section="marketplace"), {self.marketplace.uuid.hex})

    def test_several_sections_combine_with_or(self):
        self.assertEqual(
            self.uuids(section=["proposal", "invoices"]),
            {self.proposal.uuid.hex, self.invoice.uuid.hex},
        )

    def test_it_combines_with_the_other_filters(self):
        NotificationDelivery.objects.filter(pk=self.invoice.pk).update(
            seen_at=timezone.now()
        )
        self.assertEqual(
            self.uuids(section=["proposal", "invoices"], unseen="true"),
            {self.proposal.uuid.hex},
        )

    def test_an_unknown_section_is_refused_with_the_choices(self):
        response = self.client.get(MY_NOTIFICATIONS, {"section": "nope"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        [message] = response.data["section"]
        self.assertIn("nope", message)
        self.assertIn("proposal, structure, support", message)

    def test_staff_filter_every_users_rows_by_section(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        self.assertEqual(
            self.uuids(DELIVERIES, section="proposal"),
            {
                self.proposal.uuid.hex,
                NotificationDelivery.objects.get(
                    notification_key="proposal.other"
                ).uuid.hex,
            },
        )
        response = self.client.get(DELIVERIES, {"section": "nope"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_config(NOTIFICATIONS_MATCH_BY_ADDRESS=True)
class MatchedSectionFilterTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=self.user.pk).update(
            date_joined=timezone.now() - timedelta(days=30)
        )
        self.user.refresh_from_db()
        self.client.force_authenticate(self.user)
        self.own = make_delivery(self.user, key="proposal.review_assigned")
        self.matched = make_delivery(key="proposal.new_review_submitted")
        self.matched_other = make_delivery(key="invoices.notification")
        self.log = EmailLog.objects.create(
            subject="Old mail", body="Body", emails=[ADDRESS]
        )

    def listed(self, **params):
        response = self.client.get(MY_NOTIFICATIONS, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def test_matched_records_are_filtered_and_log_rows_left_out(self):
        rows = self.listed()
        self.assertEqual(len(rows), 4)

        rows = self.listed(section="proposal")

        self.assertEqual(
            {(row["uuid"], row["matched_by_address"]) for row in rows},
            {(self.own.uuid.hex, False), (self.matched.uuid.hex, True)},
        )
        self.assertEqual(
            {row["uuid"] for row in self.listed(section=["proposal", "invoices"])},
            {self.own.uuid.hex, self.matched.uuid.hex, self.matched_other.uuid.hex},
        )

    def test_an_unknown_section_is_refused(self):
        response = self.client.get(MY_NOTIFICATIONS, {"section": "nope"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class SectionSchemaTest(SimpleTestCase):
    def test_the_sections_are_an_enum_on_both_lists(self):
        router = SortedDefaultRouter()
        router.register("my-notifications", views.MyNotificationViewSet, "mine")
        router.register(
            "notification-deliveries", views.NotificationDeliveryViewSet, "all"
        )
        generator = WaldurSchemaGenerator(patterns=[path("api/", include(router.urls))])
        # The project's hooks work on the whole API; the enum stays inline.
        with mock.patch.object(spectacular_settings, "POSTPROCESSING_HOOKS", []):
            schema = generator.get_schema(request=None, public=True)
        sections = sorted(core_hooks.get_notifications())
        self.assertIn("proposal", sections)

        for url in (MY_NOTIFICATIONS, DELIVERIES):
            [parameter] = [
                p
                for p in schema["paths"][url]["get"]["parameters"]
                if p.get("name") == "section"
            ]
            self.assertEqual(parameter["schema"]["type"], "array")
            self.assertEqual(parameter["schema"]["items"]["enum"], sections)
