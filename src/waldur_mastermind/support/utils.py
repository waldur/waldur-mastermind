import html
import re
from email.utils import parseaddr

from django.conf import settings
from markdownify import markdownify

from waldur_core.core.utils import format_homeport_link, text2html
from waldur_mastermind.support.backend import SupportedFormat


def get_issue_thread_id(issue_uuid) -> str:
    """Stable message id standing for the whole mail thread of one ticket.

    Takes the UUID rather than the issue, because a ticket can still have mail
    to send once its row is gone: a child issue withdrawn from a provider is
    deleted before the withdrawal notice goes out.
    """
    sender = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]
    _, at, domain = sender.rpartition("@")
    if not at or not domain:
        domain = "localhost"
    return f"<support-issue-{issue_uuid.hex}@{domain}>"


def get_issue_thread_headers(issue_uuid) -> dict[str, str]:
    """Threading headers for a notification about the issue with that UUID.

    No message claims the thread id as its own ``Message-ID``. Notifications
    fan out as one message per recipient, so a shared id would break RFC 5322
    uniqueness, and a mailbox that receives it twice -- through an alias, a
    group address, or a retried task -- suppresses the second copy. The thread
    therefore has no root message, which costs nothing: a ``References`` chain
    pointing at a message the client has never seen is the ordinary case for
    mail clients, and every copy keeps a unique ``Message-ID`` of its own.
    """
    thread_id = get_issue_thread_id(issue_uuid)
    return {"In-Reply-To": thread_id, "References": thread_id}


def format_issue_subject(subject: str, issue) -> str:
    """Prefix a rendered subject with the ticket key.

    Clients that thread by subject need every mail about one ticket to share a
    prefix. Most subject templates carry ``[{{ issue.key }}]`` already; this
    covers the notifications whose subject may come from a
    ``TemplateStatusNotification`` row instead of a template file.
    """
    prefix = f"[{issue.key or issue.uuid.hex[:8]}]"
    if subject.startswith(prefix):
        return subject
    return f"{prefix} {subject}"


def get_feedback_link(token, evaluation=""):
    return format_homeport_link(
        "support/feedback/?token={token}&evaluation={evaluation}",
        token=token,
        evaluation=evaluation,
    )


def get_default_request_type():
    """Get the default (first active) request type name."""
    from waldur_mastermind.support import models

    first_type = models.RequestType.objects.filter(is_active=True).first()
    return first_type.name if first_type else ""


# Kept for backward compatibility - delegates to new function
def get_atlassian_issue_type():
    return get_default_request_type()


def get_helpdesk_stats():
    """Compute comprehensive helpdesk statistics."""
    from datetime import date

    from django.db.models import (
        Avg,
        Case,
        Count,
        ExpressionWrapper,
        F,
        OuterRef,
        Subquery,
        When,
        fields,
    )
    from django.db.models.functions import Coalesce

    from waldur_mastermind.support import models

    today = date.today()
    # Same definition /api/support-statistics/ and the is_open filter use.
    # Keying off resolution_date alone counted every terminal-status issue that
    # predates that field being stamped — and every Jira-synced issue, since the
    # Atlassian backend never sets it — as open here while the support
    # statistics called it closed.
    open_issues = models.Issue.objects.open()

    stats = {
        "total_open": open_issues.count(),
        "total_closed_this_month": models.Issue.objects.filter(
            resolution_date__month=today.month,
            resolution_date__year=today.year,
        ).count(),
        "total_routed": models.Issue.objects.filter(
            child_issues__isnull=False,
        )
        .distinct()
        .count(),
        "total_escalated": models.Issue.objects.filter(is_escalated=True).count(),
        "sla_breach_count": models.Issue.objects.filter(sla_breached=True).count(),
    }

    # Average first response time. On a ticket staff opened for a user (it
    # has a reporter) the desk is asked nothing until the caller replies, so
    # the clock runs from that reply; counting from creation would charge the
    # desk for however long the caller took to answer.
    first_caller_comment = (
        models.Comment.objects.filter(
            issue=OuterRef("pk"), author__user=OuterRef("caller")
        )
        .order_by("created")
        .values("created")[:1]
    )
    responded = models.Issue.objects.filter(
        first_response_at__isnull=False,
    ).annotate(
        asked_at=Case(
            When(
                reporter__isnull=False,
                then=Coalesce(Subquery(first_caller_comment), F("created")),
            ),
            default=F("created"),
        ),
        response_time=ExpressionWrapper(
            F("first_response_at") - F("asked_at"),
            output_field=fields.DurationField(),
        ),
    )
    avg_response = responded.aggregate(avg=Avg("response_time"))["avg"]
    stats["avg_first_response_hours"] = (
        avg_response.total_seconds() / 3600 if avg_response else None
    )

    # Average resolution time
    resolved = models.Issue.objects.filter(
        resolution_date__isnull=False,
    ).annotate(
        resolve_time=ExpressionWrapper(
            F("resolution_date") - F("created"),
            output_field=fields.DurationField(),
        )
    )
    avg_resolve = resolved.aggregate(avg=Avg("resolve_time"))["avg"]
    stats["avg_resolution_hours"] = (
        avg_resolve.total_seconds() / 3600 if avg_resolve else None
    )

    # By status breakdown
    by_status = dict(
        open_issues.values_list("status")
        .annotate(count=Count("id"))
        .values_list("status", "count")
    )
    stats["by_status"] = by_status

    # By priority breakdown
    by_priority = dict(
        open_issues.values_list("priority")
        .annotate(count=Count("id"))
        .values_list("priority", "count")
    )
    stats["by_priority"] = by_priority

    return stats


def build_provider_context(issue, resource=None):
    """Build enriched context dict for provider issue description."""
    context = {
        "summary": issue.summary,
        "description": issue.description,
        "type": issue.type,
        "priority": issue.priority,
        "key": issue.key,
    }

    if issue.caller:
        context["caller_name"] = issue.caller.full_name
        context["caller_email"] = issue.caller.email

    if issue.customer:
        context["customer_name"] = issue.customer.name

    if issue.project:
        context["project_name"] = issue.project.name

    if resource:
        context["resource_name"] = getattr(resource, "name", str(resource))

    return context


# Jira wiki markup Waldur writes in ticket text for an Atlassian desk: a
# preformatted block and a link.
JIRA_NOFORMAT_RE = re.compile(r"\{noformat\}\n?(.*?)\n?\{noformat\}", re.S)
JIRA_LINK_RE = re.compile(r"\[([^\[\]|\n]*)\|(https?://[^\[\]|\s]+)\]")


def _jira_links_to_textile(text):
    return JIRA_LINK_RE.sub(
        lambda match: '"{}":{}'.format(
            match.group(1).replace('"', "'"), match.group(2)
        ),
        text,
    )


def jira_markup_to_textile(text):
    """Ticket text written for Jira, with the markup Waldur writes in it
    rewritten as textile: its links as textile links, and its preformatted
    blocks as escaped ``<pre>`` blocks that textile leaves as they are.
    Links inside a block are left as written."""
    parts = []
    position = 0
    for match in JIRA_NOFORMAT_RE.finditer(text):
        parts.append(_jira_links_to_textile(text[position : match.start()]))
        escaped = html.escape(match.group(1), quote=False)
        parts.append(f"\n\nnotextile. <pre>\n{escaped}\n</pre>\n")
        position = match.end()
    parts.append(_jira_links_to_textile(text[position:]))
    return "".join(parts)


def convert_message_format(text, source_format, target_format):
    """Ticket text written for a desk taking ``source_format``, rewritten
    for one taking ``target_format``.

    Routing copies a ticket's description and comments between the
    operator's desk and a provider's, which can take different formats.
    Text becomes HTML through textile, as it does for a desk taking HTML,
    and HTML becomes Markdown, as a mail's text part does. Underscores are
    not escaped, as they are common in identifiers and rare as emphasis, and
    the trailing spaces Markdown marks a line break with are dropped, as a
    desk taking text keeps the break itself.
    """
    if not text or source_format == target_format:
        return text
    if target_format == SupportedFormat.HTML:
        # Text for an Atlassian desk carries Jira markup, which textile
        # would leave as written and an HTML desk then mangles.
        return text2html(jira_markup_to_textile(text))
    markdown = markdownify(text, escape_underscores=False)
    return "\n".join(line.rstrip() for line in markdown.splitlines()).strip()
