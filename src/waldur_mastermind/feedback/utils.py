import collections
import dataclasses
import datetime
import uuid

from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import exceptions as rf_exceptions

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.core.utils import broadcast_mail, format_homeport_link, text2html
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_mastermind.feedback.settings_groups import FeedbackSettings

from . import audience, enums, models

# Answers belong to the questions they were given to; changing the
# questionnaire under them would orphan or misread them.
QUESTIONNAIRE_LOCKED = (
    "The questionnaire can't be changed once users have been prompted."
)


def refuse_prompted_survey_checklist(checklist) -> None:
    """Checklist edit guard: a survey's questions are fixed once anyone has been prompted."""
    # Locking the surveys makes a prompt creating a request wait for this
    # transaction, so no one is prompted between this check and the edit.
    # Inside the request transaction this is a savepoint and the lock lasts
    # until the edit commits; without one (USE_ATOMIC_TRANSACTION off)
    # select_for_update would raise, so the guard opens its own.
    with transaction.atomic():
        list(
            models.FeedbackSurvey.objects.select_for_update()
            .filter(checklist=checklist)
            .values_list("pk", flat=True)
        )
        if models.FeedbackRequest.objects.filter(survey__checklist=checklist).exists():
            raise rf_exceptions.ValidationError(QUESTIONNAIRE_LOCKED)


def can_be_prompted(request: models.FeedbackRequest, now=None) -> bool:
    now = now or timezone.now()
    return (
        request.state == models.FeedbackRequest.States.PENDING
        and request.prompt_count < request.survey.max_prompts
        and (request.snoozed_until is None or request.snoozed_until <= now)
    )


def get_or_create_request(survey, user, customers):
    request, created = models.FeedbackRequest.objects.get_or_create(
        survey=survey,
        user=user,
        defaults={
            "organization_names": sorted(customers.values_list("name", flat=True)),
            "organization_uuids": sorted(
                customer_uuid.hex
                for customer_uuid in customers.values_list("uuid", flat=True)
            ),
        },
    )
    if created:
        checklist_models.ChecklistCompletion.objects.create(
            checklist=survey.checklist,
            scope_content_type=ContentType.objects.get_for_model(request),
            scope_object_id=request.id,
        )
    return request


def is_answered(completion) -> bool:
    """Whether the respondent answered something and every required question they can see."""
    return (
        completion.answers.exists()
        and not completion.get_unanswered_required_question_ids()
    )


def get_prompt(user):
    """Return the request to show the user now, counting it as a prompt, or None.

    Showing it also snoozes it, so other tabs and repeated calls don't use up
    the prompts. If several surveys are eligible, the one ending soonest wins.
    Whether staff and support are asked is up to the survey's rules.
    """
    now = timezone.now()
    surveys = models.FeedbackSurvey.objects.filter(
        is_active=True, starts_at__lte=now, ends_at__gte=now
    ).order_by("ends_at", "id")

    for survey in surveys:
        existing = models.FeedbackRequest.objects.filter(
            survey=survey, user=user
        ).first()
        if existing and not can_be_prompted(existing, now):
            continue
        customers = audience.get_audience_customers(survey, user)
        if customers is None:
            continue
        request = existing or get_or_create_request(survey, user, customers)
        # A conditional update, so concurrent calls can't both count the same prompt.
        updated = (
            models.FeedbackRequest.objects.filter(
                pk=request.pk,
                state=models.FeedbackRequest.States.PENDING,
                prompt_count__lt=survey.max_prompts,
            )
            .filter(Q(snoozed_until__isnull=True) | Q(snoozed_until__lte=now))
            .update(
                prompt_count=F("prompt_count") + 1,
                snoozed_until=now + datetime.timedelta(days=survey.snooze_days),
                modified=now,
            )
        )
        if updated:
            request.refresh_from_db()
            return request
    return None


def expire_requests():
    """Close pending requests that can no longer be answered."""
    now = timezone.now()
    return models.FeedbackRequest.objects.filter(
        Q(survey__ends_at__lt=now)
        | Q(prompt_count__gte=F("survey__max_prompts"), snoozed_until__lte=now),
        state=models.FeedbackRequest.States.PENDING,
    ).update(state=models.FeedbackRequest.States.EXPIRED, modified=now)


def _normalize_uuid(value) -> str:
    try:
        return uuid.UUID(str(value)).hex
    except ValueError:
        return str(value)


def _sort_key(value: str):
    try:
        return (0, float(value), value)
    except ValueError:
        return (1, 0, value)


def summarize_question(question, answer_values):
    """Per-question result: mean for ratings, a distribution for scales and selects."""
    if question.question_type == checklist_enums.QuestionTypes.CONFIRMATION:
        # An unticked box may be stored, but only a tick is an answer.
        answer_values = [value for value in answer_values if value is True]
    result = {
        "question_uuid": question.uuid.hex,
        "question": question.description,
        "question_type": question.question_type,
        "answer_count": len(answer_values),
        "mean": None,
        "distribution": [],
    }
    question_type = question.question_type
    QuestionTypes = checklist_enums.QuestionTypes

    if question_type == QuestionTypes.RATING:
        # answer_data can be stored as 5 or "5".
        numbers = []
        for value in answer_values:
            try:
                numbers.append(float(value))
            except (TypeError, ValueError):
                continue
        if numbers:
            result["mean"] = round(sum(numbers) / len(numbers), 2)
        counts = collections.Counter(
            str(int(number)) if number.is_integer() else str(number)
            for number in numbers
        )
        result["distribution"] = [
            {"value": value, "label": value, "count": counts[value]}
            for value in sorted(counts, key=_sort_key)
        ]

    elif question_type == QuestionTypes.LIKERT:
        # Stored as a 0-based index; reported on a 1-based scale.
        scale_length = (
            question.likert_scale_length or checklist_enums.LikertScaleLengths.FIVE
        )
        counts = collections.Counter()
        for value in answer_values:
            if value == "na":
                counts["na"] += 1
            elif isinstance(value, int) and not isinstance(value, bool):
                counts[str(value + 1)] += 1
        distribution = []
        for point in range(1, scale_length + 1):
            label = str(point)
            if point == 1 and question.likert_low_label:
                label = f"{point} – {question.likert_low_label}"
            elif point == scale_length and question.likert_high_label:
                label = f"{point} – {question.likert_high_label}"
            distribution.append(
                {"value": str(point), "label": label, "count": counts[str(point)]}
            )
        if question.likert_allow_na:
            distribution.append({"value": "na", "label": "N/A", "count": counts["na"]})
        result["distribution"] = distribution

    elif question_type in (QuestionTypes.SINGLE_SELECT, QuestionTypes.MULTI_SELECT):
        counts = collections.Counter()
        for value in answer_values:
            values = value if isinstance(value, list) else [value]
            counts.update({_normalize_uuid(item) for item in values})
        result["distribution"] = [
            {
                "value": option.uuid.hex,
                "label": option.label,
                "count": counts[option.uuid.hex],
            }
            for option in question.question_options.all()
        ]

    return result


def get_survey_summary(survey):
    States = models.FeedbackRequest.States
    requests = survey.requests.all()
    counts = collections.Counter(requests.values_list("state", flat=True))

    answers = checklist_models.Answer.objects.filter(
        completion__scope_content_type=ContentType.objects.get_for_model(
            models.FeedbackRequest
        ),
        # Answered requests only, so the results add up to the "answered" count.
        completion__scope_object_id__in=requests.filter(state=States.ANSWERED).values(
            "id"
        ),
        completion__checklist=survey.checklist,
    ).values_list("question_id", "answer_data")
    values_by_question = collections.defaultdict(list)
    for question_id, answer_data in answers:
        values_by_question[question_id].append(answer_data)

    return {
        "prompted": requests.count(),
        "answered": counts[States.ANSWERED],
        "dismissed": counts[States.DISMISSED],
        "pending": counts[States.PENDING],
        "expired": counts[States.EXPIRED],
        "questions": [
            summarize_question(question, values_by_question[question.id])
            for question in survey.checklist.get_questions()
        ],
    }


def get_available_collector(user):
    """The open collector whose audience includes the user, highest priority
    first, ties going to the newest; or None."""
    now = timezone.now()
    collectors = (
        models.FeedbackCollector.objects.filter(is_active=True)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gte=now))
        .order_by("-priority", "-created", "-id")
    )
    for collector in collectors:
        if audience.is_in_audience(collector, user):
            return collector
    return None


def format_report_context(report) -> str:
    lines = [f"{key}: {value}" for key, value in sorted(report.context.items())]
    return "\n".join(lines)


def escalate_report(report):
    """Open a support request for the report, with its author as caller, and
    link it to the report."""
    from waldur_mastermind.support import backend as support_backend
    from waldur_mastermind.support import models as support_models

    active_backend = support_backend.get_active_backend()
    details = active_backend.get_issue_details()
    description = "\n\n".join(
        part
        for part in (
            report.comment,
            f"Sentiment: {report.get_sentiment_display()}",
            format_report_context(report),
        )
        if part
    )
    if active_backend.message_format == support_backend.SupportedFormat.HTML:
        description = text2html(description)
    details.update(
        caller=report.user,
        # One line: the summary becomes a mail subject and a Jira summary,
        # and both refuse a line break.
        summary=f"Feedback: {' '.join(report.comment.split())[:80]}",
        description=description,
    )
    customer = structure_models.Customer.objects.filter(
        uuid__in=report.organization_uuids
    ).first()
    if customer:
        details["customer"] = customer
    issue = support_models.Issue.objects.create(**details)
    active_backend.create_issue(issue)
    if report.screenshot:
        report.screenshot.open("rb")
        try:
            attachment = support_models.Attachment.objects.create(
                issue=issue,
                file=ContentFile(report.screenshot.read(), name="screenshot.webp"),
                backend_name=support_backend.attachment_backend_name_for(issue),
            )
        finally:
            report.screenshot.close()
        active_backend.create_attachment(attachment)
    report.issue = issue
    report.save(update_fields=["issue", "modified"])
    return issue


@transaction.atomic
def delete_reports(reports, user):
    """Delete the reports, log who did it and return how many went.

    The screenshots go with the rows (see handlers.delete_report_screenshot).
    A support request escalated from a report keeps its own copy of the
    comment and the screenshot.
    """
    # Lock the rows first: a concurrent delete of the same reports waits here,
    # then finds them gone and neither deletes nor logs them a second time.
    locked = list(
        models.FeedbackReport.objects.select_for_update()
        .filter(pk__in=[report.pk for report in reports])
        .order_by("pk")
        .values_list("pk", "uuid")
    )
    if not locked:
        return 0
    models.FeedbackReport.objects.filter(pk__in=[pk for pk, _ in locked]).delete()
    report_uuids = [report_uuid.hex for _, report_uuid in locked]
    # The comment stays out of the event: removing it is the point.
    event_logger.emit(
        "User {user_username} has deleted {count} feedback report(s).",
        event_type=EventType.FEEDBACK_REPORT_DELETED,
        event_context={
            "user": user,
            "report_uuids": report_uuids,
            "count": len(report_uuids),
        },
        scopes=[user],
    )
    return len(report_uuids)


BACKEND_ID_IMPORT_MAX_ROWS = 500


@dataclasses.dataclass
class BackendIdRow:
    index: int
    uuid: str = ""
    backend_id: str = ""
    error: str = ""
    current_backend_id: str = ""
    status: str = ""
    applied: bool = False


def set_backend_id(report, backend_id, user):
    """Store the vendor's ticket id on a locked report and log the change."""
    old_backend_id = report.backend_id
    if old_backend_id == backend_id:
        return False
    report.backend_id = backend_id
    report.save(update_fields=["backend_id", "modified"])
    event_logger.emit(
        "User {user_username} has changed the vendor ticket of feedback report "
        "{report_uuid} from '{old_backend_id}' to '{new_backend_id}'.",
        event_type=EventType.FEEDBACK_REPORT_BACKEND_ID_SET,
        event_context={
            "user": user,
            "report_uuid": report.uuid.hex,
            "old_backend_id": old_backend_id,
            "new_backend_id": backend_id,
        },
        scopes=[user],
    )
    return True


@transaction.atomic
def import_backend_ids(rows, user, dry_run=False, overwrite=False):
    """Give each row a status and, unless it is a dry run, apply it.

    A row is applied when its status is set, or conflict with overwrite.
    A blank id leaves the report as it is.
    """
    statuses = enums.BackendIdImportStatuses
    valid = [row for row in rows if not row.error]
    reports = models.FeedbackReport.objects.filter(uuid__in=[row.uuid for row in valid])
    if not dry_run:
        reports = reports.select_for_update().order_by("pk")
    reports = {report.uuid.hex: report for report in reports}
    original = {key: report.backend_id for key, report in reports.items()}
    # Ids as the rows so far leave them, so a repeated row is unchanged even
    # in a dry run.
    planned = dict(original)
    for row in rows:
        report = reports.get(row.uuid)
        if row.error:
            row.status = statuses.INVALID
            continue
        if report is None:
            row.status = statuses.UNKNOWN
            continue
        row.current_backend_id = original[row.uuid]
        current = planned[row.uuid]
        if not row.backend_id or current == row.backend_id:
            row.status = statuses.UNCHANGED
            continue
        if current:
            row.status = statuses.CONFLICT
            if not overwrite:
                continue
        else:
            row.status = statuses.SET
        planned[row.uuid] = row.backend_id
        if not dry_run:
            row.applied = True
            set_backend_id(report, row.backend_id, user)
    return rows


def delete_old_screenshots():
    """Drop the screenshots of reports closed longer ago than the retention."""
    days = FeedbackSettings.load().screenshot_retention_days
    if not days or days <= 0:
        return 0
    cutoff = timezone.now() - datetime.timedelta(days=days)
    reports = (
        models.FeedbackReport.objects.filter(
            state__in=models.FeedbackReport.CLOSED_STATES, closed_at__lt=cutoff
        )
        .exclude(screenshot="")
        .exclude(screenshot__isnull=True)
    )
    count = 0
    for report in reports.iterator():
        report.screenshot.delete(save=False)
        report.screenshot = ""
        report.save(update_fields=["screenshot"])
        count += 1
    return count


def notify_report_closed(report_uuid):
    report = (
        models.FeedbackReport.objects.select_related("user")
        .filter(uuid=report_uuid)
        .first()
    )
    if not report or not report.resolution_message or not report.user.email:
        return
    broadcast_mail(
        "feedback",
        "report_closed",
        {
            "report": report,
            "link": format_homeport_link("profile/feedback/"),
        },
        [report.user],
    )
