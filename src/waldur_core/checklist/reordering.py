"""Reordering a checklist's top-level questions, and moving them between
sections, in one change that is saved whole or not at all."""

from django.db import transaction
from rest_framework import exceptions

from . import answered_changes, enums, handlers, hidden_answers, locks, models, utils


def _refuse(message):
    raise exceptions.ValidationError(message)


def _check_list(top_level, names):
    """``names`` lists each top-level question of the form exactly once."""
    seen = set()
    for name in names:
        if name in seen:
            question = top_level.get(name)
            label = question.description if question else name
            _refuse(f'Question "{label}" is listed more than once.')
        seen.add(name)
    unknown = seen - top_level.keys()
    if unknown:
        _refuse(
            "Only the form's own top-level questions can be listed: "
            + ", ".join(sorted(unknown))
            + "."
        )
    missing = [q for name, q in top_level.items() if name not in seen]
    if missing:
        _refuse(
            "Every top-level question of the form must be listed. Missing: "
            + ", ".join(f'"{q.description}"' for q in missing)
            + "."
        )


def _placed_section(question, section_name, top_level):
    """The section ``question`` is to be shown under, checked against the
    rules a section keeps."""
    if section_name is None:
        return None
    section = top_level.get(section_name)
    if section is None or section.question_type != enums.QuestionTypes.SECTION:
        _refuse(
            f'Question "{question.description}" can only be placed in a section '
            "of the same form."
        )
    if question.question_type == enums.QuestionTypes.SECTION:
        _refuse("A section cannot be placed inside another section.")
    return section


def reorder_questions(checklist, placements, limits_answered_changes):
    """Give the top-level questions of ``checklist`` the order of
    ``placements`` (dicts of ``uuid`` and ``section``, a UUID or None).

    A repeating group's questions keep their place in it.
    """
    with transaction.atomic():
        # Takes turns with the form's other changes, which lock it too
        # (``locks.lock_checklists``): a move neither undoes one in progress
        # nor misses a section it makes depend on a question. NO KEY, so as
        # not to hold up answers and completions, which only refer to it.
        if not locks.lock_checklists([checklist]):
            # Deleted while it waited.
            raise exceptions.NotFound()
        checklist = models.Checklist.objects.get(pk=checklist.pk)
        utils.validate_checklist_editable(checklist)
        top_level = {
            question.uuid.hex: question
            for question in checklist.questions.filter(parent__isnull=True)
            .select_related("section")
            .order_by("order", "id")
        }
        names = [placement["uuid"].hex for placement in placements]
        _check_list(top_level, names)

        moved = []
        changed = []
        for order, placement in enumerate(placements, start=1):
            question = top_level[placement["uuid"].hex]
            section_name = placement.get("section")
            section = _placed_section(
                question,
                section_name.hex if section_name else None,
                top_level,
            )
            if section != question.section:
                if limits_answered_changes:
                    answered_changes.check_question_update(
                        question, {"section": section}
                    )
                moved.append((question, section))
            if question.order != order or section != question.section:
                question.order = order
                question.section = section
                changed.append(question)
        models.Question.objects.bulk_update(changed, ["order", "section"])
        # bulk_update skips the save handlers, and a question's section
        # decides whether it is shown, so whether completions are complete.
        if moved:
            handlers.recompute_completions(checklist.pk)

        # Checked on the saved layout, so moves made together count together;
        # a refusal rolls all of them back.
        for question, section in moved:
            if section is not None and section.is_shown_only_with(question):
                _refuse(
                    f'Section "{section.description}" depends on the answer to '
                    f'question "{question.description}", so the question cannot '
                    "be inside it."
                )
        if moved:
            hidden_answers.check_conditions(checklist)
