from django.db import transaction

from . import locks, models, sums, tasks


def recompute_completions(checklist_id):
    # A checklist nobody has answered yet, such as one being built or
    # imported, has nothing to recompute.
    if not models.ChecklistCompletion.objects.filter(
        checklist_id=checklist_id
    ).exists():
        return
    transaction.on_commit(
        lambda: tasks.recompute_checklist_completions.delay(checklist_id)
    )


# The fields of a question that decide whether a completion is complete:
# whether it must be answered, when it is shown, and what counts as an answer:
# how many rows, options or files, and which texts and numbers.
COMPLETION_FIELDS = (
    "required",
    "required_when_question_id",
    "required_when_operator",
    "required_when_value",
    "min_length",
    "max_length",
    "integer_only",
    "dependency_logic_operator",
    "section_id",
    "question_type",
    "min_items",
    "min_selections",
    "max_selections",
    "min_files_count",
    "max_items",
    "column_totals",
    "unique_columns",
)


def remember_question_visibility_fields(sender, instance, raw=False, **kwargs):
    """Keep the fields completion depends on, to tell on save whether they changed."""
    if raw or not instance.pk:
        instance._previous_completion_fields = None
        return
    instance._previous_completion_fields = (
        models.Question.objects.filter(pk=instance.pk)
        .values_list(*COMPLETION_FIELDS)
        .first()
    )


def recompute_completions_on_question_change(
    sender, instance, created=False, raw=False, **kwargs
):
    """A question that becomes required, whose dependencies combine
    differently, that moves between sections, that changes type or that
    counts answers differently (``COMPLETION_FIELDS``) changes which
    completions are complete."""
    if raw:
        return
    previous = getattr(instance, "_previous_completion_fields", None)
    current = tuple(getattr(instance, field) for field in COMPLETION_FIELDS)
    if (created and instance.can_be_required) or (previous and previous != current):
        recompute_completions(instance.checklist_id)


def drop_conditions_on_question_delete(sender, instance, **kwargs):
    """The questions required by the answer to a deleted question become
    optional, and with it lose what only a required question holds: the
    condition's operator and value, and a minimum count."""
    models.Question.objects.filter(required_when_question=instance).update(
        required_when_question=None,
        required_when_operator="",
        required_when_value=[],
        min_selections=None,
        min_files_count=None,
    )


def recompute_completions_on_question_delete(sender, instance, **kwargs):
    recompute_completions(instance.checklist_id)


def recompute_completions_on_dependency_change(sender, instance, raw=False, **kwargs):
    """Adding, changing or removing a dependency changes which questions are shown."""
    if raw:
        return
    # Read the checklist anew: when the question itself is being deleted, its
    # own handler covers the checklist.
    checklist_id = (
        models.Question.objects.filter(pk=instance.question_id)
        .values_list("checklist_id", flat=True)
        .first()
    )
    if checklist_id is not None:
        recompute_completions(checklist_id)


def lock_checklist_on_delete(sender, instance, **kwargs):
    # Sent inside the delete's transaction before any row goes: the form is
    # locked before its questions are deleted, as every change to it does.
    locks.lock_checklists([instance])


def recalculate_sums_on_answer_save(sender, instance, created=False, **kwargs):
    """Work out again the sums that take the saved answer's question as an
    input."""
    if kwargs.get("raw") or instance.completion_id is None:
        return
    sums.recalculate(instance.completion, instance.question_id, instance.user)


def recalculate_sums_on_answer_delete(sender, instance, origin=None, **kwargs):
    """Work out again the sums that take the cleared answer's question as an
    input. Only when the answer itself was deleted: one deleted with its
    completion, question or user leaves nothing to sum into."""
    if instance.completion_id is None:
        return
    deleted = origin.model if hasattr(origin, "model") else type(origin)
    if deleted is not models.Answer:
        return
    sums.recalculate(
        instance.completion, instance.question_id, instance.user, saved=False
    )
