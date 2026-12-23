"""Copying a checklist, or a question within its checklist.

A question refers to other questions and to options in several ways: its
repeating group (``parent``), its ``section``, the question whose answer makes
it required (``required_when_question``), the questions it adds up
(``sum_of``), its conditions, the options
named in its answer values and conditions, and a group's rules across rows,
which name the group's questions by UUID. A copy points each reference at the
copied question or option when that was copied too, and leaves it as it is
otherwise. Answers are never copied.
"""

import itertools
import uuid
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.db.models import Q

from . import models, utils

if TYPE_CHECKING:
    from django.db.models import Field

# Neither copied nor shared: the copy gets its own.
_OWN_FIELDS = frozenset({"id", "uuid", "created", "modified"})

# Question fields holding answer values, which name a select question's
# options by UUID.
_ANSWER_VALUE_FIELDS = ("review_answer_value", "guidance_answer_value")


def usable_names(organization_id):
    """The checklists a name should be told apart from in the organization
    ``organization_id``: its own and the portal's. For one the whole portal
    shares (None), all of them, as every organization sees it. Two of one name
    look alike in the pickers, and an import naming them is ambiguous."""
    checklists = models.Checklist.objects.all()
    if organization_id is None:
        return checklists
    return checklists.filter(
        Q(organization__isnull=True) | Q(organization_id=organization_id)
    )


def labelled_name(name, label, organization_id):
    """``name`` followed by ``label`` in brackets, numbered when a checklist
    usable in the organization has that name already."""
    name_field = cast("Field", models.Checklist._meta.get_field("name"))
    max_length = cast("int", name_field.max_length)
    taken = usable_names(organization_id)
    for n in itertools.count(1):
        suffix = f" ({label[:60]}{'' if n == 1 else f', {n}'})"
        candidate = name[: max_length - len(suffix)] + suffix
        if not taken.filter(name=candidate).exists():
            return candidate


def free_name(name, organization):
    """``name`` for a new checklist of ``organization`` (None for the whole
    portal), or, when it is taken, ``name`` with the organization's name."""
    organization_id = getattr(organization, "pk", None)
    if not usable_names(organization_id).filter(name=name).exists():
        return name
    label = organization.name if organization else "copy"
    return labelled_name(name, label, organization_id)


def depends_on_another_checklist(checklist) -> bool:
    """Whether a question of ``checklist`` is shown by, required by or
    pre-filled from the answer to a question of another one. A copy keeps that
    reference."""
    return (
        models.QuestionDependency.objects.filter(question__checklist=checklist)
        .exclude(depends_on_question__checklist=checklist)
        .exists()
        or checklist.questions.filter(required_when_question__isnull=False)
        .exclude(required_when_question__checklist=checklist)
        .exists()
        or checklist.questions.filter(prefill_from__isnull=False).exists()
    )


def _clone(instance, **overrides):
    """A saved copy of ``instance``; ``overrides`` are keyed by attname."""
    values = {
        field.attname: getattr(instance, field.attname)
        for field in type(instance)._meta.concrete_fields
        if field.name not in _OWN_FIELDS
    }
    values.update(overrides)
    return type(instance).objects.create(**values)


def _option_key_variants(option_uuid, copy_uuid):
    """The forms an option reference may be stored in, each mapped to the
    copy's UUID in the same form."""
    return {
        option_uuid.hex: copy_uuid.hex,
        str(uuid.UUID(option_uuid.hex)): str(uuid.UUID(copy_uuid.hex)),
    }


def _remap_options(question, value, option_map):
    """``value`` with the options it names among those copied replaced by
    their copies, when ``question`` is a select question."""
    if question.question_type not in utils.SELECT_QUESTION_TYPES or value is None:
        return value
    if isinstance(value, list):
        return [option_map.get(str(item), item) for item in value]
    return option_map.get(str(value), value)


def _remap_column_rules(question, question_map):
    """A repeating group's rules across rows with its copied questions named
    by their copies' UUIDs."""
    by_uuid = {source.uuid.hex: copy.uuid.hex for source, copy in question_map.values()}

    def remap(key):
        return by_uuid.get(utils.uuid_hex_or_none(key), key)

    column_totals = question.column_totals
    if column_totals:
        column_totals = [
            {**rule, "question": remap(rule.get("question"))}
            if isinstance(rule, dict)
            else rule
            for rule in column_totals
        ]
    unique_columns = question.unique_columns
    if unique_columns:
        unique_columns = [remap(key) for key in unique_columns]
    return column_totals, unique_columns


class CopiedForms:
    """The copies made of several forms' questions and options, so that a
    question reading another of these forms can be pointed at its copy."""

    def __init__(self):
        # Source pk -> copy
        self.questions = {}
        # Option reference -> that of its copy
        self.options = {}

    @transaction.atomic
    def repoint_readers(self, readers):
        """Point the conditions and pre-fills of the ``readers`` (a Question
        queryset) that read a copied question at its copy, which takes the
        original's place."""
        for dependency in models.QuestionDependency.objects.filter(
            question__in=readers, depends_on_question__in=self.questions
        ).select_related("depends_on_question"):
            source = dependency.depends_on_question
            dependency.depends_on_question = self.questions[source.pk]
            dependency.required_answer_value = _remap_options(
                source, dependency.required_answer_value, self.options
            )
            dependency.save()
        for question in readers.filter(prefill_from__in=self.questions):
            question.prefill_from = self.questions[question.prefill_from_id]
            question.save(update_fields=["prefill_from"])

    @transaction.atomic
    def relink(self, usable_checklist_ids):
        """Settle what the copied questions read of other forms, in conditions
        and pre-fills, which ``copy_checklist`` leaves as in the source: a
        question of a form copied along becomes its copy, one of the
        ``usable_checklist_ids`` stays, and any other is dropped, as its
        answers are out of the copy's reach."""
        copies = {copy.pk: copy for copy in self.questions.values()}
        usable = set(usable_checklist_ids)
        for dependency in models.QuestionDependency.objects.filter(
            question_id__in=copies
        ).select_related("question", "depends_on_question"):
            source = dependency.depends_on_question
            if source.checklist_id == dependency.question.checklist_id:
                continue
            if source.pk in self.questions:
                dependency.depends_on_question = self.questions[source.pk]
                dependency.required_answer_value = _remap_options(
                    source, dependency.required_answer_value, self.options
                )
                dependency.save()
            elif source.checklist_id not in usable:
                dependency.delete()
        for question in models.Question.objects.filter(
            pk__in=copies, prefill_from__isnull=False
        ).select_related("prefill_from"):
            source = question.prefill_from
            if source.pk in self.questions:
                question.prefill_from = self.questions[source.pk]
            elif source.checklist_id not in usable:
                question.prefill_from = None
            else:
                continue
            question.save(update_fields=["prefill_from"])


def outside_readers(checklist_id):
    """The questions of other forms shown on, or pre-filled from, the answer
    to a question of the form ``checklist_id``: deleting it would show them
    always, and empty."""
    return models.Question.objects.exclude(checklist_id=checklist_id).filter(
        Q(
            pk__in=models.QuestionDependency.objects.filter(
                depends_on_question__checklist_id=checklist_id
            ).values("question_id")
        )
        | Q(prefill_from__checklist_id=checklist_id)
    )


def _copy_questions(questions, checklist, orders=None, copied=None):
    """Copy ``questions`` into ``checklist``, with their options and their
    own conditions. ``copied`` (``CopiedForms``) records the copies. ``orders`` gives a copy's order by source pk; a copy
    keeps its source's order otherwise. Returns the copies by source pk."""
    orders = orders or {}
    # Source pk -> (source, copy)
    question_map = {}
    for question in questions:
        copy = _clone(
            question,
            checklist_id=checklist.pk,
            order=orders.get(question.pk, question.order),
            # Set below, once every question they may point at exists.
            parent_id=None,
            section_id=None,
            required_when_question_id=None,
            # An alias names one question of a checklist: a copy within the
            # same checklist goes without.
            export_alias=(
                "" if question.checklist_id == checklist.pk else question.export_alias
            ),
        )
        question_map[question.pk] = (question, copy)

    option_map = {}
    for question, copy in question_map.values():
        for option in question.question_options.all():
            option_copy = _clone(option, question_id=copy.pk)
            option_map.update(_option_key_variants(option.uuid, option_copy.uuid))

    def mapped_pk(pk):
        return question_map[pk][1].pk if pk in question_map else pk

    for question, copy in question_map.values():
        copy.parent_id = mapped_pk(question.parent_id)
        copy.section_id = mapped_pk(question.section_id)
        copy.required_when_question_id = mapped_pk(question.required_when_question_id)
        if question.required_when_question is not None:
            copy.required_when_value = _remap_options(
                question.required_when_question,
                question.required_when_value,
                option_map,
            )
        for field in _ANSWER_VALUE_FIELDS:
            setattr(
                copy,
                field,
                _remap_options(question, getattr(question, field), option_map),
            )
        copy.column_totals, copy.unique_columns = _remap_column_rules(
            question, question_map
        )
        copy.save(
            update_fields=[
                "parent",
                "section",
                "required_when_question",
                "required_when_value",
                "column_totals",
                "unique_columns",
                *_ANSWER_VALUE_FIELDS,
            ]
        )

    through = models.QuestionSumInput
    inputs = through.objects.filter(sum_question_id__in=question_map)
    through.objects.bulk_create(
        through(
            sum_question_id=question_map[link.sum_question_id][1].pk,
            input_question_id=mapped_pk(link.input_question_id),
        )
        for link in inputs
    )

    dependencies = models.QuestionDependency.objects.filter(
        question_id__in=question_map
    ).select_related("depends_on_question")
    for dependency in dependencies:
        _clone(
            dependency,
            question_id=question_map[dependency.question_id][1].pk,
            depends_on_question_id=mapped_pk(dependency.depends_on_question_id),
            required_answer_value=_remap_options(
                dependency.depends_on_question,
                dependency.required_answer_value,
                option_map,
            ),
        )
    copies = {pk: copy for pk, (_source, copy) in question_map.items()}
    if copied is not None:
        copied.questions.update(copies)
        copied.options.update(option_map)
    return copies


@transaction.atomic
def copy_checklist(checklist, name, copied=None, **overrides):
    """A copy of ``checklist`` named ``name``, with its questions, their
    options and their conditions, of the same type and organisation unless
    ``overrides`` (keyed by attname, such as ``organization_id``) say
    otherwise. ``copied`` (``CopiedForms``) collects the copies of several
    forms, for its ``relink``."""
    copy = _clone(checklist, name=name, **overrides)
    questions = (
        checklist.questions.order_by("order", "id")
        .select_related("required_when_question")
        .prefetch_related("question_options")
    )
    copies = _copy_questions(list(questions), copy, copied=copied)
    # A single question copied within its checklist is meant to become another
    # question, so it starts without the data apps keep on the original.
    for hook in utils.CHECKLIST_COPY_HOOKS:
        hook(copies)
    return copy


def copy_description(text):
    suffix = " (copy)"
    field = cast("Field", models.Question._meta.get_field("description"))
    limit = cast("int", field.max_length)
    return text[: limit - len(suffix)] + suffix


@transaction.atomic
def copy_question(question):
    """A copy of ``question``, marked "(copy)", right after it among the
    questions of its group (or the top-level ones), with its options and its
    own conditions. A repeating group is copied with its questions.

    Conditions of other questions on it are not copied, and a section is
    copied without the questions shown under it.
    """
    # Locking the checklist serialises copies within it. Locking only the
    # siblings would not: a waiting copy reads them again, but not the copy
    # another one has just added, and both would take the same order.
    models.Checklist.objects.select_for_update().get(pk=question.checklist_id)
    siblings = list(
        models.Question.objects.select_for_update()
        .filter(checklist_id=question.checklist_id, parent_id=question.parent_id)
        .order_by("order", "id")
    )
    question = next(q for q in siblings if q.pk == question.pk)
    # Make room after the original: every later sibling must sort after the
    # copy, which takes the original's order plus one.
    previous = question.order + 1
    for sibling in siblings[siblings.index(question) + 1 :]:
        if sibling.order <= previous:
            sibling.order = previous + 1
            sibling.save(update_fields=["order"])
        previous = sibling.order

    members = [question]
    if question.is_repeating_group:
        members.extend(question.get_children())
    copies = _copy_questions(
        members, question.checklist, orders={question.pk: question.order + 1}
    )
    copy = copies[question.pk]
    # Tells the copy apart from the original in the list of questions. The
    # questions of a copied group keep their text.
    copy.description = copy_description(question.description)
    copy.save(update_fields=["description"])
    return copy
