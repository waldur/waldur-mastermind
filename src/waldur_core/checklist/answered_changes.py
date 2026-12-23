"""The changes a form people have answered can still take from editors who
are not staff, such as a call's managers on the call's own forms.

Wording, help text, order, sections, optional questions and new options leave
what people entered valid. A new required question, or another answer type,
limit or condition on an answered question, would not; nor would deleting an
answered question or one of its options, or showing the applicant answers
given while hidden from them. Staff are not limited: they make the
corrections a live form needs.

Each ``check_*`` raises a ``ValidationError`` naming the question.
"""

from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from rest_framework import exceptions

from . import models

# Fields that decide which answers a question accepts.
LIMIT_FIELDS = (
    "min_value",
    "max_value",
    "step_value",
    "integer_only",
    "min_length",
    "max_length",
    "min_items",
    "max_items",
    "column_totals",
    "unique_columns",
    "allowed_file_types",
    "allowed_mime_types",
    "max_file_size_mb",
    "max_files_count",
    "max_pdf_pages",
    "min_files_count",
    "min_selections",
    "max_selections",
    "likert_scale_length",
    "likert_allow_na",
    "rich_text_char_limit",
)

# The condition under which a question is required.
REQUIRED_WHEN_FIELDS = (
    "required_when_question",
    "required_when_operator",
    "required_when_value",
)

# What an answered question keeps, and how a refusal names it.
ANSWERED_FIELDS = {
    "question_type": "answer type",
    # A group keeps its questions' answers in its own.
    "parent": "repeating group",
    **dict.fromkeys(LIMIT_FIELDS, "limits"),
}


def _refuse(message):
    raise exceptions.ValidationError(message)


def _effective(attrs, instance, field):
    if field in attrs:
        return attrs[field]
    return getattr(instance, field) if instance is not None else None


def is_answered(checklist) -> bool:
    return models.Answer.objects.filter(question__checklist=checklist).exists()


def _answered_completions(checklist_ref):
    return models.ChecklistCompletion.objects.filter(
        checklist=checklist_ref, answers__isnull=False
    )


def answered_completions_count(checklist) -> int:
    return _answered_completions(checklist).distinct().count()


def with_answered_completions_count(queryset):
    """Checklists annotated with ``answered_completions_count``."""
    counts = (
        _answered_completions(OuterRef("pk"))
        .order_by()
        .values("checklist")
        .annotate(count=Count("pk", distinct=True))
        .values("count")
    )
    return queryset.annotate(
        answered_completions_count=Coalesce(
            Subquery(counts, output_field=IntegerField()), 0
        )
    )


def _answers_of(question_ref, parent_ref):
    return models.Answer.objects.filter(
        Q(question=question_ref) | Q(question=parent_ref)
    )


def has_answers(question) -> bool:
    return _answers_of(question.pk, question.parent_id).exists()


def with_has_answers(queryset):
    """Questions annotated with ``has_answers``: whether they, or the repeating
    group holding them, have answers."""
    return queryset.annotate(
        has_answers=Exists(_answers_of(OuterRef("pk"), OuterRef("parent_id")))
    )


def answered_question_ids(checklist) -> set[int]:
    """The questions of ``checklist`` with answers. The questions of a repeating
    group count once the group has answers: theirs are kept in the group's."""
    answered = set(
        models.Answer.objects.filter(question__checklist=checklist)
        .values_list("question_id", flat=True)
        .distinct()
    )
    if answered:
        answered |= set(
            models.Question.objects.filter(parent_id__in=answered).values_list(
                "pk", flat=True
            )
        )
    return answered


def _why_locked(question, answered):
    """Why the conditions deciding whether ``question`` is shown must stay:
    showing or hiding it would change what people answered, and showing a
    required question nobody answered would leave their forms incomplete."""
    if question.pk in answered:
        return "has answers"
    if question.can_be_required:
        return "is required"
    return None


def _locked_under_conditions(question, answered):
    """A question whose visibility the conditions of ``question`` decide and
    that must keep it: itself, or one shown under it when it is a section."""
    if _why_locked(question, answered):
        return question
    if question.is_section:
        return (
            question.section_questions.filter(
                Q(pk__in=answered)
                | Q(required=True)
                | Q(required_when_question__isnull=False)
            )
            .order_by("order", "id")
            .first()
        )
    return None


def _refuse_condition_change(question, answered):
    holder = _locked_under_conditions(question, answered)
    if holder is None:
        return
    why = _why_locked(holder, answered)
    if holder == question:
        _refuse(
            f'Question "{question.description}" {why}: its conditions cannot change.'
        )
    _refuse(
        f'Section "{question.description}" holds question "{holder.description}", '
        f"which {why}: the section's conditions cannot change."
    )


def _refuse_new_required(description):
    _refuse(
        f'People have answered this form: question "{description}" cannot be '
        "required. Add it as optional."
    )


def _hidden(own_flag, section) -> bool:
    return bool(own_flag) or (section is not None and section.hidden_from_applicant)


def _refuse_showing_hidden(question, holder):
    if holder == question:
        _refuse(
            f'Question "{question.description}" has answers hidden from the '
            "applicant: only staff can show them."
        )
    _refuse(
        f'Section "{question.description}" holds question "{holder.description}", '
        "whose answers are hidden from the applicant: only staff can show them."
    )


def _answered_shown_with(question, answered):
    """The answered question that ``question`` no longer hidden would show
    the applicant: itself, or one of its section's own."""
    if question.pk in answered:
        return question
    if question.is_section:
        return (
            question.section_questions.filter(
                pk__in=answered, hidden_from_applicant=False
            )
            .order_by("order", "id")
            .first()
        )
    return None


def check_question_create(checklist, attrs):
    if not is_answered(checklist):
        return
    if attrs.get("required") or attrs.get("required_when_question"):
        _refuse_new_required(attrs.get("description", ""))


def check_question_update(question, attrs):
    if not is_answered(question.checklist):
        return
    required = _effective(attrs, question, "required")
    conditional = _effective(attrs, question, "required_when_question") is not None
    parent = _effective(attrs, question, "parent")
    answered = answered_question_ids(question.checklist)
    # Requiring it only under a condition asks less than always, so a question
    # required already may take one; another condition can ask more.
    newly_required = not question.required and (
        required
        or (
            conditional
            and any(
                _effective(attrs, question, field) != getattr(question, field)
                for field in REQUIRED_WHEN_FIELDS
            )
        )
    )
    # Joining a group people have filled in adds a required column.
    joins_answered_group = (
        parent is not None and parent != question.parent and parent.pk in answered
    )
    if newly_required or ((required or conditional) and joins_answered_group):
        _refuse_new_required(question.description)

    if (
        "dependency_logic_operator" in attrs
        and attrs["dependency_logic_operator"] != question.dependency_logic_operator
    ):
        _refuse_condition_change(question, answered)
    section = _effective(attrs, question, "section")
    why = _why_locked(question, answered)
    if (
        why
        and section != question.section
        and any(
            s is not None and s.dependencies.exists()
            for s in (question.section, section)
        )
    ):
        _refuse(
            f'Question "{question.description}" {why}: it cannot move into or '
            "out of a section with conditions."
        )

    # Answers given while hidden from the applicant stay hidden: clearing
    # the setting, or leaving a hidden section, would show them.
    if _hidden(question.hidden_from_applicant, question.section) and not _hidden(
        _effective(attrs, question, "hidden_from_applicant"), section
    ):
        holder = _answered_shown_with(question, answered)
        if holder is not None:
            _refuse_showing_hidden(question, holder)

    if question.pk not in answered:
        return
    for field, label in ANSWERED_FIELDS.items():
        if field in attrs and attrs[field] != getattr(question, field):
            _refuse(
                f'Question "{question.description}" has answers: its {label} '
                "cannot change."
            )


def check_question_copy(question):
    if not is_answered(question.checklist):
        return
    members = [question]
    if question.is_repeating_group:
        members.extend(question.get_children())
    for member in members:
        if member.can_be_required:
            _refuse_new_required(member.description)


def check_question_delete(question):
    # Deleting it deletes the conditions of other forms that depend on it.
    check_condition_change(
        *(
            dependency.question
            for dependency in models.QuestionDependency.objects.filter(
                depends_on_question=question
            )
            .exclude(question__checklist_id=question.checklist_id)
            .select_related("question__checklist")
        )
    )
    if not is_answered(question.checklist):
        return
    answered = answered_question_ids(question.checklist)
    if question.pk in answered:
        _refuse(f'Question "{question.description}" has answers: it cannot be deleted.')
    if question.is_section and question.dependencies.exists():
        # Its questions would be shown without its conditions.
        _refuse_condition_change(question, answered)
    if question.is_section and question.hidden_from_applicant:
        # Its questions would be shown to the applicant.
        holder = _answered_shown_with(question, answered)
        if holder is not None:
            _refuse_showing_hidden(question, holder)
    # Deleting it deletes the conditions that depend on it.
    for dependency in models.QuestionDependency.objects.filter(
        depends_on_question=question, question__checklist_id=question.checklist_id
    ).select_related("question"):
        _refuse_condition_change(dependency.question, answered)


def check_option_delete(option):
    question = option.question
    if not is_answered(question.checklist):
        return
    if question.pk in answered_question_ids(question.checklist):
        _refuse(
            f'Question "{question.description}" has answers: its options cannot '
            "be removed."
        )


def check_condition_change(*questions):
    """Adding, changing or deleting a condition of each of ``questions``."""
    checked = set()
    for question in questions:
        if question.pk in checked:
            continue
        checked.add(question.pk)
        if is_answered(question.checklist):
            _refuse_condition_change(
                question, answered_question_ids(question.checklist)
            )
