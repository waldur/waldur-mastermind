"""The answers to the questions a call offering asks of each resource request
(``RequestedOffering.request_checklist``), read in bulk for the proposal PDF
and the call export.

Each request keeps its answers in a completion of its own (scope = the
request). These helpers read the answers of many requests in a fixed number
of queries, as text: option labels for select questions, file names for file
questions, a line per row for a repeating group.
"""

from typing import cast

from django.contrib.contenttypes.models import ContentType

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.serializers import answer_display

_SELECT_TYPES = (
    checklist_enums.QuestionTypes.SINGLE_SELECT,
    checklist_enums.QuestionTypes.MULTI_SELECT,
)


def request_questions(checklist_ids):
    """The answerable top-level questions of the request checklists
    ``checklist_ids``, by checklist, in each form's order."""
    return (
        checklist_models.Question.objects.filter(
            checklist_id__in=checklist_ids, parent__isnull=True
        )
        .exclude(question_type__in=checklist_enums.QuestionTypes.DISPLAY_ONLY_TYPES)
        .select_related("checklist")
        .order_by("checklist__name", "checklist_id", "order", "id")
    )


def _option_labels(question_ids):
    """Option UUID (hex) to label, for the select questions ``question_ids``."""
    return {
        option_uuid.hex: label
        for option_uuid, label in checklist_models.QuestionOption.objects.filter(
            question_id__in=question_ids
        ).values_list("uuid", "label")
    }


def _answer_text(question, value, option_labels, hidden=None):
    if question.question_type in _SELECT_TYPES:
        values = value if isinstance(value, list) else [value]
        labels = [
            option_labels.get(str(item).replace("-", ""))
            for item in values
            if item not in (None, "")
        ]
        return ", ".join(label for label in labels if label) or None
    text = answer_display(question, value, hidden)
    return str(text) if text not in (None, "") else None


def answers_by_request(requested_resources) -> dict[int, list[tuple]]:
    """``{request pk: [(question, answer text), ...]}`` for the answered
    questions of each request's call offering form, in the form's order.

    ``requested_resources`` need their ``requested_offering`` loaded. A
    request whose offering asks nothing, or that has no answers yet, is left
    out. Answers kept against a form the offering no longer asks are not read.
    """
    checklist_of = {
        requested_resource.pk: requested_resource.requested_offering.request_checklist_id
        for requested_resource in requested_resources
        if requested_resource.requested_offering.request_checklist_id
    }
    if not checklist_of:
        return {}
    answers = (
        checklist_models.Answer.objects.filter(
            completion__scope_content_type=ContentType.objects.get_for_model(
                models.RequestedResource
            ),
            completion__scope_object_id__in=list(checklist_of),
            question__parent__isnull=True,
        )
        .exclude(
            question__question_type__in=checklist_enums.QuestionTypes.DISPLAY_ONLY_TYPES
        )
        .select_related("question", "completion")
        .prefetch_related("question__children__dependencies")
        .order_by("modified", "id")
    )
    # Answers are kept per user: the latest one stands for the question.
    latest = {}
    for answer in answers:
        # The filter leaves out answers without a completion.
        completion = cast(checklist_models.ChecklistCompletion, answer.completion)
        request_id = completion.scope_object_id
        if completion.checklist_id != checklist_of.get(request_id):
            continue
        latest[(request_id, answer.question_id)] = answer
    option_labels = _option_labels(
        {
            answer.question_id
            for answer in latest.values()
            if answer.question.question_type in _SELECT_TYPES
        }
    )
    by_request: dict[int, dict] = {}
    for (request_id, question_id), answer in latest.items():
        by_request.setdefault(request_id, {})[question_id] = answer
    visibility = {}
    result: dict[int, list[tuple]] = {}
    for (request_id, _question_id), answer in sorted(
        latest.items(),
        key=lambda item: (
            item[0][0],
            item[1].question.order,
            item[1].question.id,
        ),
    ):
        hidden = (
            checklist_utils.group_hidden_cells(
                answer.question, by_request[request_id], visibility
            )
            if answer.question.is_repeating_group
            else None
        )
        text = _answer_text(answer.question, answer.answer_data, option_labels, hidden)
        if text:
            result.setdefault(request_id, []).append((answer.question, text))
    return result


def attach_answers(proposal, resources: list) -> None:
    """Add ``request_answers`` -- ``[{"question", "answer"}]`` -- to each of
    ``resources``, the requested resources of ``proposal`` as the resources
    endpoint returned them to the reader: so the reader gets the answers of
    exactly the requests they read."""
    uuids = {}
    for item in resources:
        key = str(item.get("uuid") or "").replace("-", "")
        if key:
            uuids[key] = item
    if not uuids:
        return
    requests = list(
        models.RequestedResource.objects.filter(
            proposal=proposal, uuid__in=list(uuids)
        ).select_related("requested_offering")
    )
    answers = answers_by_request(requests)
    for requested_resource in requests:
        item = uuids.get(requested_resource.uuid.hex)
        if item is None:
            continue
        item["request_answers"] = [
            {"question": question.description, "answer": text}
            for question, text in answers.get(requested_resource.pk, [])
        ]
