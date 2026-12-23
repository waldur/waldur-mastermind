import datetime
import importlib
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

from django.apps import apps as django_apps
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import recorded_recipients
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.media import models as media_models
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.feedback import audience, models, tasks, utils
from waldur_mastermind.feedback.tests import factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.support import models as support_models

Rule = models.FeedbackAudienceRule
Report = models.FeedbackReport


def image_file(image_format="PNG", size=(40, 30), name="shot.png"):
    output = BytesIO()
    Image.new("RGB", size, "white").save(output, image_format)
    return SimpleUploadedFile(name, output.getvalue())


def rule(collector, user_kinds=None, **relations):
    item = Rule.objects.create(collector=collector, user_kinds=user_kinds or [])
    for name, values in relations.items():
        if name.startswith("user_"):
            setattr(item, name, values)
        else:
            getattr(item, name).set(values)
    item.save()
    return item


class AudienceRulesTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.collector = factories.FeedbackCollectorFactory(audience_rules=[])

    def matches(self, user):
        return audience.is_in_audience(self.collector, user)

    def test_role_within_organisation(self):
        rule(
            self.collector,
            roles=[ProjectRole.MANAGER],
            customers=[self.fixture.customer],
        )
        self.assertTrue(self.matches(self.fixture.manager))
        elsewhere = structure_fixtures.ProjectFixture()
        self.assertFalse(self.matches(elsewhere.manager))
        self.assertFalse(self.matches(self.fixture.member))

    def test_email_pattern_must_match_the_whole_address(self):
        rule(self.collector, user_email_patterns=[r".*@example\.org"])
        user = structure_factories.UserFactory(email="a@example.org")
        self.assertTrue(self.matches(user))
        user.email = "a@example.org.evil.net"
        user.save()
        self.assertFalse(self.matches(user))

    def test_rules_combine_with_or_and_conditions_with_and(self):
        rule(
            self.collector,
            user_email_patterns=[r".*@example\.org"],
            user_affiliations=["staff"],
        )
        user = structure_factories.UserFactory(email="a@example.org")
        # Unlike the mixin's own OR group, both must hold inside a rule.
        self.assertFalse(self.matches(user))
        user.affiliations = ["staff"]
        user.save()
        self.assertTrue(self.matches(user))

        other = structure_factories.UserFactory(email="b@elsewhere.org")
        self.assertFalse(self.matches(other))
        rule(self.collector, users=[other])
        self.assertTrue(self.matches(other))

    def test_no_rules_matches_nobody(self):
        self.assertFalse(self.matches(self.fixture.owner))
        self.assertEqual(audience.get_audience_size(self.collector), 0)

    def test_offering_consumers(self):
        resource = marketplace_factories.ResourceFactory(project=self.fixture.project)
        rule(self.collector, offerings=[resource.offering])
        self.assertTrue(self.matches(self.fixture.admin))
        self.assertFalse(self.matches(structure_fixtures.ProjectFixture().admin))

    def test_offering_size_checks_only_consumers(self):
        resource = marketplace_factories.ResourceFactory(project=self.fixture.project)
        child = marketplace_factories.OfferingFactory(parent=resource.offering)
        other = structure_fixtures.ProjectFixture()
        marketplace_factories.ResourceFactory(project=other.project, offering=child)
        rule(self.collector, offerings=[resource.offering])
        admins = {self.fixture.admin, other.admin}
        bystanders = [structure_fixtures.ProjectFixture().admin for _ in range(3)]
        self.assertEqual(len(bystanders), 3)
        with mock.patch.object(
            audience, "evaluate_rule", wraps=audience.evaluate_rule
        ) as evaluate:
            self.assertEqual(audience.get_audience_size(self.collector), 2)
        self.assertEqual({call.args[1] for call in evaluate.call_args_list}, admins)

    def test_size_agrees_with_matching(self):
        rule(
            self.collector,
            roles=[CustomerRole.OWNER],
            customers=[self.fixture.customer],
        )
        rule(self.collector, user_kinds=["support"])
        support = structure_factories.UserFactory(is_support=True)
        owner = self.fixture.owner  # The fixture creates it when first read.
        self.assertEqual(audience.get_audience_size(self.collector), 2)
        self.assertTrue(self.matches(support))
        self.assertTrue(self.matches(owner))


class CollectorApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.url = factories.FeedbackCollectorFactory.get_list_url()

    def create(self, user, **overrides):
        self.client.force_authenticate(user)
        payload = {
            "name": "Pilot",
            "audience_rules": [
                {
                    "roles": [ProjectRole.MANAGER.uuid.hex],
                    "customers": [self.fixture.customer.uuid.hex],
                },
                {"user_email_patterns": [r".*@example\.org"]},
            ],
            **overrides,
        }
        return self.client.post(self.url, payload, format="json")

    def test_staff_and_support_create_and_edit(self):
        for user in (self.fixture.staff, self.fixture.global_support):
            response = self.create(user)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(len(response.data["audience_rules"]), 2)
            response = self.client.patch(
                factories.FeedbackCollectorFactory.get_url(
                    models.FeedbackCollector.objects.get(uuid=response.data["uuid"])
                ),
                {"audience_rules": [{"user_kinds": ["regular"]}]},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                response.data["audience_rules"][0]["user_kinds"], ["regular"]
            )

    def test_others_cannot(self):
        self.assertEqual(
            self.create(self.fixture.owner).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_rule_without_conditions_is_refused(self):
        response = self.create(self.fixture.staff, audience_rules=[{}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_and_dangerous_patterns_are_refused(self):
        for pattern in ("[unclosed", "(a+)+$"):
            response = self.create(
                self.fixture.staff,
                audience_rules=[{"user_email_patterns": [pattern]}],
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_available_picks_the_highest_priority_open_match(self):
        factories.FeedbackCollectorFactory(priority=1)
        best = factories.FeedbackCollectorFactory(priority=5)
        factories.FeedbackCollectorFactory(priority=9, is_active=False)
        factories.FeedbackCollectorFactory(
            priority=9, ends_at=timezone.now() - datetime.timedelta(days=1)
        )
        factories.FeedbackCollectorFactory(priority=9, audience_rules=[])
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(
            factories.FeedbackCollectorFactory.get_list_url("available")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], best.uuid.hex)

    def test_available_is_empty_outside_every_audience(self):
        factories.FeedbackCollectorFactory()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.FeedbackCollectorFactory.get_list_url("available")
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_size_and_check_user_agree_with_available(self):
        collector = factories.FeedbackCollectorFactory(audience_rules=[])
        rule(collector, roles=[CustomerRole.OWNER])
        # The fixture creates the owner when first read.
        self.assertIsNotNone(self.fixture.owner)
        self.client.force_authenticate(self.fixture.staff)
        size = self.client.get(
            factories.FeedbackCollectorFactory.get_url(collector, "audience_size")
        )
        self.assertEqual(size.data["count"], 1)
        check = self.client.get(
            factories.FeedbackCollectorFactory.get_url(collector, "check_user"),
            {"user_uuid": self.fixture.owner.uuid.hex},
        )
        self.assertTrue(check.data["matched"])
        self.assertEqual(check.data["rules"][0]["conditions"][0]["condition"], "roles")
        self.client.force_authenticate(self.fixture.owner)
        available = self.client.get(
            factories.FeedbackCollectorFactory.get_list_url("available")
        )
        self.assertEqual(available.data["uuid"], collector.uuid.hex)

    def test_size_and_check_user_are_staff_and_support_only(self):
        collector = factories.FeedbackCollectorFactory()
        self.client.force_authenticate(self.fixture.owner)
        for action in ("audience_size", "check_user"):
            response = self.client.get(
                factories.FeedbackCollectorFactory.get_url(collector, action),
                {"user_uuid": self.fixture.owner.uuid.hex},
            )
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )

    def test_preview_counts_unsaved_rules_and_saves_nothing(self):
        owner = self.fixture.owner
        collectors = models.FeedbackCollector.objects.count()
        rules = Rule.objects.count()
        self.client.force_authenticate(self.fixture.global_support)
        response = self.client.post(
            factories.FeedbackCollectorFactory.get_list_url("audience_preview"),
            {
                "audience_rules": [{"roles": [CustomerRole.OWNER.uuid.hex]}],
                "user": owner.uuid.hex,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertTrue(response.data["check"]["matched"])
        self.assertEqual(models.FeedbackCollector.objects.count(), collectors)
        self.assertEqual(Rule.objects.count(), rules)

    def test_preview_is_staff_and_support_only(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.FeedbackCollectorFactory.get_list_url("audience_preview"),
            {"audience_rules": [{"user_kinds": ["regular"]}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ReportApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = self.fixture.admin
        self.collector = factories.FeedbackCollectorFactory()

    def send(self, user=None, collector=None, **overrides):
        self.client.force_authenticate(user or self.user)
        payload = {
            "collector": (collector or self.collector).uuid.hex,
            "sentiment": "negative",
            "comment": "The button does nothing.",
            **overrides,
        }
        return self.client.post(
            factories.FeedbackReportFactory.get_list_url(), payload, format="multipart"
        )

    def test_context_arrives_as_json_alongside_a_screenshot(self):
        response = self.send(
            screenshot=image_file(),
            context='{"path": "/marketplace/", "element": {"selector": "#buy"}}',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(Report.objects.get().context["element"], {"selector": "#buy"})

    def test_user_in_audience_sends_and_event_is_logged(self):
        response = self.send(screenshot=image_file())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        report = Report.objects.get()
        self.assertEqual(report.user, self.user)
        self.assertEqual(report.organization_names, [self.fixture.customer.name])
        self.assertTrue(
            logging_models.Event.objects.filter(
                event_type=EventType.FEEDBACK_REPORT_CREATED
            ).exists()
        )

    def test_sending_ignores_triage_fields_even_for_staff(self):
        staff = self.fixture.staff
        self.collector.audience_rules.update(user_kinds=["staff"])
        response = self.send(
            user=staff, state="done", internal_note="x", resolution_message="y"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        report = Report.objects.get()
        self.assertEqual(report.state, Report.States.NEW)
        self.assertEqual(report.internal_note, "")
        self.assertEqual(report.resolution_message, "")

    def test_huge_bitmap_is_refused_before_decoding(self):
        with mock.patch(
            "waldur_mastermind.feedback.serializers.SCREENSHOT_MAX_PIXELS", 100
        ):
            response = self.send(screenshot=image_file())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_other_formats_never_reach_their_decoder(self):
        eps = SimpleUploadedFile(
            "a.png", b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\nshowpage\n"
        )
        with mock.patch("PIL.EpsImagePlugin.Ghostscript") as ghostscript:
            response = self.send(screenshot=eps)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        ghostscript.assert_not_called()

    def test_user_outside_audience_is_refused(self):
        collector = factories.FeedbackCollectorFactory(audience_rules=[])
        rule(collector, user_kinds=["staff"])
        self.assertEqual(
            self.send(collector=collector).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_closed_collector_is_refused(self):
        self.collector.is_active = False
        self.collector.save()
        self.assertEqual(self.send().status_code, status.HTTP_403_FORBIDDEN)

    def test_no_collector_is_refused(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.FeedbackReportFactory.get_list_url(),
            {"collector": None, "sentiment": "idea", "comment": "x"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_screenshot_refused_when_collector_disallows_it(self):
        self.collector.allow_screenshots = False
        self.collector.save()
        response = self.send(screenshot=image_file())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_screenshot_is_reencoded_and_capped(self):
        response = self.send(screenshot=image_file("JPEG", (4000, 1000), "a.jpg"))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        report = Report.objects.get()
        with report.screenshot.open("rb") as stored:
            image = Image.open(stored)
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(max(image.size), 1920)

    def test_non_image_and_oversized_files_are_refused(self):
        text = SimpleUploadedFile("a.png", b"not an image")
        self.assertEqual(
            self.send(screenshot=text).status_code, status.HTTP_400_BAD_REQUEST
        )
        gif = image_file("GIF", name="a.gif")
        self.assertEqual(
            self.send(screenshot=gif).status_code, status.HTTP_400_BAD_REQUEST
        )
        big = SimpleUploadedFile("a.png", b"0" * (5 * 1024 * 1024 + 1))
        self.assertEqual(
            self.send(screenshot=big).status_code, status.HTTP_400_BAD_REQUEST
        )

    def test_unknown_context_keys_are_refused(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.FeedbackReportFactory.get_list_url(),
            {
                "collector": self.collector.uuid.hex,
                "sentiment": "idea",
                "comment": "x",
                "context": {"cookies": "secret"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_authors_see_only_their_own_without_triage_fields(self):
        mine = factories.FeedbackReportFactory(user=self.user, internal_note="x")
        factories.FeedbackReportFactory()
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.FeedbackReportFactory.get_list_url())
        self.assertEqual([row["uuid"] for row in response.data], [mine.uuid.hex])
        for field in ("internal_note", "assignee", "tags"):
            self.assertNotIn(field, response.data[0])

    def test_staff_can_list_only_their_own(self):
        staff = self.fixture.staff
        mine = factories.FeedbackReportFactory(user=staff)
        factories.FeedbackReportFactory()
        self.client.force_authenticate(staff)
        response = self.client.get(
            factories.FeedbackReportFactory.get_list_url(),
            {"user_uuid": staff.uuid.hex},
        )
        self.assertEqual([row["uuid"] for row in response.data], [mine.uuid.hex])

    def test_a_report_names_the_micro_app_it_came_from(self):
        response = self.send(
            context='{"micro_app": "ai-inference", "path": "/ai-inference/"}'
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        report = Report.objects.get()
        self.assertEqual(report.context["micro_app"], "ai-inference")
        factories.FeedbackReportFactory(context={"micro_app": "my-infrastructure"})
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.FeedbackReportFactory.get_list_url(),
            {"micro_app": "ai-inference"},
        )
        self.assertEqual([row["uuid"] for row in response.data], [report.uuid.hex])

    def test_staff_search_reports_by_comment_name_or_email(self):
        author = structure_factories.UserFactory(
            first_name="Jüri", last_name="Õunapuu", email="juri@example.com"
        )
        report = factories.FeedbackReportFactory(
            user=author, comment="The export button fails."
        )
        factories.FeedbackReportFactory(comment="All good.")
        self.client.force_authenticate(self.fixture.staff)
        url = factories.FeedbackReportFactory.get_list_url()
        for query in ("export button", "Jüri Õunapuu", "juri ounapuu", "juri@example"):
            response = self.client.get(url, {"query": query})
            self.assertEqual(response.status_code, status.HTTP_200_OK, query)
            self.assertEqual(
                [row["uuid"] for row in response.data], [report.uuid.hex], query
            )

    def test_authors_cannot_probe_triage_fields_by_filtering(self):
        mine = factories.FeedbackReportFactory(user=self.user, tags=["spam"])
        url = factories.FeedbackReportFactory.get_list_url()
        self.client.force_authenticate(self.user)
        for query in (
            {"tag": "spam"},
            {"tag": "other"},
            {"assignee_uuid": mine.uuid.hex},
        ):
            response = self.client.get(url, query)
            self.assertEqual([row["uuid"] for row in response.data], [mine.uuid.hex])
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(self.client.get(url, {"tag": "other"}).data, [])

    def test_support_can_triage_and_closing_sets_closed_at(self):
        report = factories.FeedbackReportFactory()
        support = self.fixture.global_support
        self.client.force_authenticate(support)
        response = self.client.patch(
            factories.FeedbackReportFactory.get_url(report),
            {
                "state": "done",
                "assignee": support.uuid.hex,
                "tags": ["ux"],
                "internal_note": "Fixed in 8.3",
                "resolution_message": "Thanks, fixed.",
                "comment": "rewritten",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        report.refresh_from_db()
        self.assertEqual(report.assignee, support)
        self.assertIsNotNone(report.closed_at)
        self.assertEqual(report.comment, "Something is broken.")

    def test_authors_cannot_triage(self):
        report = factories.FeedbackReportFactory(user=self.user)
        self.client.force_authenticate(self.user)
        response = self.client.patch(
            factories.FeedbackReportFactory.get_url(report),
            {"state": "done"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_closing_with_a_reply_notifies_the_author(self):
        structure_factories.NotificationFactory(
            key="feedback.report_closed", enabled=True
        )
        report = factories.FeedbackReportFactory(user=self.user)
        self.client.force_authenticate(self.fixture.staff)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(
                factories.FeedbackReportFactory.get_url(report),
                {"state": "done", "resolution_message": "Fixed."},
                format="json",
            )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        # Recorded for the author's account (waldur/waldur-mastermind#1654).
        self.assertEqual(
            recorded_recipients("feedback.report_closed"),
            {(self.user, self.user.email)},
        )

    def test_screenshot_download_is_for_author_staff_and_support(self):
        self.send(screenshot=image_file())
        report = Report.objects.get()
        file = media_models.File.objects.get(name=report.screenshot.name)
        url = reverse("media", kwargs={"uuid": file.uuid.hex})
        for user, expected in (
            (self.user, status.HTTP_200_OK),
            (self.fixture.staff, status.HTTP_200_OK),
            (self.fixture.global_support, status.HTTP_200_OK),
            (self.fixture.owner, status.HTTP_404_NOT_FOUND),
        ):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(url).status_code, expected)


BASIC = override_config(
    WALDUR_SUPPORT_ENABLED=True,
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE="basic",
    WALDUR_SUPPORT_AUTO_ASSIGN=False,
)


@BASIC
class EscalateTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.client.force_authenticate(self.fixture.admin)
        collector = factories.FeedbackCollectorFactory()
        output = BytesIO()
        Image.new("RGB", (10, 10)).save(output, "PNG")
        self.client.post(
            factories.FeedbackReportFactory.get_list_url(),
            {
                "collector": collector.uuid.hex,
                "sentiment": "negative",
                "comment": "Broken",
                "screenshot": SimpleUploadedFile("a.png", output.getvalue()),
            },
            format="multipart",
        )
        self.report = Report.objects.get()
        self.url = factories.FeedbackReportFactory.get_url(self.report, "escalate")

    def test_escalate_creates_linked_issue_with_screenshot(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.report.refresh_from_db()
        issue = self.report.issue
        self.assertEqual(issue.caller, self.fixture.admin)
        self.assertEqual(
            support_models.Attachment.objects.filter(issue=issue).count(), 1
        )
        self.assertEqual(
            self.client.post(self.url).status_code, status.HTTP_400_BAD_REQUEST
        )

    def test_summary_is_one_line(self):
        self.report.comment = "First line\r\nsecond line"
        self.report.save()
        self.client.force_authenticate(self.fixture.staff)
        self.client.post(self.url)
        self.report.refresh_from_db()
        self.assertEqual(self.report.issue.summary, "Feedback: First line second line")

    @override_config(WALDUR_SUPPORT_ENABLED=False)
    def test_refused_when_support_is_disabled(self):
        self.client.force_authenticate(self.fixture.staff)
        self.assertEqual(
            self.client.post(self.url).status_code, status.HTTP_400_BAD_REQUEST
        )


class RetentionTest(TestCase):
    def report(self, state, closed_days_ago):
        report = factories.FeedbackReportFactory(
            state=state,
            closed_at=timezone.now() - datetime.timedelta(days=closed_days_ago),
        )
        report.screenshot.save("a.webp", image_file("WEBP", name="a.webp"))
        return report

    @override_config(FEEDBACK_SCREENSHOT_RETENTION_DAYS=30)
    def test_old_closed_screenshots_go_and_open_ones_stay(self):
        old = self.report(Report.States.DONE, 40)
        recent = self.report(Report.States.DONE, 10)
        still_open = self.report(Report.States.NEW, 40)
        tasks.delete_old_screenshots()
        for report, kept in ((old, False), (recent, True), (still_open, True)):
            report.refresh_from_db()
            self.assertEqual(bool(report.screenshot), kept)

    @override_config(FEEDBACK_SCREENSHOT_RETENTION_DAYS=0)
    def test_zero_keeps_them(self):
        old = self.report(Report.States.DONE, 400)
        self.assertEqual(utils.delete_old_screenshots(), 0)
        old.refresh_from_db()
        self.assertTrue(old.screenshot)


class ReportDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.author = self.fixture.admin
        self.report = self.make_report()

    def make_report(self, **kwargs):
        report = factories.FeedbackReportFactory(user=self.author, **kwargs)
        report.screenshot.save("a.webp", image_file("WEBP", name="a.webp"))
        return report

    def delete(self, user, report=None):
        self.client.force_authenticate(user)
        return self.client.delete(
            factories.FeedbackReportFactory.get_url(report or self.report)
        )

    def bulk_delete(self, user, uuids):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.FeedbackReportFactory.get_list_url("bulk_delete"),
            {"uuids": uuids},
            format="json",
        )

    def deleted_events(self):
        return logging_models.Event.objects.filter(
            event_type=EventType.FEEDBACK_REPORT_DELETED
        )

    def test_staff_deletes_report_and_its_screenshot(self):
        name = self.report.screenshot.name
        self.assertTrue(media_models.File.objects.filter(name=name).exists())
        response = self.delete(self.fixture.staff)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Report.objects.filter(pk=self.report.pk).exists())
        self.assertFalse(media_models.File.objects.filter(name=name).exists())

    def test_support_and_author_may_not_delete(self):
        for user in (self.fixture.global_support, self.author):
            self.assertEqual(self.delete(user).status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Report.objects.filter(pk=self.report.pk).exists())

    def test_delete_logs_who_and_which_without_the_comment(self):
        self.delete(self.fixture.staff)
        event = self.deleted_events().get()
        self.assertEqual(event.context["user_uuid"], self.fixture.staff.uuid.hex)
        self.assertEqual(event.context["report_uuids"], [self.report.uuid.hex])
        self.assertEqual(event.context["count"], 1)
        self.assertNotIn(self.report.comment, str(event.context))
        self.assertNotIn(self.report.comment, event.message)

    def test_a_report_already_gone_is_not_logged_again(self):
        # As a concurrent delete sees it once the first one has committed.
        stale = Report.objects.get(pk=self.report.pk)
        self.assertEqual(utils.delete_reports([self.report], self.fixture.staff), 1)
        self.assertEqual(utils.delete_reports([stale], self.fixture.staff), 0)
        self.assertEqual(self.deleted_events().count(), 1)

    def test_staff_bulk_deletes_every_listed_report(self):
        other = self.make_report()
        kept = self.make_report()
        response = self.bulk_delete(
            self.fixture.staff, [self.report.uuid.hex, other.uuid.hex]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"count": 2})
        self.assertEqual(list(Report.objects.all()), [kept])
        event = self.deleted_events().get()
        self.assertEqual(
            sorted(event.context["report_uuids"]),
            sorted([self.report.uuid.hex, other.uuid.hex]),
        )
        self.assertEqual(event.context["count"], 2)

    def test_bulk_delete_with_unknown_uuid_deletes_nothing(self):
        unknown = "0" * 32
        response = self.bulk_delete(self.fixture.staff, [self.report.uuid.hex, unknown])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(unknown, str(response.data["uuids"]))
        self.assertTrue(Report.objects.filter(pk=self.report.pk).exists())
        self.assertFalse(self.deleted_events().exists())

    def test_support_and_author_may_not_bulk_delete(self):
        for user in (self.fixture.global_support, self.author):
            self.assertEqual(
                self.bulk_delete(user, [self.report.uuid.hex]).status_code,
                status.HTTP_403_FORBIDDEN,
            )
        self.assertTrue(Report.objects.filter(pk=self.report.pk).exists())

    def test_duplicate_of_deleted_report_stays_without_the_link(self):
        duplicate = self.make_report(
            duplicate_of=self.report, state=Report.States.DUPLICATE
        )
        self.delete(self.fixture.staff)
        duplicate.refresh_from_db()
        self.assertIsNone(duplicate.duplicate_of)

    @BASIC
    def test_escalated_support_request_keeps_its_copy(self):
        self.client.force_authenticate(self.fixture.staff)
        self.client.post(
            factories.FeedbackReportFactory.get_url(self.report, "escalate")
        )
        self.report.refresh_from_db()
        issue = self.report.issue
        attachment = support_models.Attachment.objects.get(issue=issue)
        self.delete(self.fixture.staff)
        self.assertTrue(support_models.Issue.objects.filter(pk=issue.pk).exists())
        attachment.refresh_from_db()
        with attachment.file.open("rb") as stored:
            self.assertTrue(stored.read())

    def test_deleting_the_author_removes_the_screenshot_too(self):
        name = self.report.screenshot.name
        self.author.delete()
        self.assertFalse(media_models.File.objects.filter(name=name).exists())

    def test_filter_by_duplicate_of(self):
        duplicate = self.make_report(duplicate_of=self.report)
        self.make_report()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.FeedbackReportFactory.get_list_url(),
            {"duplicate_of_uuid": self.report.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item["uuid"] for item in response.data], [duplicate.uuid.hex])


class AudienceMigrationTest(test.APITestCase):
    """The data migration asks exactly the users the old audiences asked."""

    migration = importlib.import_module(
        "waldur_mastermind.feedback.migrations.0002_audience_rules_collectors_reports"
    )

    def convert(self, survey, old_audience):
        survey.audience_rules.all().delete()
        # The model no longer has the column; the migration reads it off the
        # historical model, which a plain attribute stands in for here.
        survey.audience = old_audience
        surveys = SimpleNamespace(objects=SimpleNamespace(all=lambda: [survey]))
        registry = mock.Mock()
        registry.get_model.side_effect = lambda app, name: (
            surveys if name == "FeedbackSurvey" else django_apps.get_model(app, name)
        )
        self.migration.convert_audiences(registry, None)

    def asked(self, survey, user):
        return audience.get_audience_customers(survey, user) is not None

    def test_old_cases_ask_the_same_users(self):
        fixture = structure_fixtures.ProjectFixture()
        other = structure_fixtures.ProjectFixture()
        offering = marketplace_factories.OfferingFactory()
        marketplace_factories.ResourceFactory(
            project=fixture.project, offering=offering
        )
        marketplace_factories.ResourceFactory(project=other.project, offering=offering)
        survey = factories.FeedbackSurveyFactory()
        missing = "0" * 32
        cases = [
            ({"all_users": True}, fixture.admin, True),
            ({"all_users": True}, fixture.staff, False),
            ({"customers": [{"uuid": fixture.customer.uuid.hex}]}, fixture.admin, True),
            ({"customers": [fixture.customer.uuid.hex, "junk"]}, other.admin, False),
            ({"offerings": [{"uuid": offering.uuid.hex}]}, other.admin, True),
            (
                {
                    "customers": [{"uuid": fixture.customer.uuid.hex}],
                    "offerings": [{"uuid": offering.uuid.hex}],
                },
                other.admin,
                False,
            ),
            (
                {
                    "customers": [{"uuid": fixture.customer.uuid.hex}],
                    "offerings": [{"uuid": offering.uuid.hex}],
                },
                fixture.admin,
                True,
            ),
            ({}, fixture.admin, False),
            # Organisations or offerings deleted since: still nobody.
            ({"customers": [{"uuid": missing}]}, fixture.admin, False),
            ({"offerings": [{"uuid": missing}]}, fixture.admin, False),
            (
                {
                    "customers": [{"uuid": missing}],
                    "offerings": [{"uuid": offering.uuid.hex}],
                },
                fixture.admin,
                False,
            ),
        ]
        for old_audience, user, expected in cases:
            with self.subTest(audience=old_audience, user=user.username):
                self.convert(survey, old_audience)
                self.assertEqual(self.asked(survey, user), expected)
