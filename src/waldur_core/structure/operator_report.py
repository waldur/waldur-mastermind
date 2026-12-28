"""Weekly operator report: a deployment-wide summary built from app sections.

Apps contribute a section by subclassing ``BaseOperatorReportSection`` in
``{app}/operator_report.py`` and calling ``register_section``; the module is
imported at startup next to ``project_digest``. Every registered section is
included, and a section with nothing to report for the period is left out.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.generator import BytesGenerator
from io import BytesIO

from django.template.loader import render_to_string

from waldur_core.core import utils as core_utils
from waldur_core.structure.settings_groups import OperatorReportSettings

logger = logging.getLogger(__name__)

# A file of this share of the mail limit still fits once base64 grows it by a
# third and the report body is added; larger ones are listed, not attached.
ATTACHMENT_SHARE = 0.7


def max_email_bytes() -> int:
    return OperatorReportSettings.load().max_email_size_mb * 1024 * 1024


def attachment_budget(max_bytes: int) -> int:
    return int(max_bytes * ATTACHMENT_SHARE)


@dataclass
class ReportAttachment:
    filename: str
    content: bytes
    mimetype: str
    # How the file is named in the body of a follow-up mail that carries it.
    row_label: str


@dataclass
class OperatorReportSectionData:
    key: str
    title: str
    text: str
    html: str
    attachments: list[ReportAttachment] = field(default_factory=list)


class BaseOperatorReportSection(ABC):
    section_key: str = ""
    section_title: str = ""
    # Lower values come first in the report.
    order: int = 50

    @abstractmethod
    def get_section_data(
        self, period_start: datetime, period_end: datetime, max_attachment_bytes: int
    ) -> OperatorReportSectionData | None:
        """Return None when the section has nothing for the period."""


_sections: dict[str, BaseOperatorReportSection] = {}


def register_section(section_class):
    instance = section_class()
    _sections[instance.section_key] = instance


def get_sections() -> list[BaseOperatorReportSection]:
    return sorted(_sections.values(), key=lambda s: s.order)


def report_period(now: datetime) -> tuple[datetime, datetime]:
    """The 7 days before ``now``'s day, as [start, end) at midnight."""
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return end - timedelta(days=7), end


def collect_sections(
    period_start: datetime, period_end: datetime, max_attachment_bytes: int
) -> list[OperatorReportSectionData]:
    collected = []
    for section in get_sections():
        data = section.get_section_data(period_start, period_end, max_attachment_bytes)
        if data is not None:
            collected.append(data)
    return collected


def period_label(period_start: datetime, period_end: datetime) -> str:
    # The end is exclusive, so the last day covered is the one before it.
    last_day = period_end - timedelta(days=1)
    return f"{period_start:%Y-%m-%d} – {last_day:%Y-%m-%d}"


def build_report(
    period_start: datetime,
    period_end: datetime,
    sections_data: list[OperatorReportSectionData],
) -> tuple[str, str, str]:
    """Subject, text and HTML body of the report's first mail."""
    context = {
        "period_label": period_label(period_start, period_end),
        "sections": sections_data,
    }
    subject = render_to_string("structure/operator_report_subject.txt", context).strip()
    text = render_to_string("structure/operator_report_message.txt", context)
    html = render_to_string("structure/operator_report_message.html", context)
    return subject, text, html


def build_followup(
    period_start: datetime,
    period_end: datetime,
    attachments: list[ReportAttachment],
) -> tuple[str, str, str]:
    """Subject, text and HTML body of a mail that only carries more files."""
    context = {
        "period_label": period_label(period_start, period_end),
        "attachments": attachments,
    }
    subject = render_to_string("structure/operator_report_subject.txt", context).strip()
    text = render_to_string("structure/operator_report_followup.txt", context)
    html = render_to_string("structure/operator_report_followup.html", context)
    return subject, text, html


def _numbered(subject: str, index: int, total: int) -> str:
    return subject if total == 1 else f"{subject} ({index}/{total})"


def _as_files(attachments):
    return [(a.filename, a.content, a.mimetype) for a in attachments]


def wire_size(email) -> int:
    """Size of ``email`` with the CRLF line endings SMTP carries, as the
    receiving server counts it; about 1.3% more than its LF form."""
    buffer = BytesIO()
    message = email.message()
    BytesGenerator(
        buffer, mangle_from_=False, policy=message.policy.clone(linesep="\r\n")
    ).flatten(message)
    return len(buffer.getvalue())


def _message_size(rendered, recipients, attachments) -> int:
    subject, text, html = rendered
    # Room for the "(i/n)" the subject may still get.
    email = core_utils.build_email(
        f"{subject} (99/99)",
        text,
        to=recipients,
        html_message=html,
        attachments=_as_files(attachments),
    )
    return wire_size(email)


def pack_attachments(
    report, followup, recipients, attachments, max_bytes
) -> list[list[ReportAttachment]]:
    """Split ``attachments`` over mails so that each mail, measured as built
    and encoded, stays within ``max_bytes``. The first mail also carries the
    report. A file that does not fit even alone gets a mail of its own."""
    batches = [[]]
    for attachment in attachments:
        candidate = batches[-1] + [attachment]
        rendered = report if len(batches) == 1 else followup(candidate)
        if _message_size(rendered, recipients, candidate) <= max_bytes:
            batches[-1] = candidate
        else:
            batches.append([attachment])
    return batches


def send_report(
    recipients: list[str],
    period_start: datetime,
    period_end: datetime,
    sections_data: list[OperatorReportSectionData],
    max_bytes: int,
) -> int:
    """Send the report, splitting the attachments over numbered mails when
    they do not fit in one. Returns how many mails the server accepted."""
    report = build_report(period_start, period_end, sections_data)
    attachments = [a for data in sections_data for a in data.attachments]

    def followup(batch):
        return build_followup(period_start, period_end, batch)

    batches = pack_attachments(report, followup, recipients, attachments, max_bytes)
    total = len(batches)
    accepted = 0
    for index, batch in enumerate(batches, start=1):
        subject, text, html = report if index == 1 else followup(batch)
        sent = core_utils.broadcast_mail(
            "structure",
            "operator_report",
            {},
            recipients,
            single_message=True,
            rendered=(_numbered(subject, index, total), text, html),
            attachments=_as_files(batch),
        )
        if sent:
            accepted += 1
        else:
            logger.warning(
                "Operator report for %s, mail %s/%s, was not accepted by the "
                "mail server.",
                period_label(period_start, period_end),
                index,
                total,
            )
    return accepted
