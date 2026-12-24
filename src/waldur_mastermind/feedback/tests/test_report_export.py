import csv
import io
import json
import zipfile
from types import SimpleNamespace
from unittest import mock

from django.core.files.base import ContentFile
from django.test import SimpleTestCase
from rest_framework import status, test

from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.feedback import exports, models
from waldur_mastermind.feedback.tests import factories

Report = factories.FeedbackReportFactory
SCREENSHOT = b"RIFF fake webp"
DEFAULT_OPTIONS = {
    "author": "pseudonym",
    "organizations": "pseudonym",
    "comment": "scrub",
    "timestamps": "date",
    "triage_fields": [],
    "sentry_event_id": False,
}


def author(**kwargs):
    # Username and email stay unique: the factory makes them.
    defaults = {"first_name": "Kaarel", "last_name": "Tamm"}
    return structure_factories.UserFactory(**{**defaults, **kwargs})


def report(user=None, **kwargs):
    defaults = {
        "user": user or author(),
        "organization_names": ["Tartu Observatory"],
        "organization_uuids": ["a" * 32],
        "comment": "Kaarel Tamm here from Tartu Observatory, the page is broken.",
        "context": {
            "route_name": "project.dashboard",
            "route_params": {"uuid": "b" * 32},
            "path": "/projects/" + "b" * 32 + "/",
            "browser": "Firefox 140",
            "viewport": "1920x1080",
            "locale": "en",
            "theme": "dark",
            "frontend_version": "8.1.0",
            "customer_uuid": "a" * 32,
            "project_uuid": "b" * 32,
            "sentry_event_id": "c" * 32,
            "micro_app": "",
            "element": {
                "selector": "#row-" + "d" * 32,
                "label": "Secret project",
                "page": "Secret project / Resources",
            },
        },
        "backend_version": "8.1.0",
        "tags": ["ui"],
        "internal_note": "Called Kaarel about it.",
        "resolution_message": "Fixed, thanks Kaarel.",
    }
    return Report(**{**defaults, **kwargs})


def with_screenshot(item, shareable):
    item.screenshot.save("screenshot.webp", ContentFile(SCREENSHOT))
    item.screenshot_shareable = shareable
    item.save()
    return item


class ExportTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.client.force_authenticate(self.fixture.staff)

    def export(self, query=None, **data):
        url = Report.get_list_url("export")
        if query:
            url += "?" + query
        return self.client.post(url, data, format="json")

    def unpack(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response)
        self.assertEqual(response["Content-Type"], "application/zip")
        content = b"".join(response.streaming_content)
        archive = zipfile.ZipFile(io.BytesIO(content))
        return {name: archive.read(name) for name in archive.namelist()}

    def rows(self, response):
        return json.loads(self.unpack(response)["reports.json"])


class ExportAccessTest(ExportTest):
    def test_staff_get_reports_as_json_and_csv_with_a_manifest(self):
        item = report()
        files = self.unpack(self.export())
        self.assertEqual(
            set(files),
            {"reports.json", "reports.csv", "tickets.csv", "manifest.json"},
        )
        rows = json.loads(files["reports.json"])
        self.assertEqual([row["uuid"] for row in rows], [item.uuid.hex])
        table = list(csv.DictReader(io.StringIO(files["reports.csv"].decode())))
        self.assertEqual(table[0]["uuid"], item.uuid.hex)
        self.assertEqual(table[0]["author"], "User 1")
        manifest = json.loads(files["manifest.json"])
        self.assertEqual(manifest["count"], 1)
        self.assertEqual(manifest["options"]["comment"], "scrub")
        self.assertIn("comment", manifest["fields"])
        self.assertIn("note", manifest)

    def test_support_and_authors_are_refused(self):
        item = report()
        support = structure_factories.UserFactory(is_support=True)
        for user in (support, item.user):
            self.client.force_authenticate(user)
            self.assertEqual(self.export().status_code, status.HTTP_403_FORBIDDEN)


class ExportSelectionTest(ExportTest):
    def test_listed_reports_only(self):
        first, second, _ = report(), report(), report()
        rows = self.rows(self.export(uuids=[first.uuid.hex, second.uuid.hex]))
        self.assertEqual(
            {row["uuid"] for row in rows}, {first.uuid.hex, second.uuid.hex}
        )

    def test_reports_the_filters_match(self):
        idea = report(sentiment="idea")
        report(sentiment="negative")
        rows = self.rows(self.export("sentiment=idea"))
        self.assertEqual([row["uuid"] for row in rows], [idea.uuid.hex])

    def test_selection_is_in_the_manifest(self):
        item = report(sentiment="idea")
        files = self.unpack(self.export("sentiment=idea", uuids=[item.uuid.hex]))
        selection = json.loads(files["manifest.json"])["selection"]
        self.assertEqual(
            selection, {"uuids": [item.uuid.hex], "filters": {"sentiment": "idea"}}
        )

    def test_unknown_report_refuses_the_export(self):
        item = report()
        response = self.export(uuids=[item.uuid.hex, "f" * 32])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("f" * 32, str(response.data["uuids"]))

    def test_no_matching_reports_is_refused(self):
        self.assertEqual(self.export().status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch.object(exports, "MAX_REPORTS", 2)
    def test_over_the_cap_is_refused_and_nothing_is_built(self):
        report(), report(), report()
        with mock.patch.object(exports, "build_zip") as build_zip:
            response = self.export()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Narrow the selection", str(response.data))
        build_zip.assert_not_called()
        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type=EventType.FEEDBACK_REPORTS_EXPORTED
            ).exists()
        )


class ExportAnonymisationTest(ExportTest):
    def test_defaults_leave_nothing_that_names_the_author_or_the_project(self):
        item = report(assignee=self.fixture.staff)
        with_screenshot(item, shareable=True)
        user = item.user
        files = self.unpack(self.export())
        text = b"".join(
            content for name, content in files.items() if name.endswith(("json", "csv"))
        ).decode()
        for value in (
            user.full_name,
            user.first_name,
            user.username,
            user.email,
            user.uuid.hex,
            "Tartu Observatory",
            "a" * 32,
            "b" * 32,
            "d" * 32,
            "Secret project",
            "/projects/",
            "Called",
            self.fixture.staff.full_name,
            "c" * 32,
        ):
            self.assertNotIn(value, text)

    def test_kept_fields(self):
        item = report()
        [row] = self.rows(self.export())
        self.assertEqual(row["route_name"], "project.dashboard")
        self.assertEqual(row["browser"], "Firefox 140")
        self.assertEqual(row["viewport"], "1920x1080")
        self.assertEqual(row["locale"], "en")
        self.assertEqual(row["theme"], "dark")
        self.assertEqual(row["frontend_version"], "8.1.0")
        self.assertEqual(row["backend_version"], "8.1.0")
        self.assertEqual(row["element_selector"], "#row-[uuid]")
        self.assertEqual(row["state"], "new")
        self.assertEqual(row["tags"], ["ui"])
        self.assertEqual(row["created"], item.created.date().isoformat())
        self.assertEqual(row["organizations"], ["Organization 1"])
        self.assertEqual(
            row["comment"], "[user] here from [organization], the page is broken."
        )

    def test_pseudonyms_hold_within_one_export(self):
        anna, boris = author(first_name="Anna"), author(first_name="Boris")
        for user in (anna, boris, anna):
            report(user=user)
        report(user=boris, organization_names=["Other", "Tartu Observatory"])
        rows = self.rows(self.export())
        by_author = {}
        for row in rows:
            by_author.setdefault(row["author"], set()).add(row["uuid"])
        self.assertEqual(sorted(by_author), ["User 1", "User 2"])
        self.assertEqual(sorted(len(uuids) for uuids in by_author.values()), [2, 2])
        organizations = {name for row in rows for name in row["organizations"]}
        self.assertEqual(organizations, {"Organization 1", "Organization 2"})

    def test_options_drop_or_keep(self):
        report()
        [row] = self.rows(
            self.export(
                author="drop",
                organizations="keep",
                comment="as_written",
                timestamps="datetime",
                triage_fields=["internal_note", "resolution_message"],
                sentry_event_id=True,
            )
        )
        self.assertNotIn("author", row)
        self.assertEqual(row["organizations"], ["Tartu Observatory"])
        self.assertIn("Kaarel Tamm", row["comment"])
        self.assertIn("T", row["created"])
        self.assertEqual(row["internal_note"], "Called Kaarel about it.")
        self.assertEqual(row["resolution_message"], "Fixed, thanks Kaarel.")
        self.assertNotIn("assignee", row)
        self.assertEqual(row["sentry_event_id"], "c" * 32)

    def test_triage_texts_are_scrubbed_like_the_comment(self):
        report(assignee=self.fixture.staff)
        [row] = self.rows(
            self.export(
                triage_fields=["internal_note", "assignee"], organizations="drop"
            )
        )
        self.assertNotIn("organizations", row)
        self.assertEqual(row["internal_note"], "Called [user] about it.")
        self.assertEqual(row["assignee"], self.fixture.staff.full_name)


class ExportTicketsTest(ExportTest):
    def test_every_report_carries_its_vendor_ticket(self):
        known = report(backend_id="VEND-7")
        fresh = report()
        files = self.unpack(self.export(uuids=[known.uuid.hex, fresh.uuid.hex]))
        expected = {known.uuid.hex: "VEND-7", fresh.uuid.hex: ""}
        rows = json.loads(files["reports.json"])
        self.assertEqual({row["uuid"]: row["backend_id"] for row in rows}, expected)
        table = csv.DictReader(io.StringIO(files["reports.csv"].decode()))
        self.assertEqual({row["uuid"]: row["backend_id"] for row in table}, expected)
        self.assertIn("backend_id", json.loads(files["manifest.json"])["fields"])

    def test_tickets_csv_lists_every_report_for_the_vendor_to_fill_in(self):
        known = report(backend_id="VEND-7")
        fresh = report()
        files = self.unpack(self.export(uuids=[known.uuid.hex, fresh.uuid.hex]))
        table = list(csv.reader(io.StringIO(files["tickets.csv"].decode())))
        self.assertEqual(table[0], ["uuid", "backend_id"])
        self.assertEqual(
            sorted(table[1:]),
            sorted([[known.uuid.hex, "VEND-7"], [fresh.uuid.hex, ""]]),
        )

    def test_csv_guard_is_undone_on_import(self):
        for value in ("-4711", "=1+1", "VEND-7", "'quoted"):
            self.assertEqual(exports.uncsv_value(exports.csv_value(value)), value)

    def test_filter_by_vendor_ticket_is_in_the_manifest(self):
        report(backend_id="VEND-7")
        files = self.unpack(self.export("has_backend_id=true&backend_id=VEND-7"))
        selection = json.loads(files["manifest.json"])["selection"]
        self.assertIn("VEND-7", json.dumps(selection))


class ExportScreenshotTest(ExportTest):
    def setUp(self):
        super().setUp()
        self.shareable = with_screenshot(report(), shareable=True)
        self.private = with_screenshot(report(), shareable=False)

    def test_only_shareable_screenshots_are_included(self):
        files = self.unpack(self.export())
        path = f"screenshots/{self.shareable.uuid.hex}.webp"
        self.assertEqual(files[path], SCREENSHOT)
        self.assertNotIn(f"screenshots/{self.private.uuid.hex}.webp", files)
        rows = {row["uuid"]: row for row in json.loads(files["reports.json"])}
        self.assertEqual(rows[self.shareable.uuid.hex]["screenshot"], path)
        self.assertIsNone(rows[self.private.uuid.hex]["screenshot"])
        self.assertEqual(json.loads(files["manifest.json"])["screenshot_count"], 1)

    def test_none_leaves_every_screenshot_out(self):
        files = self.unpack(self.export(screenshots="none"))
        self.assertFalse([name for name in files if name.startswith("screenshots/")])
        self.assertNotIn("screenshot", json.loads(files["reports.json"])[0])


class ExportEventTest(ExportTest):
    def test_export_is_logged_with_who_what_and_how(self):
        item = report()
        self.unpack(self.export("sentiment=negative", uuids=[item.uuid.hex]))
        event = logging_models.Event.objects.get(
            event_type=EventType.FEEDBACK_REPORTS_EXPORTED
        )
        self.assertEqual(event.context["user_uuid"], self.fixture.staff.uuid.hex)
        self.assertEqual(event.context["count"], 1)
        self.assertEqual(event.context["options"]["author"], "pseudonym")
        self.assertEqual(event.context["options"]["triage_fields"], [])
        self.assertEqual(
            event.context["selection"],
            {"uuids": [item.uuid.hex], "filters": {"sentiment": "negative"}},
        )


class ExportHardeningTest(ExportTest):
    def test_manifest_withholds_filters_that_name_someone(self):
        item = report()
        query = f"sentiment=negative&user_uuid={item.user.uuid.hex}&query=Kaarel"
        files = self.unpack(self.export(query))
        filters = json.loads(files["manifest.json"])["selection"]["filters"]
        self.assertEqual(
            filters,
            {"sentiment": "negative", "user_uuid": "[withheld]", "query": "[withheld]"},
        )
        event = logging_models.Event.objects.get(
            event_type=EventType.FEEDBACK_REPORTS_EXPORTED
        )
        self.assertEqual(event.context["selection"]["filters"]["query"], "Kaarel")

    def test_csv_cells_do_not_run_as_formulas(self):
        report(comment='=HYPERLINK("http://example.com","x")')
        files = self.unpack(self.export(comment="as_written"))
        [row] = csv.DictReader(io.StringIO(files["reports.csv"].decode()))
        self.assertEqual(row["comment"], '\'=HYPERLINK("http://example.com","x")')

    def test_context_values_that_are_not_text_are_left_out(self):
        report(
            context={
                "browser": {"name": "x"},
                "theme": 1,
                "element": {"selector": 123},
                "sentry_event_id": ["x"],
            }
        )
        [row] = self.rows(self.export(sentry_event_id=True))
        self.assertIsNone(row["browser"])
        self.assertIsNone(row["theme"])
        self.assertIsNone(row["element_selector"])
        self.assertIsNone(row["sentry_event_id"])

    def test_context_values_are_scrubbed(self):
        item = report()
        item.context = {
            **item.context,
            "browser": "Firefox for kaarel@example.org",
            "element": {"selector": f'a[href="/users/{item.user.username}"]'},
            "frontend_version": "8.1.0.1234567",
        }
        item.save()
        [row] = self.rows(self.export())
        self.assertEqual(row["browser"], "Firefox for [email]")
        self.assertEqual(row["element_selector"], 'a[href="/users/[user]"]')
        self.assertEqual(row["frontend_version"], "8.1.0.1234567")

    def test_unreadable_screenshot_is_left_out(self):
        with_screenshot(report(), shareable=True)
        with mock.patch(
            "django.core.files.storage.Storage.open", side_effect=FileNotFoundError
        ):
            files = self.unpack(self.export())
        self.assertIsNone(json.loads(files["reports.json"])[0]["screenshot"])
        self.assertFalse([name for name in files if name.startswith("screenshots/")])

    def test_read_screenshot_is_not_kept_on_the_report(self):
        item = with_screenshot(report(), shareable=True)
        item = models.FeedbackReport.objects.get(pk=item.pk)
        exporter = exports.Exporter(
            {"screenshots": "shareable", **DEFAULT_OPTIONS}, selection={}
        )
        self.assertEqual(exporter.read_screenshot(item), SCREENSHOT)
        # Otherwise every screenshot of the export stays in memory to its end.
        self.assertIsNone(getattr(item.screenshot, "_file", None))

    def test_file_is_closed_when_logging_fails(self):
        report()
        output = io.BytesIO()
        with (
            mock.patch.object(exports, "build_zip", return_value=output),
            mock.patch(
                "waldur_mastermind.feedback.views.event_logger.emit",
                side_effect=RuntimeError,
            ),
            self.assertRaises(RuntimeError),
        ):
            self.export()
        self.assertTrue(output.closed)


class ShareableFlagTest(ExportTest):
    def patch(self, item, user):
        self.client.force_authenticate(user)
        return self.client.patch(
            Report.get_url(item), {"screenshot_shareable": True}, format="json"
        )

    def test_new_reports_are_not_shareable(self):
        self.assertFalse(report().screenshot_shareable)

    def test_staff_and_support_flag_it(self):
        support = structure_factories.UserFactory(is_support=True)
        for user in (self.fixture.staff, support):
            item = report()
            response = self.patch(item, user)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertTrue(response.data["screenshot_shareable"])
            item.refresh_from_db()
            self.assertTrue(item.screenshot_shareable)

    def test_authors_cannot(self):
        item = report()
        response = self.patch(item, item.user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        item.refresh_from_db()
        self.assertFalse(item.screenshot_shareable)

    def test_filter_by_flag(self):
        flagged = with_screenshot(report(), shareable=True)
        with_screenshot(report(), shareable=False)
        response = self.client.get(
            Report.get_list_url(), {"screenshot_shareable": "true"}
        )
        self.assertEqual([row["uuid"] for row in response.data], [flagged.uuid.hex])


class ScrubTest(SimpleTestCase):
    def scrub(self, text, **user):
        defaults = {
            "first_name": "Kaarel",
            "last_name": "Tamm",
            "username": "ktamm",
            "email": "kaarel.tamm@example.org",
        }
        defaults.update(user)
        user = SimpleNamespace(**defaults)
        user.full_name = f"{defaults['first_name']} {defaults['last_name']}".strip()
        organizations = ["Tartu Observatory", "UT"]
        return exports.make_scrubber(user, organizations)(text)

    def assert_scrubbed(self, text, expected):
        self.assertEqual(self.scrub(text), expected)

    def test_author_name_username_and_email(self):
        self.assert_scrubbed("KAAREL TAMM wrote", "[user] wrote")
        self.assert_scrubbed("Kaarel says hi", "[user] says hi")
        self.assert_scrubbed("Ask Tamm.", "Ask [user].")
        self.assert_scrubbed("login ktamm failed", "login [user] failed")
        self.assert_scrubbed("mail kaarel.tamm@example.org now", "mail [user] now")

    def test_short_name_parts_stay(self):
        text = "Al is an alias of Li"
        self.assertEqual(self.scrub(text, first_name="Al", last_name="Li"), text)

    def test_organizations(self):
        self.assert_scrubbed(
            "At tartu observatory and UT, not UTC",
            "At [organization] and [organization], not UTC",
        )

    def test_short_organizations_match_only_in_their_own_case(self):
        self.assert_scrubbed("ut said UT is down", "ut said [organization] is down")

    def test_emails(self):
        self.assert_scrubbed(
            "Write to jane.doe+x@mail.example.com.", "Write to [email]."
        )

    def test_phone_numbers(self):
        for number in ("+372 5123 4567", "(555) 123-4567", "555.123.4567", "51234567"):
            self.assert_scrubbed(f"Call {number} today", "Call [phone] today")

    def test_ip_addresses(self):
        self.assert_scrubbed("From 192.168.10.1.", "From [ip].")
        self.assert_scrubbed("From 2001:db8::8a2e:370:7334 too", "From [ip] too")
        self.assert_scrubbed("From fe80::1 too", "From [ip] too")

    def test_uuids(self):
        value = "0f8fad5b-d9cb-469f-a165-70867728950e"
        self.assert_scrubbed(
            f"Project {value} and {'e' * 32}", "Project [uuid] and [uuid]"
        )

    def test_ordinary_text_stays(self):
        for text in (
            "Since 2026-12-17 the page is slow",
            "On 17.12.2026 at 12:30:45",
            "It crashes since 17.12.2026 14:00",
            "std::vector",
            "Version 8.1.0 broke 3 of 500 rows",
            "999.1.1.1 is not an address",
            "Order 12345 failed",
        ):
            self.assert_scrubbed(text, text)

    def test_numbers_can_be_left_alone(self):
        scrub = exports.make_scrubber(
            SimpleNamespace(
                first_name="Kaarel",
                last_name="Tamm",
                username="ktamm",
                email="k@example.org",
                full_name="Kaarel Tamm",
            ),
            [],
        )
        self.assertEqual(
            scrub("8.1.0.1234567 Tamm", numbers=False), "8.1.0.1234567 [user]"
        )


class CsvValueTest(SimpleTestCase):
    def test_formulas_are_shown_as_text(self):
        for value in ("=1+1", "+cmd", "-2+3", "@SUM(A1)", "\tx", "\rx"):
            self.assertEqual(exports.csv_value(value), "'" + value)
        self.assertEqual(exports.csv_value(["=a", "b"]), "'=a; b")
        self.assertEqual(exports.csv_value("plain"), "plain")
        self.assertEqual(exports.csv_value(None), "")
