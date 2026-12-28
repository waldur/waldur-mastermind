"""An anonymised zip of feedback reports that staff can pass on to vendors.

What leaves the deployment is decided here, report by report: fields that can
name a person, an organization or a project are left out or replaced, and a
screenshot goes along only when staff have flagged it as shareable.
"""

import csv
import datetime
import io
import ipaddress
import json
import re
import tempfile
import zipfile

from django.utils import timezone

import waldur_core
from waldur_mastermind.feedback.enums import (
    ExportAuthorModes,
    ExportCommentModes,
    ExportOrganizationModes,
    ExportScreenshotModes,
    ExportTimestampModes,
)

# Bigger exports are refused rather than built in the request.
MAX_REPORTS = 500
# Above this the zip is written to disk instead of memory.
SPOOL_MAX_BYTES = 10 * 1024 * 1024

# Context values that describe the page and the browser, not the user. The
# author's client sends them, so they are scrubbed like the comment.
KEPT_CONTEXT = (
    ("route_name", "Name of the page's route."),
    ("micro_app", "Micro-app the report was sent from, if any."),
    ("browser", "Browser and operating system."),
    ("viewport", "Window size."),
    ("locale", "Interface language."),
    ("theme", "Interface theme."),
    ("frontend_version", "Version of the web interface."),
)
# Made of numbers that read as phone numbers or addresses: only names, emails
# and UUIDs are replaced in them.
NUMERIC_CONTEXT = ("viewport", "frontend_version")

# Filters whose values name no person or organization; the manifest shows the
# others without their values.
SHAREABLE_FILTERS = {
    "state",
    "sentiment",
    "tag",
    "route_name",
    "backend_version",
    "frontend_version",
    "micro_app",
    "created_after",
    "created_before",
    "has_screenshot",
    "screenshot_shareable",
    "backend_id",
    "has_backend_id",
    "o",
}
WITHHELD = "[withheld]"

# A spreadsheet runs a cell that starts with one of these as a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def get_fields(options):
    """The exported fields, in order, with what each one holds."""
    fields = [
        ("uuid", "Report UUID: the reference for questions about the report."),
        (
            "backend_id",
            "Id of the vendor's ticket for the report, if one is recorded. "
            "Fill in tickets.csv to send new ones back.",
        ),
        (
            "created",
            "When the report was sent, in UTC"
            + (
                " (date only)."
                if options["timestamps"] == ExportTimestampModes.DATE
                else "."
            ),
        ),
        ("sentiment", "Positive, negative or idea."),
        (
            "comment",
            "The author's words"
            + (
                ", with personal data replaced on a best-effort basis."
                if options["comment"] == ExportCommentModes.SCRUB
                else ", as written."
            ),
        ),
    ]
    if options["author"] == ExportAuthorModes.PSEUDONYM:
        fields.append(
            ("author", "The same User n stands for the same author in this export.")
        )
    if options["organizations"] == ExportOrganizationModes.PSEUDONYM:
        fields.append(
            (
                "organizations",
                "The author's organizations. The same Organization n stands "
                "for the same organization in this export.",
            )
        )
    elif options["organizations"] == ExportOrganizationModes.KEEP:
        fields.append(("organizations", "The author's organizations."))
    fields += [
        ("state", "Triage state."),
        ("tags", "Triage tags."),
        *KEPT_CONTEXT,
        ("backend_version", "Version of the server."),
        ("element_selector", "Picked element, with UUIDs replaced."),
    ]
    triage_fields = options["triage_fields"]
    if "internal_note" in triage_fields:
        fields.append(("internal_note", "Staff's note on the report."))
    if "assignee" in triage_fields:
        fields.append(("assignee", "Staff member handling the report."))
    if "resolution_message" in triage_fields:
        fields.append(("resolution_message", "Message shown to the author."))
    if options["sentry_event_id"]:
        fields.append(("sentry_event_id", "Last error the interface reported."))
    if options["screenshots"] == ExportScreenshotModes.SHAREABLE:
        fields.append(
            (
                "screenshot",
                "Path of the screenshot in this zip; empty when there is none "
                "or it is not flagged as shareable.",
            )
        )
    return fields


class Pseudonyms:
    """Numbers things in the order they are first seen: User 1, User 2…"""

    def __init__(self, label):
        self.label = label
        self.names = {}

    def __call__(self, key):
        if key not in self.names:
            self.names[key] = f"{self.label} {len(self.names) + 1}"
        return self.names[key]


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
UUID = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}"
    r"(?![0-9a-f])",
    re.IGNORECASE,
)
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")
# Candidates only: ipaddress decides what is an address.
IPV6 = re.compile(r"(?<![\w:])(?=[0-9a-f]*:[0-9a-f]*:)[0-9a-f:]{2,}(?![\w:])", re.I)
PHONE = re.compile(r"(?<![\w+])\+?\(?\d[\d ().-]{5,}\d(?!\w)")
PHONE_DIGITS = (7, 15)
# Dates have the digits and separators of a phone number.
DATE_LIKE = re.compile(
    r"\d{4}[-./]\d{1,2}[-./]\d{1,2}|(?<!\d)\d{1,2}[-./]\d{1,2}[-./]\d{2,4}(?!\d)"
)
# A shorter first name or username would also match ordinary words.
MIN_NAME_PART = 3
# A shorter organization name, such as UT or IT, is matched only in its own
# case, so that "it" stays a word.
MIN_CASELESS_ORGANIZATION = 4


def _address(match):
    try:
        ipaddress.ip_address(match.group(0))
    except ValueError:
        return match.group(0)
    return "[ip]"


def _phone(match):
    text = match.group(0)
    digits = sum(char.isdigit() for char in text)
    if not PHONE_DIGITS[0] <= digits <= PHONE_DIGITS[1] or DATE_LIKE.search(text):
        return text
    return "[phone]"


def _words(values, flags=re.IGNORECASE):
    """A pattern for any of the values as whole words, the longest first."""
    values = sorted({value for value in values if value}, key=len, reverse=True)
    if not values:
        return None
    alternatives = "|".join(re.escape(value) for value in values)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", flags)


def as_text(value):
    """The value when it is text: the client sends the context as it likes."""
    return value if isinstance(value, str) else None


def make_scrubber(user, organization_names):
    """A function that replaces the personal data found in a report's texts.

    Best effort: it finds the author's own name, username and email, the
    report's organizations, and anything shaped like an email address, UUID,
    and, unless numbers=False, phone number or IP address. Other names and
    misspellings stay.
    """
    parts = [user.first_name, user.last_name, user.username]
    author_email = _words([user.email])
    author = _words(
        [user.full_name] + [part for part in parts if len(part or "") >= MIN_NAME_PART]
    )
    organizations = [
        _words(
            [
                name
                for name in organization_names
                if len(name) >= MIN_CASELESS_ORGANIZATION
            ]
        ),
        _words(
            [
                name
                for name in organization_names
                if len(name) < MIN_CASELESS_ORGANIZATION
            ],
            flags=0,
        ),
    ]

    def scrub(text, numbers=True):
        if not text:
            return text
        # Emails go first, whole: a name inside one would leave the rest.
        if author_email:
            text = author_email.sub("[user]", text)
        text = EMAIL.sub("[email]", text)
        if author:
            text = author.sub("[user]", text)
        for pattern in organizations:
            if pattern:
                text = pattern.sub("[organization]", text)
        text = UUID.sub("[uuid]", text)
        if not numbers:
            return text
        text = IPV4.sub(_address, text)
        text = IPV6.sub(_address, text)
        return PHONE.sub(_phone, text)

    return scrub


def as_written(text, numbers=True):
    return text


def scrub_uuids(text, numbers=True):
    return UUID.sub("[uuid]", text) if text else text


def manifest_selection(selection):
    """The selection without the filter values that can name someone."""
    filters = selection.get("filters")
    if not filters:
        return selection
    return {
        **selection,
        "filters": {
            key: value if key in SHAREABLE_FILTERS else WITHHELD
            for key, value in filters.items()
        },
    }


class Exporter:
    """Builds the zip for one export. Pseudonyms hold for the whole export."""

    def __init__(self, options, selection):
        self.options = options
        self.selection = selection
        self.fields = get_fields(options)
        self.authors = Pseudonyms("User")
        self.organizations = Pseudonyms("Organization")
        self.scrubbers = {}

    def get_scrubber(self, report):
        if self.options["comment"] != ExportCommentModes.SCRUB:
            return as_written
        key = (report.user_id, tuple(report.organization_names))
        if key not in self.scrubbers:
            self.scrubbers[key] = make_scrubber(report.user, report.organization_names)
        return self.scrubbers[key]

    def format_time(self, value):
        if value is None:
            return None
        value = value.astimezone(datetime.UTC)
        if self.options["timestamps"] == ExportTimestampModes.DATE:
            return value.date().isoformat()
        return value.isoformat()

    def get_row(self, report, screenshot):
        options = self.options
        context = report.context or {}
        clean = self.get_scrubber(report)
        selector = as_text((context.get("element") or {}).get("selector"))
        values = {
            "uuid": report.uuid.hex,
            "backend_id": report.backend_id,
            "created": self.format_time(report.created),
            "sentiment": report.sentiment,
            "comment": clean(report.comment),
            "author": self.authors(report.user_id),
            "state": report.state,
            "tags": list(report.tags or []),
            "backend_version": report.backend_version,
            # UUIDs go even when the texts are kept as written.
            "element_selector": clean(scrub_uuids(selector)),
            "internal_note": clean(report.internal_note),
            "assignee": report.assignee.full_name if report.assignee else None,
            "resolution_message": clean(report.resolution_message),
            "sentry_event_id": as_text(context.get("sentry_event_id")),
            "screenshot": screenshot,
        }
        if options["organizations"] == ExportOrganizationModes.PSEUDONYM:
            values["organizations"] = [
                self.organizations(name) for name in report.organization_names
            ]
        else:
            values["organizations"] = list(report.organization_names)
        for key, _ in KEPT_CONTEXT:
            values[key] = clean(
                as_text(context.get(key)), numbers=key not in NUMERIC_CONTEXT
            )
        return {name: values[name] for name, _ in self.fields}

    def read_screenshot(self, report):
        if (
            self.options["screenshots"] != ExportScreenshotModes.SHAREABLE
            or not report.screenshot_shareable
            or not report.screenshot
        ):
            return None
        try:
            # Through the storage: FieldFile.open would keep the content on the
            # report, and so every screenshot in memory until the export ends.
            screenshot = report.screenshot
            with screenshot.storage.open(screenshot.name, "rb") as stored:
                return stored.read() or None
        except OSError:
            # A file lost from storage leaves the report without a screenshot.
            return None

    def get_manifest(self, rows, screenshot_count):
        manifest = {
            "exported_at": timezone.now().isoformat(),
            "waldur_version": waldur_core.__version__ or "",
            "count": len(rows),
            "screenshot_count": screenshot_count,
            "selection": manifest_selection(self.selection),
            "options": self.options,
            "fields": dict(self.fields),
        }
        if self.options["comment"] == ExportCommentModes.SCRUB:
            manifest["note"] = (
                "Personal data in the texts was replaced on a best-effort basis: "
                "the author's own name, username and email, the organization "
                "names, and email addresses, phone numbers, IP addresses and "
                "UUIDs. The same goes for the page and browser details. Other "
                "personal data may remain."
            )
        return manifest

    def write(self, reports, output):
        rows = []
        screenshot_count = 0
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for report in reports:
                content = self.read_screenshot(report)
                path = None
                if content:
                    path = f"screenshots/{report.uuid.hex}.webp"
                    # WebP is compressed already.
                    archive.writestr(path, content, compress_type=zipfile.ZIP_STORED)
                    screenshot_count += 1
                rows.append(self.get_row(report, path))
            archive.writestr("reports.json", to_json(rows))
            archive.writestr("reports.csv", self.to_csv(rows))
            archive.writestr("tickets.csv", self.to_tickets_csv(rows))
            archive.writestr(
                "manifest.json", to_json(self.get_manifest(rows, screenshot_count))
            )
        return len(rows)

    def to_csv(self, rows):
        return write_csv([name for name, _ in self.fields], rows)

    def to_tickets_csv(self, rows):
        """For the vendor to fill in and send back; staff import it as is."""
        return write_csv(
            ["uuid", "backend_id"],
            [{"uuid": row["uuid"], "backend_id": row["backend_id"]} for row in rows],
        )


def write_csv(header, rows):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_value(value) for value in row.values()])
    return output.getvalue()


def to_json(value):
    return json.dumps(value, indent=2, ensure_ascii=False)


def csv_value(value):
    if value is None:
        return ""
    if isinstance(value, list):
        value = "; ".join(str(item) for item in value)
    elif isinstance(value, dict):
        value = json.dumps(value, ensure_ascii=False)
    else:
        value = str(value)
    # Vendors open the file in a spreadsheet; a leading apostrophe makes it
    # show the text as typed instead of running it.
    if value.startswith(FORMULA_PREFIXES):
        return f"'{value}"
    return value


def uncsv_value(value):
    """Undo the apostrophe csv_value puts before a formula."""
    if value.startswith("'") and value[1:].startswith(FORMULA_PREFIXES):
        return value[1:]
    return value


def build_zip(reports, options, selection):
    """The zip as an open file at its start; the caller closes it."""
    output = tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES)  # noqa: SIM115
    try:
        Exporter(options, selection).write(reports, output)
        output.seek(0)
    except BaseException:
        output.close()
        raise
    return output
